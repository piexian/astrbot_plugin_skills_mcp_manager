"""Skills & MCP Manager Plugin - main entry point.

Provides LLM tool interfaces and user commands for managing AstrBot Skills and MCP servers.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import stat
import tempfile
import time
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.agents import AgentPermissions
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.core.skills.skill_manager import SkillInfo, SkillManager
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.session_waiter import (
    SessionController,
    SessionFilter,
    session_waiter,
)

from .services.review_language import confirmation_word
from .services.scan_delivery import ScanDelivery
from .services.scan_review import ScanReview
from .services.skill_catalog import SkillCatalog, SkillCatalogError
from .services.skill_install import SkillInstallService, failed_result
from .services.skill_sources import SkillSources, SourceError
from .tools import (
    AddMcpServerTool,
    DeleteSkillTool,
    DisableMcpServerTool,
    DisableSkillTool,
    EnableMcpServerTool,
    EnableSkillTool,
    GetMcpServerConfigTool,
    InstallSkillTool,
    ListMcpServersTool,
    ListSkillsTool,
    RemoveMcpServerTool,
    UpdateMcpServerTool,
    UpdateSkillFromZipTool,
)
from .tools.skill_tools import sync_skill_change
from .tools.utils import mask_sensitive

_MCP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MCP_CONFIG_TIMEOUT = 60


class _ManagementSessionFilter(SessionFilter):
    def __init__(self, origin: AstrMessageEvent) -> None:
        self.session_id = self.filter(origin)

    def filter(self, event: AstrMessageEvent) -> str:
        return json.dumps(
            ["skills_mcp_manager", event.unified_msg_origin, event.get_sender_id()]
        )

    def matches(self, event: AstrMessageEvent) -> bool:
        return self.filter(event) == self.session_id


async def _wait_for_prompted_reply(
    origin: AstrMessageEvent,
    session_filter: _ManagementSessionFilter,
    waiter,
    prompt: str,
    timeout: float,
    submitted: Callable[[], bool],
    timeout_message: str,
) -> bool:
    async def wait_for_reply() -> bool:
        try:
            await waiter(origin, session_filter=session_filter)
        except TimeoutError:
            return False
        return True

    async def send_to_origin(text: str) -> None:
        async with asyncio.timeout(timeout):
            await origin.send(origin.plain_result(text))

    # AstrBot registers the filter and session before the waiter first yields.
    reply = asyncio.create_task(wait_for_reply())
    delivery = asyncio.create_task(send_to_origin(prompt))
    try:
        done, _ = await asyncio.wait(
            (reply, delivery), return_when=asyncio.FIRST_COMPLETED
        )
        if delivery in done:
            delivery.result()
        in_time = await reply
        if submitted():
            await delivery
    finally:
        reply.cancel()
        delivery.cancel()
        await asyncio.gather(reply, delivery, return_exceptions=True)

    if not in_time:
        await send_to_origin(timeout_message)
    return in_time


async def _skill_upload_path(event: AstrMessageEvent, attachment: Comp.File) -> str:
    if type(attachment) is not Comp.File or not attachment.url:
        return await attachment.get_file()

    # Only the native downloader changes file_ on this private component.
    original = attachment.file_ or ""
    native = Comp.File(name=attachment.name or "", file=original, url=attachment.url)
    path = await native.get_file()
    if (
        native.file_ != original
        and native.file_ == path
        and Path(path).parent == Path(get_astrbot_temp_path())
    ):
        event.track_temporary_local_file(path)
    return path


def _skill_link_arguments(*args):
    values = [value for value in args if value and value != "--force"]
    if len(values) > 2 or (values and not values[0].startswith("https://")):
        raise ValueError("参数无效")
    return (
        values[0] if values else "",
        values[1] if len(values) == 2 else "",
        "--force" in args,
    )


class Main(star.Star):
    """Skills & MCP Manager Plugin"""

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.config = config
        self.skill_installer = SkillInstallService(
            config.get("skill_scan_mode", "enforce")
        )
        self.skill_sources = SkillSources(
            config.get("skill_github_token", ""), config.get("skillhub_api_key", "")
        )
        self._active_management_sessions: set[str] = set()
        review_language = config.get("skill_review_language", "简体中文")
        self.scan_delivery = ScanDelivery(self, language=review_language)
        self.scan_review = ScanReview(
            context,
            config.get("skill_review_provider_id", ""),
            language=review_language,
        )
        self.skill_confirm_timeout = max(
            1, int(config.get("skill_confirm_timeout", 300))
        )

        # Read diff mode settings
        diff_mode = bool(config.get("diff_mode", False))
        diff_threshold = int(config.get("diff_match_threshold", 100))
        # Clamp to valid range [50, 100]
        diff_threshold = max(50, min(100, diff_threshold))

        # Register LLM tools
        context.add_llm_tools(
            # Skills tools
            ListSkillsTool(),
            EnableSkillTool(),
            DisableSkillTool(),
            DeleteSkillTool(),
            InstallSkillTool(installer=self.skill_installer, reviewer=self.scan_review),
            UpdateSkillFromZipTool(
                installer=self.skill_installer, reviewer=self.scan_review
            ),
            # MCP tools
            ListMcpServersTool(),
            GetMcpServerConfigTool(),
            EnableMcpServerTool(),
            DisableMcpServerTool(),
            AddMcpServerTool(),
            UpdateMcpServerTool(
                diff_mode=diff_mode,
                diff_match_threshold=diff_threshold,
            ),
            RemoveMcpServerTool(),
        )

    @filter.on_llm_request()
    async def inject_skill_scan_reports(self, event: AstrMessageEvent, req) -> None:
        await self.scan_delivery.inject_pending(event, req)

    @filter.on_llm_response()
    async def acknowledge_skill_scan_reports(
        self, event: AstrMessageEvent, resp
    ) -> None:
        await self.scan_delivery.acknowledge_response(event, resp)

    async def _prepare_skill_upload(
        self,
        event: AstrMessageEvent,
        attachment,
        *,
        operation: str = "install",
        target: SkillInfo | None = None,
        force: bool = False,
    ):
        prepared = None
        try:
            if not AgentPermissions.from_event(event).is_admin:
                result = failed_result(
                    "本条消息无管理员权限，不能安装或更新 Skill。",
                    code="permission_denied",
                )
            else:
                mgr = SkillManager()
                file_path = await _skill_upload_path(event, attachment)
                result, prepared = await self.skill_installer.prepare(
                    mgr,
                    file_path,
                    operation=operation,
                    skill_name=target.name if target else "",
                    file_name=attachment.name,
                    archive_name=attachment.name,
                    force=force,
                )
        except Exception:
            logger.exception("Skill upload preparation failed")
            result = failed_result("无法取得上传文件或初始化安装服务。")
        return await self._show_skill_report(event, result), prepared

    async def _prepare_skill_link(
        self, event, url, selection="", *, target: SkillInfo | None = None, force=False
    ):
        prepared = None
        try:
            if not AgentPermissions.from_event(event).is_admin:
                result = failed_result(
                    "本条消息无管理员权限，不能安装或更新 Skill。",
                    code="permission_denied",
                )
            else:
                mgr = SkillManager()
                bundle = await self.skill_sources.resolve(url, selection)
                with tempfile.TemporaryDirectory(prefix="skill_link_") as tmp:
                    archive = Path(tmp) / "skill.zip"
                    name = target.name if target else bundle.name
                    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
                        for path, content in bundle.files.items():
                            zf.writestr(name + "/" + path, content)
                    result, prepared = await self.skill_installer.prepare(
                        mgr,
                        str(archive),
                        operation="replace" if target else "install",
                        skill_name=target.name if target else "",
                        force=force,
                    )
                result["source"] = bundle.provenance
        except SourceError as exc:
            result = failed_result(str(exc), code="source_unavailable")
        except Exception:
            logger.exception("Skill link preparation failed")
            result = failed_result(
                "链接解析或下载失败，未安装 Skill。", code="source_unavailable"
            )
        return await self._show_skill_report(event, result), prepared

    async def _show_skill_report(self, event, result):
        result = await self.scan_review.review(result)
        if self.scan_review.provider_id:
            review = result["model_review"]
            if review["status"] == "completed":
                await event.send(event.plain_result(review["opinion"]))
            else:
                await event.send(
                    event.plain_result(
                        "审查模型未返回报告，以下是静态检查结果：\n"
                        + json.dumps(result, ensure_ascii=False, indent=2)
                    )
                )
        else:
            await self.scan_delivery.deliver(event, result)
        return result

    # ==================== Utility methods ====================

    @staticmethod
    def _format_file_size(size: int) -> str:
        """Format file size for display."""
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024:
                return f"{size:.1f}{unit}"
            size /= 1024
        return f"{size:.1f}TB"

    @classmethod
    def _skill_file_tree(cls, root: Path, indent: str = "") -> Iterator[str]:
        for entry in sorted(root.iterdir()):
            info = entry.lstat()
            label = indent + entry.name
            if stat.S_ISLNK(info.st_mode) or entry.is_junction():
                yield f"{label} [符号链接]"
            elif stat.S_ISDIR(info.st_mode):
                yield f"{label}/"
                yield from cls._skill_file_tree(entry, indent + "  ")
            else:
                yield f"{label} ({cls._format_file_size(info.st_size)})"

    # ==================== Skill Command Group ====================

    @filter.command_group("skill")
    def skill_group(self) -> None:
        """Skill 管理命令组"""

    async def _skill_catalog(self, event: AstrMessageEvent) -> SkillCatalog:
        return await SkillCatalog.load(
            SkillManager(), event.unified_msg_origin, self.context
        )

    @skill_group.command("ls")
    async def skill_ls(self, event: AstrMessageEvent) -> None:
        """列出所有 Skills（全局、插件级与当前会话工作区分开展示）"""
        try:
            catalog = await self._skill_catalog(event)
        except SkillCatalogError as exc:
            event.set_result(MessageEventResult().message(f"[失败] {exc}"))
            return

        data = catalog.inventory()
        lines = []
        for group, title in (
            ("global_skills", "全局 Skills"),
            ("plugin_skills", "插件级 Skills（文件只读）"),
            ("workspace_skills", "当前工作区 Skills（只读）"),
        ):
            lines.append(f"{title}:")
            if group == "workspace_skills" and catalog.workspace_error:
                lines.append(f"  [查询失败] {catalog.workspace_error}")
                continue
            if not data[group]:
                lines.append("  暂无 Skills")
            for item in data[group]:
                status = "已发现"
                if item["active"] is not None:
                    status = "全局已启用" if item["active"] else "全局已禁用"
                if item["scope"] == "plugin":
                    label = "内置只读" if item["preset"] else "只读"
                    label = f"插件级:{item['plugin_name']}·{label}"
                else:
                    label = {
                        "workspace": "工作区级·只读",
                        "sandbox_only": "沙盒预置·只读",
                        "both": "全局·本地+沙盒",
                        "local_only": "全局·本地",
                    }[item["source_type"]]
                lines.append(
                    f"  [{status}] [{label}] {item['name']} ({item['resource_key']}): "
                    f"{item.get('read_error') or item['description'] or '无描述'}"
                )
        lines.append(data["workspace_note"])
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))

    async def _set_skill_enabled(
        self, event: AstrMessageEvent, name: str, enabled: bool
    ) -> None:
        command = "on" if enabled else "off"
        action = "启用" if enabled else "禁用"
        if not name:
            event.set_result(
                MessageEventResult().message(f"用法: /skill {command} <名称或资源键>")
            )
            return
        try:
            catalog = await self._skill_catalog(event)
            await catalog.set_enabled(name, enabled)
            text = f"[成功] 已{action} Skill: {name}\n提示: 下一次对话生效"
        except SkillCatalogError as exc:
            text = f"[失败] {exc}"
        except Exception:
            logger.exception("Could not set Skill switch")
            text = f"[失败] {action}失败，请查看日志"
        event.set_result(MessageEventResult().message(text))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("on")
    async def skill_on(self, event: AstrMessageEvent, name: str = "") -> None:
        """启用 Skill"""
        await self._set_skill_enabled(event, name, True)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("off")
    async def skill_off(self, event: AstrMessageEvent, name: str = "") -> None:
        """禁用 Skill"""
        await self._set_skill_enabled(event, name, False)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("del")
    async def skill_del(self, event: AstrMessageEvent, name: str = "") -> None:
        """删除 Skill"""
        if not name:
            event.set_result(
                MessageEventResult().message("用法: /skill del <名称或资源键>")
            )
            return
        try:
            catalog = await self._skill_catalog(event)
            catalog.delete(name)
            message = await sync_skill_change(
                f"[成功] 已删除 Skill: {name}\n提示: 下一次对话生效"
            )
            event.set_result(MessageEventResult().message(message))
        except SkillCatalogError as exc:
            event.set_result(MessageEventResult().message(f"[失败] {exc}"))
        except Exception:
            logger.exception(f"skill_del failed for {name}")
            event.set_result(
                MessageEventResult().message("[失败] 删除失败，请查看日志")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("files")
    async def skill_files(self, event: AstrMessageEvent, name: str = "") -> None:
        """列出 Skill 文件结构"""
        if not name:
            event.set_result(
                MessageEventResult().message("用法: /skill files <名称或资源键>")
            )
            return
        try:
            catalog = await self._skill_catalog(event)
            skill_dir = catalog.readable_directory(name)
            lines = [f"Skill {name} 文件结构:\n"]
            lines.extend(self._skill_file_tree(skill_dir))
            text = "\n".join(lines)
        except SkillCatalogError as exc:
            text = f"[失败] {exc}"
        except (OSError, RuntimeError):
            logger.exception("skill_files failed")
            text = "[失败] 无法列出文件，请查看日志"
        event.set_result(MessageEventResult().message(text).use_t2i(False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("read")
    async def skill_read(
        self, event: AstrMessageEvent, name: str = "", file: str = ""
    ) -> None:
        """读取 Skill 文件内容"""
        if not name or not file:
            event.set_result(
                MessageEventResult().message(
                    "用法: /skill read <名称或资源键> <文件路径>"
                )
            )
            return
        try:
            catalog = await self._skill_catalog(event)
            skill_dir = catalog.readable_directory(name)
            relative = Path(file)
            if relative.anchor or ".." in relative.parts:
                raise SkillCatalogError("unsafe_path", "非法文件路径")
            file_path = (skill_dir / relative).resolve()
            if not file_path.is_relative_to(skill_dir):
                raise SkillCatalogError("unsafe_path", "非法文件路径")
            if not file_path.is_file():
                raise SkillCatalogError("missing_file", f"文件不存在: {file}")
            with file_path.open(encoding="utf-8") as stream:
                content = stream.read(5001)
            if len(content) > 5000:
                content = content[:5000] + "\n\n... (内容过长，已截断)"
            text = f"{file}:\n\n```\n{content}\n```"
        except SkillCatalogError as exc:
            text = f"[失败] {exc}"
        except (OSError, ValueError, RuntimeError):
            logger.exception("skill_read failed")
            text = "[失败] 读取失败，请查看日志"
        event.set_result(MessageEventResult().message(text).use_t2i(False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("install")
    async def skill_install(
        self,
        event: AstrMessageEvent,
        source: str = "",
        selection: str = "",
        force: str = "",
    ) -> None:
        """上传 Skill，先审查再等待精确确认。"""
        try:
            source, selection, forced = _skill_link_arguments(source, selection, force)
        except ValueError:
            await event.send(
                event.plain_result("用法: /skill install [链接] [技能名] [--force]")
            )
            event.stop_event()
            return
        await self._skill_upload_session(
            event, force=forced, source=source, selection=selection
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @skill_group.command("update")
    async def skill_update(
        self,
        event: AstrMessageEvent,
        name: str = "",
        source: str = "",
        selection: str = "",
        force: str = "",
    ) -> None:
        """上传更新，审查后等待确认；强制模式仍需要确认。"""
        try:
            source, selection, forced = _skill_link_arguments(source, selection, force)
        except ValueError:
            await event.send(
                event.plain_result(
                    "用法: /skill update <名称或资源键> [链接] [技能名] [--force]"
                )
            )
            event.stop_event()
            return
        if not name:
            await event.send(
                event.plain_result("用法: /skill update <名称或资源键> [--force]")
            )
            event.stop_event()
            return
        await self._skill_upload_session(
            event, skill_name=name, force=forced, source=source, selection=selection
        )

    @asynccontextmanager
    async def _management_session(
        self, origin: AstrMessageEvent
    ) -> AsyncIterator[_ManagementSessionFilter | None]:
        if not origin.get_sender_id():
            await origin.send(origin.plain_result("无法识别发起人，不能开始管理会话。"))
            origin.stop_event()
            yield None
            return

        if not AgentPermissions.from_event(origin).is_admin:
            await origin.send(
                origin.plain_result("本条消息无管理员权限，不能开始管理会话。")
            )
            origin.stop_event()
            yield None
            return

        session_filter = _ManagementSessionFilter(origin)
        key = session_filter.session_id
        if key in self._active_management_sessions:
            await origin.send(origin.plain_result("已有管理任务，请先完成当前任务。"))
            origin.stop_event()
            yield None
            return

        self._active_management_sessions.add(key)
        try:
            yield session_filter
        finally:
            self._active_management_sessions.discard(key)
            origin.stop_event()

    async def _skill_upload_session(
        self,
        origin: AstrMessageEvent,
        *,
        skill_name: str = "",
        force: bool = False,
        source: str = "",
        selection: str = "",
    ) -> None:
        async with self._management_session(origin) as session_filter:
            if session_filter is None:
                return
            target = None
            if skill_name:
                try:
                    catalog = await self._skill_catalog(origin)
                    target = catalog.local_target(skill_name, "更新")
                except SkillCatalogError as exc:
                    await origin.send(origin.plain_result(f"[失败] {exc}"))
                    return
            await self._run_skill_upload_session(
                origin,
                session_filter,
                target=target,
                force=force,
                source=source,
                selection=selection,
            )

    async def _run_skill_upload_session(
        self,
        origin: AstrMessageEvent,
        session_filter: _ManagementSessionFilter,
        *,
        target: SkillInfo | None = None,
        force: bool = False,
        source: str = "",
        selection: str = "",
    ) -> None:
        pending = []
        confirmed = False
        confirm_word = confirmation_word(self.scan_review.language)
        timeout = self.skill_confirm_timeout

        async def wait_for_skill_reply(handler, prompt, seconds, submitted):
            @session_waiter(timeout=seconds, record_history_chains=False)
            async def receive(controller: SessionController, event: AstrMessageEvent):
                if not session_filter.matches(event):
                    return
                try:
                    if not AgentPermissions.from_event(event).is_admin:
                        await event.send(
                            event.plain_result("管理员权限已失效，取消安装。")
                        )
                        controller.stop()
                        return
                    if event.message_str in {"结束", "取消", "done"}:
                        controller.stop()
                        return
                    await handler(controller, event)
                except asyncio.CancelledError:
                    # AstrBot leaves the waiter pending if the reply task is cancelled.
                    controller.future.cancel()
                    raise

            return await _wait_for_prompted_reply(
                origin,
                session_filter,
                receive,
                prompt,
                seconds,
                submitted,
                "等待超时，未安装或更新 Skill。请重新发起命令。",
            )

        async def queue_candidate(controller, event, result, candidate):
            if controller.future.done():
                if candidate is not None:
                    candidate.files.clear()
                    candidate.consumed = True
            elif candidate is None:
                await event.send(
                    event.plain_result("未进入待安装队列：" + result["error"])
                )
            else:
                pending.append(candidate)

        async def collect_upload(
            controller: SessionController, event: AstrMessageEvent
        ) -> None:
            attachments = [
                msg for msg in event.get_messages() if isinstance(msg, Comp.File)
            ]
            if not attachments:
                link = event.message_str.strip()
                if not link.startswith("https://"):
                    await event.send(
                        event.plain_result(
                            "请发送技能链接或 ZIP 文件；更新也可发送单个文件。发送“取消”结束。"
                        )
                    )
                    return
                try:
                    args = shlex.split(link)
                    if len(args) > 2:
                        raise ValueError()
                except ValueError:
                    await event.send(event.plain_result("请发送：链接 [技能名]。"))
                    return
                controller.keep(timeout=180, reset_timeout=True)
                result, candidate = await self._prepare_skill_link(
                    event,
                    args[0],
                    args[1] if len(args) > 1 else "",
                    target=target,
                    force=force,
                )
                await queue_candidate(controller, event, result, candidate)

            for attachment in attachments:
                if controller.future.done():
                    return
                is_zip = (attachment.name or "").lower().endswith(".zip")
                if not target and not is_zip:
                    await event.send(event.plain_result("安装仅支持 ZIP 文件。"))
                    continue
                controller.keep(timeout=120, reset_timeout=True)
                operation = "install"
                if target:
                    operation = "replace" if is_zip else "file"
                result, candidate = await self._prepare_skill_upload(
                    event,
                    attachment,
                    operation=operation,
                    target=target,
                    force=force,
                )
                await queue_candidate(controller, event, result, candidate)
            controller.stop()

        # Replies queued during upload stay with the upload waiter, not this one.
        async def confirm(controller: SessionController, event: AstrMessageEvent):
            nonlocal confirmed
            if time.monotonic() >= deadline:
                controller.stop(TimeoutError("确认超时"))
                return
            if event.created_at < confirmation_started:
                return
            messages = event.get_messages()
            if (
                event.message_str != confirm_word
                or any(not isinstance(msg, Comp.Plain) for msg in messages)
                or "".join(msg.text for msg in messages) != confirm_word
            ):
                await event.send(
                    event.plain_result(
                        f"尚未安装。仅接受纯文本“{confirm_word}”，其他回复不会延长确认期限。"
                    )
                )
                return
            confirmed = True
            controller.stop()

        mode = (
            f"Skill 更新模式: {target.resource_ref.key}" if target else "Skill 安装模式"
        )
        if force:
            mode += "\n已启用 --force，内容分析不阻断安装；路径和包结构检查仍执行。"
        cancelled = "操作已取消，未安装或更新 Skill。"
        try:
            if source:
                await origin.send(
                    origin.plain_result(mode + "\n正在解析并下载技能链接。")
                )
                result, candidate = await self._prepare_skill_link(
                    origin, source, selection, target=target, force=force
                )
                if candidate is None:
                    await origin.send(origin.plain_result("未安装：" + result["error"]))
                    return
                pending.append(candidate)
            else:
                prompt = (
                    mode
                    + "\n请在 120 秒内发送技能链接或上传文件。收到审查报告后再确认。"
                )
                if not await wait_for_skill_reply(
                    collect_upload, prompt, 120, lambda: bool(pending)
                ):
                    return
                if not pending:
                    await origin.send(origin.plain_result(cancelled))
                    return

            names = "；".join(p.result["data"]["skill_name"] for p in pending)
            prompt = f"尚未安装/更新。待确认内容：{names}"
            if force:
                prompt += "\n强制模式：将忽略内容分析结果，但仍需确认。"
            prompt += f"\n请在 {timeout} 秒内仅发送“{confirm_word}”；超时不安装。"
            confirmation_started = time.time()
            deadline = time.monotonic() + timeout
            if not await wait_for_skill_reply(
                confirm, prompt, timeout, lambda: confirmed
            ):
                return
            if not confirmed:
                await origin.send(origin.plain_result(cancelled))
                return
            for candidate in pending:
                result = await self.skill_installer.commit(candidate)
                if result["ok"]:
                    message = await sync_skill_change(result["message"])
                else:
                    message = result["error"]
                await origin.send(origin.plain_result(message))
        finally:
            for candidate in pending:
                candidate.files.clear()
                candidate.consumed = True
            pending.clear()

    # ==================== MCP Command Group ====================

    @filter.command_group("mcp")
    def mcp_group(self) -> None:
        """MCP 服务器管理命令组"""

    @mcp_group.command("ls")
    async def mcp_ls(self, event: AstrMessageEvent) -> None:
        """列出所有 MCP 服务器"""
        tool_mgr = self.context.get_llm_tool_manager()
        config = tool_mgr.load_mcp_config()
        runtime = tool_mgr.mcp_server_runtime_view

        lines = ["MCP 服务器列表:\n"]
        for name, cfg in config.get("mcpServers", {}).items():
            if not isinstance(cfg, dict):
                continue
            active = cfg.get("active", False)
            if active and name in runtime:
                status = "[运行中]"
            elif active:
                status = "[已启用]"
            else:
                status = "[已禁用]"
            lines.append(f"  {status} {name}")

        if not config.get("mcpServers"):
            lines.append("  暂无 MCP 服务器")

        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("on")
    async def mcp_on(self, event: AstrMessageEvent, name: str = "") -> None:
        """启用 MCP 服务器"""
        if not name:
            event.set_result(MessageEventResult().message("用法: /mcp on <名称>"))
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return
        try:
            tool_mgr = self.context.get_llm_tool_manager()
            config = tool_mgr.load_mcp_config()
            servers = config.get("mcpServers", {})
            if name not in servers:
                event.set_result(
                    MessageEventResult().message(f"[失败] MCP 服务器不存在: {name}")
                )
                return

            server_config = servers[name]

            # Connect first, then persist on success
            await tool_mgr.enable_mcp_server(name, server_config, timeout=30)

            server_config["active"] = True
            config["mcpServers"][name] = server_config
            if not tool_mgr.save_mcp_config(config):
                logger.error(f"mcp_on: save_mcp_config failed for {name}")
                event.set_result(
                    MessageEventResult().message(
                        f"[警告] 已启用 MCP: {name}，但保存配置失败，重启后需要手动执行 /mcp on {name}"
                    )
                )
                return

            event.set_result(
                MessageEventResult().message(
                    f"[成功] 已启用 MCP: {name}\n提示: 下一次对话生效"
                )
            )
        except TimeoutError:
            event.set_result(
                MessageEventResult().message(f"[失败] 启用 MCP 服务器 {name} 超时")
            )
        except Exception:
            logger.exception(f"mcp_on failed for {name}")
            event.set_result(
                MessageEventResult().message("[失败] 启用失败，请查看日志")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("off")
    async def mcp_off(self, event: AstrMessageEvent, name: str = "") -> None:
        """禁用 MCP 服务器"""
        if not name:
            event.set_result(MessageEventResult().message("用法: /mcp off <名称>"))
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return
        try:
            tool_mgr = self.context.get_llm_tool_manager()
            config = tool_mgr.load_mcp_config()
            servers = config.get("mcpServers", {})
            if name not in servers:
                event.set_result(
                    MessageEventResult().message(f"[失败] MCP 服务器不存在: {name}")
                )
                return

            # Stop runtime first, then persist on success
            if name in tool_mgr.mcp_server_runtime_view:
                await tool_mgr.disable_mcp_server(name, timeout=10)

            servers[name]["active"] = False
            if not tool_mgr.save_mcp_config(config):
                logger.error(f"mcp_off: save_mcp_config failed for {name}")
                event.set_result(
                    MessageEventResult().message(
                        f"[警告] 已禁用 MCP: {name}，但保存配置失败，重启后需要手动执行 /mcp off {name}"
                    )
                )
                return

            event.set_result(
                MessageEventResult().message(
                    f"[成功] 已禁用 MCP: {name}\n提示: 下一次对话生效"
                )
            )
        except TimeoutError:
            event.set_result(
                MessageEventResult().message(f"[失败] 禁用 MCP 服务器 {name} 超时")
            )
        except Exception:
            logger.exception(f"mcp_off failed for {name}")
            event.set_result(
                MessageEventResult().message("[失败] 禁用失败，请查看日志")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("del")
    async def mcp_del(self, event: AstrMessageEvent, name: str = "") -> None:
        """删除 MCP 服务器"""
        if not name:
            event.set_result(MessageEventResult().message("用法: /mcp del <名称>"))
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return
        try:
            tool_mgr = self.context.get_llm_tool_manager()
            config = tool_mgr.load_mcp_config()

            if name not in config.get("mcpServers", {}):
                event.set_result(
                    MessageEventResult().message(f"[失败] MCP 服务器不存在: {name}")
                )
                return

            # Disable first if running
            if name in tool_mgr.mcp_server_runtime_view:
                await tool_mgr.disable_mcp_server(name, timeout=10)

            del config["mcpServers"][name]
            if not tool_mgr.save_mcp_config(config):
                logger.error(f"mcp_del: save_mcp_config failed for {name}")
                event.set_result(
                    MessageEventResult().message(
                        f"[警告] 已从运行时移除 MCP: {name}，但保存配置失败"
                    )
                )
                return

            event.set_result(MessageEventResult().message(f"[成功] 已删除 MCP: {name}"))
        except Exception:
            logger.exception(f"mcp_del failed for {name}")
            event.set_result(
                MessageEventResult().message("[失败] 删除失败，请查看日志")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("config")
    async def mcp_config(self, event: AstrMessageEvent, name: str = "") -> None:
        """查看 MCP 服务器详细配置"""
        if not name:
            event.set_result(MessageEventResult().message("用法: /mcp config <名称>"))
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return

        tool_mgr = self.context.get_llm_tool_manager()
        config = tool_mgr.load_mcp_config()
        servers = config.get("mcpServers", {})

        if name not in servers:
            event.set_result(
                MessageEventResult().message(f"[失败] MCP 服务器不存在: {name}")
            )
            return

        server_config = servers[name]
        runtime = tool_mgr.mcp_server_runtime_view
        active = server_config.get("active", False)
        is_running = name in runtime

        lines = [f"MCP 服务器配置: {name}\n"]

        if is_running:
            status = "[运行中]"
        elif active:
            status = "[已启用]"
        else:
            status = "[已禁用]"
        lines.append(f"状态: {status}\n")

        # Config details
        lines.append("配置:")
        if "command" in server_config:
            lines.append("  类型: stdio")
            lines.append(f"  命令: {server_config['command']}")
            if "args" in server_config:
                lines.append(f"  参数: {' '.join(server_config['args'])}")
            if "env" in server_config:
                env_keys = list(server_config["env"].keys())
                lines.append(f"  环境变量: {', '.join(env_keys)} (已隐藏值)")
        elif "url" in server_config:
            transport = server_config.get("transport", "sse")
            lines.append(f"  类型: {transport}")
            lines.append(f"  URL: {server_config['url']}")
            if "headers" in server_config:
                header_keys = list(server_config["headers"].keys())
                lines.append(f"  Headers: {', '.join(header_keys)} (已隐藏值)")

        # Running tools
        if is_running:
            rt = runtime[name]
            tools = [t.name for t in rt.client.tools]
            if tools:
                lines.append(f"\n可用工具 ({len(tools)} 个):")
                for t in tools[:10]:
                    lines.append(f"  • {t}")
                if len(tools) > 10:
                    lines.append(f"  ... 还有 {len(tools) - 10} 个工具")

        # Masked full config
        masked = mask_sensitive(server_config)
        config_display = json.dumps(masked, ensure_ascii=False, indent=2)
        lines.append("\n完整配置 (已隐藏敏感信息):")
        lines.append(f"```json\n{config_display}\n```")

        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))

    @staticmethod
    async def _collect_mcp_config(
        origin: AstrMessageEvent, session_filter: _ManagementSessionFilter, prompt: str
    ) -> dict | None:
        submission: dict | None = None

        @session_waiter(timeout=_MCP_CONFIG_TIMEOUT)
        async def collect(
            controller: SessionController, event: AstrMessageEvent
        ) -> None:
            nonlocal submission
            if not session_filter.matches(event):
                return
            if not AgentPermissions.from_event(event).is_admin:
                await event.send(
                    event.plain_result("本条回复无管理员权限，操作已取消。")
                )
                controller.stop()
                return

            text = event.message_str.strip()
            if text.lower() in ("取消", "cancel", "exit", "quit"):
                await event.send(event.plain_result("操作已取消。"))
                controller.stop()
                return
            try:
                config = json.loads(text)
            except json.JSONDecodeError:
                config = None
            if not isinstance(config, dict):
                await event.send(
                    event.plain_result("[失败] JSON 格式错误，请重新发送配置对象。")
                )
                controller.keep(timeout=_MCP_CONFIG_TIMEOUT, reset_timeout=True)
                return

            submission = config
            controller.stop()

        await _wait_for_prompted_reply(
            origin,
            session_filter,
            collect,
            prompt,
            _MCP_CONFIG_TIMEOUT,
            lambda: submission is not None,
            "操作超时，请重新发送命令",
        )
        return submission

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("add")
    async def mcp_add(self, event: AstrMessageEvent, name: str = "") -> None:
        """交互式添加 MCP 服务器"""
        if not name:
            event.set_result(
                MessageEventResult().message("用法: /mcp add <服务器名称>")
            )
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return

        help_text = (
            "请发送 MCP 服务器配置（JSON 格式）:\n\n"
            '示例 (stdio):\n{"command": "uv", "args": ["tool", "run", "mcp-server"]}\n\n'
            '示例 (SSE):\n{"url": "https://example.com/mcp/sse", "transport": "sse"}\n\n'
            '示例 (HTTP):\n{"url": "https://example.com/mcp", "transport": "streamable_http"}\n\n'
            f"请在 {_MCP_CONFIG_TIMEOUT} 秒内回复配置，或发送「取消」。"
            "只接受发起人在本会话的回复。"
        )

        async with self._management_session(event) as session_filter:
            if session_filter is None:
                return
            server_config = await self._collect_mcp_config(
                event, session_filter, help_text
            )
            if server_config is None:
                return
            tool_mgr = self.context.get_llm_tool_manager()

            # Test connection
            try:
                await event.send(event.plain_result("正在测试连接..."))
                await tool_mgr.test_mcp_server_connection(server_config)
            except Exception:
                logger.exception("mcp_add connection test failed")
                await event.send(
                    event.plain_result("[失败] 连接测试失败，请检查配置或查看日志")
                )
                return

            # Save and enable
            server_config["active"] = True
            config = tool_mgr.load_mcp_config()
            config.setdefault("mcpServers", {})[name] = server_config
            if not tool_mgr.save_mcp_config(config):
                logger.error(f"mcp_add: save_mcp_config failed for {name}")
                await event.send(event.plain_result("[失败] 保存配置失败"))
                return

            try:
                await tool_mgr.enable_mcp_server(name, server_config, timeout=30)
                await event.send(
                    event.plain_result(
                        f"[成功] MCP 服务器 '{name}' 添加成功！\n"
                        "提示: 新工具将在下一次对话生效"
                    )
                )
            except Exception:
                # Rollback: remove the saved config entry
                logger.exception(f"mcp_add: enable failed for {name}")
                try:
                    rollback_config = tool_mgr.load_mcp_config()
                    rollback_config.get("mcpServers", {}).pop(name, None)
                    if not tool_mgr.save_mcp_config(rollback_config):
                        logger.error(f"mcp_add: rollback save also failed for {name}")
                except Exception:
                    logger.warning("MCP recovery failed", exc_info=True)
                await event.send(
                    event.plain_result("[失败] 启用失败，已回滚配置，请查看日志")
                )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mcp_group.command("update")
    async def mcp_update(self, event: AstrMessageEvent, name: str = "") -> None:
        """交互式更新 MCP 服务器配置"""
        if not name:
            event.set_result(MessageEventResult().message("用法: /mcp update <名称>"))
            return
        if not _MCP_NAME_RE.fullmatch(name):
            event.set_result(MessageEventResult().message(f"[失败] 无效名称: {name}"))
            return

        async with self._management_session(event) as session_filter:
            if session_filter is None:
                return
            tool_mgr = self.context.get_llm_tool_manager()
            config = tool_mgr.load_mcp_config()
            servers = config.get("mcpServers", {})
            if name not in servers:
                await event.send(event.plain_result(f"[失败] MCP 服务器不存在: {name}"))
                return
            current_config = servers[name]
            prompt = (
                f"更新 MCP 服务器: {name}\n"
                f"请在 {_MCP_CONFIG_TIMEOUT} 秒内回复新的 JSON 配置，或发送「取消」。"
                "只接受发起人在本会话的回复。"
            )
            new_config = await self._collect_mcp_config(event, session_filter, prompt)
            if new_config is None:
                return

            # Preserve active if not specified
            if "active" not in new_config:
                new_config["active"] = current_config.get("active", True)

            # Test connection
            try:
                await event.send(event.plain_result("正在测试新配置..."))
                await tool_mgr.test_mcp_server_connection(new_config)
            except Exception:
                logger.exception("mcp_update connection test failed")
                await event.send(
                    event.plain_result("[失败] 连接测试失败，请检查配置或查看日志")
                )
                return

            # Disable old if running
            was_active = current_config.get("active", True)
            was_running = name in tool_mgr.mcp_server_runtime_view
            if was_active:
                try:
                    await tool_mgr.disable_mcp_server(name)
                except Exception:
                    logger.warning("MCP recovery failed", exc_info=True)

            # Save new config
            config["mcpServers"][name] = new_config
            if not tool_mgr.save_mcp_config(config):
                # Rollback: restore old config
                config["mcpServers"][name] = current_config
                if not tool_mgr.save_mcp_config(config):
                    logger.error(f"mcp_update: rollback save also failed for {name}")
                    await event.send(
                        event.plain_result(
                            "[失败] 保存配置失败，且回滚也未成功，请手动检查配置文件"
                        )
                    )
                    return
                if was_running:
                    try:
                        await tool_mgr.enable_mcp_server(
                            name, current_config, timeout=30
                        )
                    except Exception:
                        logger.warning("MCP recovery failed", exc_info=True)
                await event.send(event.plain_result("[失败] 保存配置失败，已回滚"))
                return

            # Re-enable if active
            if new_config.get("active", True):
                try:
                    await tool_mgr.enable_mcp_server(name, new_config, timeout=30)
                except Exception:
                    # Rollback: restore old config and re-enable
                    logger.exception(f"mcp_update: enable failed for {name}")
                    config["mcpServers"][name] = current_config
                    if not tool_mgr.save_mcp_config(config):
                        logger.error(f"mcp_update: rollback save failed for {name}")
                        await event.send(
                            event.plain_result(
                                "[失败] 启用新配置失败，且回滚也未成功，请手动检查配置文件"
                            )
                        )
                        return
                    if was_running:
                        try:
                            await tool_mgr.enable_mcp_server(
                                name, current_config, timeout=30
                            )
                        except Exception:
                            logger.warning("MCP recovery failed", exc_info=True)
                    await event.send(
                        event.plain_result(
                            "[失败] 启用新配置失败，已回滚旧配置，请查看日志"
                        )
                    )
                    return

            await event.send(
                event.plain_result(
                    f"[成功] MCP 服务器 '{name}' 更新成功！\n"
                    "提示: 变更将在下一次对话生效"
                )
            )
