"""Skills management FunctionTool classes for LLM tool-calling."""

from __future__ import annotations

import asyncio
import json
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
from ..services.skill_catalog import SkillCatalog, SkillCatalogError
from ..services.skill_install import SkillInstallService, failed_result
from .utils import admin_permission_error

_SKILL_SELECTOR_HELP = "清单中的完整 resource_key 或唯一的 Skill 名称。"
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


def _ok(data: Any = None, message: str = "") -> str:
    result: dict[str, Any] = {"ok": True}
    if data is not None:
        result["data"] = data
    if message:
        result["message"] = message
    return json.dumps(result, ensure_ascii=False)


def _err(error: str) -> str:
    return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def _get_skill_manager() -> SkillManager:
    return SkillManager()


def _extract_session_scope(context: Any) -> tuple[str, Any]:
    inner = getattr(context, "context", None)
    event = getattr(inner, "event", None)
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    star_ctx = getattr(inner, "context", None)
    return umo, star_ctx


async def _tool_catalog(context: ContextWrapper[AstrAgentContext]) -> SkillCatalog:
    return await SkillCatalog.load(
        _get_skill_manager(), *_extract_session_scope(context)
    )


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
        "列出各来源的 Skill、资源键及全局开关，包括禁用项。"
        "工作区项目仅表示已发现；本次可用的 Skills 和路径以宿主注入为准。无需管理员权限。"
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
            catalog = await _tool_catalog(context)
            return _ok(data=catalog.inventory())
        except SkillCatalogError as exc:
            return _err(str(exc))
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
    description: str = "打开指定本地或插件 Skill 的全局开关。需要管理员权限。"
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": _SKILL_SELECTOR_HELP,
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
        try:
            catalog = await _tool_catalog(context)
            await catalog.set_enabled(skill_name, True)
            return _ok(message=f"已启用 Skill: {skill_name}。{_REFRESH_HINT}")
        except SkillCatalogError as exc:
            return _err(str(exc))
        except Exception:
            logger.exception("enable_skill failed")
            return _err("启用 Skill 失败，请查看日志。")


# ---------------------------------------------------------------------------
# DisableSkillTool
# ---------------------------------------------------------------------------


@dataclass
class DisableSkillTool(FunctionTool):
    """Disable a specified Skill."""

    name: str = "disable_skill"
    description: str = "关闭指定本地或插件 Skill 的全局开关。需要管理员权限。"
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": _SKILL_SELECTOR_HELP,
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
        try:
            catalog = await _tool_catalog(context)
            await catalog.set_enabled(skill_name, False)
            return _ok(message=f"已禁用 Skill: {skill_name}。{_REFRESH_HINT}")
        except SkillCatalogError as exc:
            return _err(str(exc))
        except Exception:
            logger.exception("disable_skill failed")
            return _err("禁用 Skill 失败，请查看日志。")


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
                    "description": _SKILL_SELECTOR_HELP,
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
        try:
            catalog = await _tool_catalog(context)
            catalog.delete(skill_name)
            message = await sync_skill_change(
                f"已删除 Skill: {skill_name}。{_REFRESH_HINT}"
            )
            return _ok(message=message)
        except SkillCatalogError as exc:
            return _err(str(exc))
        except Exception:
            logger.exception("delete_skill failed")
            return _err("删除 Skill 失败，请查看日志。")


# ---------------------------------------------------------------------------
# InstallSkillTool
# ---------------------------------------------------------------------------


@dataclass
class InstallSkillTool(FunctionTool):
    """Install a Skill from a ZIP file."""

    name: str = "install_skill"
    description: str = (
        "从 ZIP 新建本地 Skill，不覆盖已有本地目录。需要管理员权限。"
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
        "从 ZIP 替换选中本地 Skill 的全部文件。需要管理员权限。"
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
                    "description": _SKILL_SELECTOR_HELP,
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
        if not zip_path:
            return json.dumps(failed_result("zip_path 不能为空。"), ensure_ascii=False)

        try:
            catalog = await _tool_catalog(context)
            target = catalog.local_target(skill_name, "更新")
            async with _resolve_zip_path(zip_path, context) as actual_zip_path:
                result = await self.installer.run(
                    catalog.manager,
                    actual_zip_path,
                    operation="replace",
                    skill_name=target.name,
                )
            if result["ok"]:
                result["message"] = await sync_skill_change(result["message"])
            if self.reviewer is not None:
                result = await self.reviewer.review(result)
            return json.dumps(result, ensure_ascii=False)
        except SkillCatalogError as exc:
            return json.dumps(
                failed_result(str(exc), code=exc.code), ensure_ascii=False
            )
        except SkillZipPathError as exc:
            logger.exception("update_skill_from_zip failed")
            return json.dumps(failed_result(str(exc)), ensure_ascii=False)
        except Exception:
            logger.exception("update_skill_from_zip failed")
            return json.dumps(
                failed_result("更新准备失败，请查看日志。"), ensure_ascii=False
            )
