"""Skills management FunctionTool classes for LLM tool-calling."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.astr_agent_runtime.computer import computer_client
from astrbot.core.skills.skill_manager import SkillManager
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from ..services.scan_review import ScanReview
from ..services.skill_install import SkillInstallService, failed_result
from .utils import admin_permission_error

_SKILL_NAME_RE = re.compile(r"^[\w.-]+$")
# Both get_booter on first use and active-sandbox sync write skills_bundle.zip.
_SANDBOX_SYNC_LOCK = asyncio.Lock()
_ZIP_PATH_HELP = (
    "sandbox 只接受当前会话的沙盒路径；"
    "local/none 只接受管理员提供的已有宿主 ZIP 绝对路径。"
)

_REFRESH_HINT = (
    "提示: 本次会话工具集为快照，变更需下一次请求生效；请发送一条新消息刷新。"
)


class SkillZipPathError(RuntimeError):
    """Raised when a ZIP path cannot be resolved from local or sandbox storage."""


def _validate_skill_name(name: str) -> str | None:
    """Return an error JSON string if skill name is invalid, else None."""
    if not name or not _SKILL_NAME_RE.fullmatch(name):
        return json.dumps(
            {
                "ok": False,
                "error": f"无效的 Skill 名称: '{name}'。只允许字母、数字、点、横线、下划线。",
            },
            ensure_ascii=False,
        )
    return None


def _ok(data: Any = None, message: str = "") -> str:
    result: dict[str, Any] = {"ok": True}
    if data is not None:
        result["data"] = data
    if message:
        result["message"] = message
    return json.dumps(result, ensure_ascii=False)


def _err(error: str) -> str:
    return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def _unknown_err(prefix: str, exc: Exception) -> str:
    detail = str(exc).strip() or exc.__class__.__name__
    return _err(f"{prefix}: {detail}")


def _get_skill_manager() -> SkillManager:
    return SkillManager()


def _extract_session_scope(context: Any) -> tuple[str, Any]:
    inner = getattr(context, "context", None)
    event = getattr(inner, "event", None)
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    star_ctx = getattr(inner, "context", None)
    return umo, star_ctx


def _detect_runtime(context: ContextWrapper[AstrAgentContext]) -> str:
    """Detect current computer_use_runtime from config."""
    try:
        cfg = context.context.context.get_config(
            umo=context.context.event.unified_msg_origin
        )
        return cfg.get("provider_settings", {}).get("computer_use_runtime", "local")
    except Exception:
        logger.debug("Could not read runtime configuration; using local", exc_info=True)
        return "local"


def call_list_skills(mgr: SkillManager, runtime: str) -> list[Any]:
    """Call mgr.list_skills with runtime when supported, falling back to no-arg."""
    try:
        sig = inspect.signature(mgr.list_skills)
    except (TypeError, ValueError):
        sig = None
    if sig is None or "runtime" in sig.parameters:
        return list(mgr.list_skills(runtime=runtime))
    return list(mgr.list_skills())


async def resolve_session_workspace_root(
    umo: str, star_context: Any = None
) -> Path | None:
    """Resolve the current session's workspace directory."""
    if not umo:
        return None
    try:
        from astrbot.core.db import BaseDatabase
        from astrbot.core.workspace import (
            default_workspace_root,
            resolve_workspace_root_for_umo,
        )
    except ImportError:
        return None

    db = getattr(star_context, "_db", None)
    if isinstance(db, BaseDatabase):
        return await asyncio.wait_for(
            resolve_workspace_root_for_umo(umo, db), timeout=3.0
        )
    return default_workspace_root(umo)


async def list_session_workspace_skills_with_status(
    mgr: SkillManager, umo: str, star_context: Any = None
) -> tuple[list[Any], str | None]:
    """Return (workspace_skills, error_message) for the current session."""
    list_ws = getattr(mgr, "list_workspace_skills", None)
    if not callable(list_ws) or not umo:
        return [], None
    try:
        workspace_root = await resolve_session_workspace_root(umo, star_context)
        if workspace_root is None:
            return [], None
        return list(list_ws(workspace_root)), None
    except Exception:
        logger.warning("Could not list workspace skills", exc_info=True)
        return [], "工作区 Skills 查询失败，请稍后重试。"


async def list_session_workspace_skills(
    mgr: SkillManager, umo: str, star_context: Any = None
) -> list[Any]:
    """List request-scoped workspace skills for the current session."""
    skills, _err = await list_session_workspace_skills_with_status(
        mgr, umo, star_context
    )
    return skills


def is_global_skill_present(mgr: SkillManager, name: str) -> bool:
    """Return True if the skill exists in local skills_root, plugin skills, or sandbox cache."""
    skills_root = getattr(mgr, "skills_root", "")
    if skills_root and (Path(skills_root) / name).is_dir():
        return True
    if getattr(mgr, "is_plugin_skill", lambda _: False)(name):
        return True
    return bool(getattr(mgr, "is_sandbox_only_skill", lambda _: False)(name))


def is_workspace_only_skill(
    mgr: SkillManager, name: str, workspace_skills: list[Any]
) -> bool:
    """Return True when the skill exists only in the current session workspace."""
    return not is_global_skill_present(mgr, name) and any(
        getattr(s, "name", "") == name for s in workspace_skills
    )


async def check_workspace_only_conflict(
    mgr: SkillManager,
    name: str,
    umo: str,
    star_context: Any,
    action_msg: str,
) -> str | None:
    """Check workspace-only conflict only when name is not a global/plugin/sandbox skill."""
    if is_global_skill_present(mgr, name):
        return None
    workspace_skills, ws_error = await list_session_workspace_skills_with_status(
        mgr, umo, star_context
    )
    if any(getattr(s, "name", "") == name for s in workspace_skills):
        return f"Skill '{name}' 是当前会话工作区 Skill{action_msg}"
    if ws_error:
        return f"无法确认 Skill '{name}' 的工作区作用域：{ws_error}"
    return None


def get_plugin_skill_origins(mgr: SkillManager) -> dict[str, tuple[str, bool]]:
    """Return {skill_name: (plugin_name, preset)} for all plugin-provided skills."""
    iter_dirs = getattr(mgr, "_iter_plugin_skill_dirs", None)
    if not callable(iter_dirs):
        return {}
    try:
        return {
            str(skill_name): (str(plugin_name), bool(preset))
            for skill_name, plugin_name, _skill_dir, preset in iter_dirs()
        }
    except Exception:
        logger.debug("Could not inspect plugin skill origins", exc_info=True)
        return {}


def format_skill_permission_error(
    mgr: SkillManager, name: str, action: str, exc: Exception | None = None
) -> str:
    """Return an explicit Chinese explanation for read-only/protected skill errors."""
    msg = str(exc or "").lower()
    if getattr(mgr, "is_plugin_skill", lambda _: False)(name) or "plugin" in msg:
        origins = get_plugin_skill_origins(mgr)
        plugin_name = origins.get(name, ("", False))[0]
        plugin_part = (
            f"（所属插件: {plugin_name}，只读）" if plugin_name else "（只读）"
        )
        return f"Skill '{name}' 为插件级 Skill{plugin_part}，不支持{action}；请管理对应插件。"
    if getattr(mgr, "is_sandbox_only_skill", lambda _: False)(name) or "sandbox" in msg:
        return f"Skill '{name}' 是沙盒预置 Skill，不支持通过本地管理{action}。"
    return f"Skill '{name}' 为只读或受保护状态，不支持{action}。"


async def sync_skill_change(message: str) -> str:
    """Return the local change receipt after AstrBot's best-effort sync."""
    try:
        async with _SANDBOX_SYNC_LOCK:
            await computer_client.sync_skills_to_active_sandboxes()
    except Exception:
        logger.warning(
            "Could not sync local Skill change to active sandboxes", exc_info=True
        )
        return message + "\n活动沙盒同步失败，请查看日志。"
    return message


@asynccontextmanager
async def _resolve_zip_path(
    zip_path: str, context: ContextWrapper[AstrAgentContext]
) -> AsyncIterator[str]:
    """Borrow a host ZIP or download a session sandbox ZIP into a private directory."""
    umo, star_ctx = _extract_session_scope(context)
    if not umo:
        raise SkillZipPathError("无法识别当前会话，不能读取 ZIP。")
    try:
        config = star_ctx.get_config(umo=umo)
        runtime = config["provider_settings"]["computer_use_runtime"]
    except Exception as exc:
        raise SkillZipPathError("无法读取当前会话的运行时配置。") from exc

    if runtime in ("local", "none"):
        path = Path(zip_path)
        if not path.is_absolute() or not path.is_file():
            raise SkillZipPathError("请提供已有宿主 ZIP 文件的绝对路径。")
        yield zip_path
        return
    if runtime != "sandbox":
        raise SkillZipPathError("不支持当前会话的运行时，不能读取 ZIP。")

    temp_root = Path(get_astrbot_temp_path())
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="skill_zip_", dir=temp_root) as tmp:
        local_path = str(Path(tmp) / "download.zip")
        try:
            async with _SANDBOX_SYNC_LOCK:
                booter = await computer_client.get_booter(star_ctx, umo)
            await booter.download_file(zip_path, local_path)
        except Exception as exc:
            raise SkillZipPathError(
                "无法从当前会话的沙盒下载 ZIP，请检查文件路径和访问权限。"
            ) from exc
        yield local_path


# ---------------------------------------------------------------------------
# ListSkillsTool
# ---------------------------------------------------------------------------


@dataclass
class ListSkillsTool(FunctionTool):
    """List all available Skills."""

    name: str = "list_skills"
    description: str = (
        "列出管理清单中的 Skills（包括禁用项），分别返回全局 Skills（本地安装、沙盒预置）、"
        "插件级 Skills（由插件提供，全局可用但只读）与当前会话工作区 Skills"
        "（仅当前会话 local 运行时生效，不可全局加载）。无需管理员权限。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "required": [],
        }
    )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        try:
            mgr = _get_skill_manager()
            runtime = _detect_runtime(context)
            skills = call_list_skills(mgr, runtime)
            umo, star_ctx = _extract_session_scope(context)
            (
                workspace_skills,
                ws_error,
            ) = await list_session_workspace_skills_with_status(mgr, umo, star_ctx)
            plugin_origins = get_plugin_skill_origins(mgr)
            global_only_names = {
                s.name for s in skills if getattr(s, "source_type", "") != "plugin"
            }
            plugin_names = {
                s.name for s in skills if getattr(s, "source_type", "") == "plugin"
            } | set(plugin_origins)

            all_skills_result: list[dict[str, Any]] = []
            global_result: list[dict[str, Any]] = []
            plugin_result: list[dict[str, Any]] = []

            for s in skills:
                source_type = getattr(s, "source_type", "local_only")
                if source_type == "plugin":
                    origin_name, origin_preset = plugin_origins.get(s.name, ("", False))
                    plugin_name = (
                        getattr(s, "plugin_name", "")
                        or getattr(s, "source_label", "")
                        or origin_name
                    )
                    preset = bool(getattr(s, "preset", False) or origin_preset)
                    item = {
                        "name": s.name,
                        "description": s.description or "",
                        "active": s.active,
                        "level": "plugin",
                        "scope": "plugin",
                        "global_loadable": True,
                        "source_type": source_type,
                        "local_exists": s.local_exists,
                        "readonly": True,
                        "plugin_name": plugin_name,
                        "preset": preset,
                    }
                    plugin_result.append(item)
                else:
                    level = "sandbox" if source_type == "sandbox_only" else "global"
                    overridden_plugin = plugin_origins.get(s.name, ("", False))[0]
                    item = {
                        "name": s.name,
                        "description": s.description or "",
                        "active": s.active,
                        "level": level,
                        "scope": "global",
                        "global_loadable": True,
                        "source_type": source_type,
                        "local_exists": s.local_exists,
                        "readonly": bool(
                            getattr(s, "readonly", False)
                            or source_type == "sandbox_only"
                        ),
                        **(
                            {"overrides_plugin": overridden_plugin}
                            if overridden_plugin
                            else {}
                        ),
                    }
                    global_result.append(item)
                all_skills_result.append(item)

            workspace_result = [
                {
                    "name": s.name,
                    "description": s.description or "",
                    "active": runtime == "local",
                    "level": "workspace",
                    "scope": "workspace",
                    "global_loadable": False,
                    "source_type": getattr(s, "source_type", "workspace"),
                    "local_exists": getattr(s, "local_exists", True),
                    "readonly": True,
                    "overrides_global": s.name in global_only_names,
                    "overrides_plugin": s.name in plugin_names,
                }
                for s in workspace_skills
            ]
            data: dict[str, Any] = {
                "skills": all_skills_result,
                "global_skills": global_result,
                "plugin_skills": plugin_result,
                "workspace_skills": workspace_result,
                "runtime": runtime,
                "workspace_note": (
                    "工作区 Skills 仅在当前会话（local 运行时）按请求注入，不能全局加载，"
                    "也不支持通过全局配置启用、禁用或删除。"
                ),
            }
            if ws_error:
                data["workspace_error"] = ws_error
            return _ok(data=data)
        except Exception:
            logger.exception("list_skills failed")
            return _err("列出 Skills 失败，请稍后重试。")


# ---------------------------------------------------------------------------
# EnableSkillTool
# ---------------------------------------------------------------------------


@dataclass
class EnableSkillTool(FunctionTool):
    """Enable a specified Skill."""

    name: str = "enable_skill"
    description: str = "启用指定的全局 Skill。需要管理员权限。"
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "要启用的 Skill 名称",
                }
            },
            "required": ["skill_name"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        skill_name: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if err := _validate_skill_name(skill_name):
            return err
        mgr = _get_skill_manager()
        try:
            umo, star_ctx = _extract_session_scope(context)
            if ws_conflict := await check_workspace_only_conflict(
                mgr,
                skill_name,
                umo,
                star_ctx,
                "（仅在当前会话 local 运行时按请求加载，不能全局加载），不支持全局启用或禁用。",
            ):
                return _err(ws_conflict)
            mgr.set_skill_active(skill_name, True)
            return _ok(message=f"已启用 Skill: {skill_name}。{_REFRESH_HINT}")
        except PermissionError as exc:
            return _err(format_skill_permission_error(mgr, skill_name, "启用", exc))
        except Exception:
            logger.exception("enable_skill failed")
            return _err("启用 Skill 失败，请检查 Skill 名称是否正确。")


# ---------------------------------------------------------------------------
# DisableSkillTool
# ---------------------------------------------------------------------------


@dataclass
class DisableSkillTool(FunctionTool):
    """Disable a specified Skill."""

    name: str = "disable_skill"
    description: str = (
        "禁用指定的全局 Skill。需要管理员权限。禁用后该 Skill 的指令将不会被加载。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "要禁用的 Skill 名称",
                }
            },
            "required": ["skill_name"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        skill_name: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if err := _validate_skill_name(skill_name):
            return err
        mgr = _get_skill_manager()
        try:
            umo, star_ctx = _extract_session_scope(context)
            if ws_conflict := await check_workspace_only_conflict(
                mgr,
                skill_name,
                umo,
                star_ctx,
                "（仅在当前会话 local 运行时按请求加载，不能全局加载），不支持全局启用或禁用。",
            ):
                return _err(ws_conflict)
            mgr.set_skill_active(skill_name, False)
            return _ok(message=f"已禁用 Skill: {skill_name}。{_REFRESH_HINT}")
        except PermissionError as exc:
            return _err(format_skill_permission_error(mgr, skill_name, "禁用", exc))
        except Exception:
            logger.exception("disable_skill failed")
            return _err("禁用 Skill 失败，请检查 Skill 名称是否正确。")


# ---------------------------------------------------------------------------
# DeleteSkillTool
# ---------------------------------------------------------------------------


@dataclass
class DeleteSkillTool(FunctionTool):
    """Delete a specified Skill (irreversible)."""

    name: str = "delete_skill"
    description: str = (
        "删除指定的本地全局 Skill。需要管理员权限。此操作不可逆，将删除 Skill 的所有文件。"
        "插件内置、沙盒预置与工作区 Skill 不支持通过此工具删除。调用前务必确认用户意图。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "要删除的 Skill 名称",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "确认删除，必须为 true 才会执行",
                },
            },
            "required": ["skill_name", "confirm"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        skill_name: str = "",
        confirm: bool = False,
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if not confirm:
            return _err("请将 confirm 参数设为 true 以确认删除操作。")
        if err := _validate_skill_name(skill_name):
            return err
        mgr = _get_skill_manager()
        try:
            umo, star_ctx = _extract_session_scope(context)
            if ws_conflict := await check_workspace_only_conflict(
                mgr,
                skill_name,
                umo,
                star_ctx,
                "，不支持通过全局 Skill 管理删除。",
            ):
                return _err(ws_conflict)
            mgr.delete_skill(skill_name)
            message = await sync_skill_change(
                f"已删除 Skill: {skill_name}。{_REFRESH_HINT}"
            )
            return _ok(message=message)
        except PermissionError as exc:
            return _err(format_skill_permission_error(mgr, skill_name, "删除", exc))
        except Exception:
            logger.exception("delete_skill failed")
            return _err("删除 Skill 失败，请检查 Skill 名称是否正确。")


# ---------------------------------------------------------------------------
# InstallSkillTool
# ---------------------------------------------------------------------------


@dataclass
class InstallSkillTool(FunctionTool):
    """Install a Skill from a ZIP file."""

    name: str = "install_skill"
    description: str = (
        "从 ZIP 文件安装 Skill。需要管理员权限。"
        "ZIP 可包含单个顶层文件夹或在根目录直接包含 SKILL.md。"
        "安装前进行静态扫描，所有结果均包含 scan 报告；阻断时不会安装。"
        "请按返回的 review_language 向用户说明审查结果。"
    )
    installer: SkillInstallService = field(default_factory=SkillInstallService)
    reviewer: ScanReview | None = None
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "zip_path": {
                    "type": "string",
                    "description": _ZIP_PATH_HELP,
                },
                "skill_name_hint": {
                    "type": "string",
                    "description": "可选，指定安装后的 Skill 名称（覆盖 ZIP 内目录名）",
                },
            },
            "required": ["zip_path"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        zip_path: str = "",
        skill_name_hint: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return json.dumps(
                failed_result(err, code="permission_denied"),
                ensure_ascii=False,
            )
        if not zip_path:
            return json.dumps(failed_result("zip_path 不能为空。"), ensure_ascii=False)

        try:
            async with _resolve_zip_path(zip_path, context) as actual_zip_path:
                result = await self.installer.run(
                    _get_skill_manager(),
                    actual_zip_path,
                    skill_name_hint=skill_name_hint,
                    archive_name=Path(zip_path).name,
                )
            if result["ok"]:
                result["message"] = await sync_skill_change(result["message"])
            if self.reviewer is not None:
                result = await self.reviewer.review(result)
            return json.dumps(result, ensure_ascii=False)
        except SkillZipPathError as exc:
            logger.exception("install_skill failed")
            return json.dumps(failed_result(str(exc)), ensure_ascii=False)
        except Exception:
            logger.exception("install_skill failed")
            return json.dumps(
                failed_result("安装准备失败，请查看日志。"), ensure_ascii=False
            )


# ---------------------------------------------------------------------------
# UpdateSkillFromZipTool
# ---------------------------------------------------------------------------


@dataclass
class UpdateSkillFromZipTool(FunctionTool):
    """Update an existing Skill from a ZIP file."""

    name: str = "update_skill_from_zip"
    description: str = (
        "从 ZIP 文件更新已存在的 Skill。需要管理员权限。会覆盖 Skill 的所有文件。"
        "更新前进行静态扫描，所有结果均包含 scan 报告；阻断时保留旧版本。"
        "请按返回的 review_language 向用户说明审查结果。"
    )
    installer: SkillInstallService = field(default_factory=SkillInstallService)
    reviewer: ScanReview | None = None
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "要更新的 Skill 名称",
                },
                "zip_path": {
                    "type": "string",
                    "description": _ZIP_PATH_HELP,
                },
                "confirm": {
                    "type": "boolean",
                    "description": "确认覆盖更新，必须为 true 才会执行",
                },
            },
            "required": ["skill_name", "zip_path", "confirm"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        skill_name: str = "",
        zip_path: str = "",
        confirm: bool = False,
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return json.dumps(
                failed_result(err, code="permission_denied"),
                ensure_ascii=False,
            )
        if not confirm:
            return json.dumps(
                failed_result(
                    "请将 confirm 参数设为 true 以确认覆盖更新操作。",
                    code="confirmation_required",
                ),
                ensure_ascii=False,
            )
        if err := _validate_skill_name(skill_name):
            return json.dumps(
                failed_result(json.loads(err)["error"], code="invalid_name"),
                ensure_ascii=False,
            )
        if not zip_path:
            return json.dumps(failed_result("zip_path 不能为空。"), ensure_ascii=False)

        try:
            mgr = _get_skill_manager()
            umo, star_ctx = _extract_session_scope(context)
            if ws_conflict := await check_workspace_only_conflict(
                mgr,
                skill_name,
                umo,
                star_ctx,
                "，不支持通过全局 Skill 管理更新。",
            ):
                return json.dumps(
                    failed_result(ws_conflict, code="readonly_skill"),
                    ensure_ascii=False,
                )
            async with _resolve_zip_path(zip_path, context) as actual_zip_path:
                result = await self.installer.run(
                    mgr,
                    actual_zip_path,
                    operation="replace",
                    skill_name=skill_name,
                )
            if result["ok"]:
                result["message"] = await sync_skill_change(result["message"])
            if self.reviewer is not None:
                result = await self.reviewer.review(result)
            return json.dumps(result, ensure_ascii=False)
        except SkillZipPathError as exc:
            logger.exception("update_skill_from_zip failed")
            return json.dumps(failed_result(str(exc)), ensure_ascii=False)
        except Exception:
            logger.exception("update_skill_from_zip failed")
            return json.dumps(
                failed_result("更新准备失败，请查看日志。"), ensure_ascii=False
            )
