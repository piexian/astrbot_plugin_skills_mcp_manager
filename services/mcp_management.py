"""Coordinate MCP configuration writes and runtime changes through AstrBot."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal

from astrbot.api import logger, star
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.provider.func_tool_manager import (
    DEFAULT_MCP_CONFIG,
    FunctionToolManager,
)

McpAction = Literal["add", "update", "enable", "disable", "remove"]
_VERBS = {
    "add": "添加",
    "update": "更新",
    "enable": "启用",
    "disable": "禁用",
    "remove": "删除",
}


class McpManagementError(ValueError):
    """A management failure safe to report to the requesting session."""


def valid_mcp_name(name: str) -> bool:
    return isinstance(name, str) and bool(name.strip()) and name.isprintable()


@contextmanager
def _host_errors(message: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        reason = f"{message}（{type(exc).__name__}）。"
        logger.error("%s", reason)
        raise McpManagementError(reason) from exc


def get_query_manager(context: star.Context) -> FunctionToolManager:
    with _host_errors("无法获取 MCP 工具管理器"):
        return context.get_llm_tool_manager()


def _read(manager: FunctionToolManager) -> dict | None:
    with _host_errors("无法读取 MCP 配置文件"):
        if not Path(manager.mcp_config_path).exists():
            return None
        doc = manager.load_mcp_config()
    # On a read error AstrBot returns its shared default instead of raising.
    if doc is DEFAULT_MCP_CONFIG or not (
        isinstance(doc, dict) and isinstance(doc.get("mcpServers"), dict)
    ):
        raise McpManagementError("MCP 配置文件损坏或无法读取，请检查 mcp_server.json。")
    return doc


def current_server(manager: FunctionToolManager, name: str) -> dict:
    servers = (_read(manager) or {}).get("mcpServers", {})
    if name not in servers:
        raise McpManagementError(f"MCP 服务器不存在: {name}")
    if not isinstance(servers[name], dict):
        raise McpManagementError("目标服务器的配置不是 JSON 对象。")
    return servers[name]


def _configured_transport(config: dict) -> str:
    nested = config.get("mcpServers")
    if nested:
        if not isinstance(nested, dict):
            return "unknown"
        config = next(iter(nested.values()))
        if not isinstance(config, dict):
            return "unknown"
    if "url" not in config:
        return "stdio"
    transport = config.get("transport") or config.get("type") or "auto"
    return transport if transport in ("sse", "streamable_http", "auto") else "unknown"


def _server_summaries(manager: FunctionToolManager, servers: dict) -> list[dict]:
    registered: dict[str, list[dict[str, str]]] = {}
    for tool in manager.func_list:
        if isinstance(tool, MCPTool) and tool.mcp_server_name in servers:
            registered.setdefault(tool.mcp_server_name, []).append(
                {"raw_name": tool.mcp_tool.name, "model_name": tool.name}
            )

    rows = []
    for name, config in servers.items():
        if not isinstance(config, dict):
            continue
        active = bool(config.get("active", True))
        status = "enabled" if active else "disabled"
        tools = []
        runtime = manager.mcp_server_runtime_view.get(name)
        if runtime is not None:
            status = "running"
            tools = [tool.name for tool in runtime.client.tools]
        rows.append(
            {
                "name": name,
                "active": active,
                "status": status,
                "transport": _configured_transport(config),
                "tools": tools,
                "model_tools": registered.get(name, []),
            }
        )
    return rows


def list_server_summaries(manager: FunctionToolManager) -> list[dict]:
    servers = (_read(manager) or {}).get("mcpServers", {})
    with _host_errors("无法读取 MCP 服务器状态"):
        return _server_summaries(manager, servers)


def server_details(manager: FunctionToolManager, name: str) -> dict:
    # The tools package imports this service when registering its tools.
    from ..tools.utils import mask_sensitive

    config = current_server(manager, name)
    with _host_errors("无法读取 MCP 服务器状态"):
        summary = _server_summaries(manager, {name: config})[0]
        return {**summary, "config": mask_sensitive(config)}


def _matches(servers: dict, name: str, entry: dict | None) -> bool:
    if entry is None:
        return name not in servers
    # Python considers True and 1 equal even in nested config objects.
    current = json.dumps(servers.get(name), sort_keys=True)
    return current == json.dumps(entry, sort_keys=True)


def _with_entry(doc: dict, name: str, entry: dict | None) -> dict:
    servers = doc["mcpServers"].copy()
    if entry is None:
        servers.pop(name, None)
    else:
        servers[name] = entry
    return {**doc, "mcpServers": servers}


def _save(manager: FunctionToolManager, doc: dict) -> bool:
    try:
        with _host_errors("写入 MCP 配置文件失败"):
            if not Path(manager.mcp_config_path).parent.exists():
                manager.load_mcp_config()
            return manager.save_mcp_config(doc)
    except McpManagementError:
        return False


def _commit(
    manager: FunctionToolManager,
    before: dict | None,
    name: str,
    old: dict | None,
    new: dict | None,
) -> None:
    doc = before or {"mcpServers": {}}
    if _matches(doc["mcpServers"], name, new):
        return
    if _save(manager, _with_entry(doc, name, new)):
        return

    # A truncated file can only be repaired from the read immediately before save.
    repair = doc
    try:
        disk = _read(manager)
    except McpManagementError:
        disk = None
    else:
        if disk is None and before is None:
            raise McpManagementError("保存配置失败；磁盘上仍无 MCP 配置文件。")
    if disk is not None:
        servers = disk["mcpServers"]
        if _matches(servers, name, old):
            raise McpManagementError("保存配置失败；磁盘上的目标配置未变。")
        if not _matches(servers, name, new):
            raise McpManagementError("保存配置失败；磁盘目标已变化，保留了现值。")
        repair = _with_entry(disk, name, old)

    saved = _save(manager, repair)
    try:
        verified = _read(manager) == repair
    except McpManagementError:
        verified = False
    if not verified:
        raise McpManagementError(
            "保存配置失败；磁盘配置恢复失败，请检查 mcp_server.json。"
        )
    if not saved:
        raise McpManagementError("保存和恢复写入均报错；读回的磁盘配置与原值一致。")
    raise McpManagementError("保存配置失败；磁盘配置已恢复。")


async def _start(manager, name: str, config: dict, stop: asyncio.Event) -> None:
    await manager.enable_mcp_server(name, config, shutdown_event=stop, timeout=30)
    runtime = manager.mcp_server_runtime_view.get(name)
    if runtime is None or runtime.shutdown_event is not stop:
        raise McpManagementError("宿主没有启动本次请求的实例。")


async def _restore_runtime(manager, name, previous, stop, old, new, saving) -> str:
    failure = "原运行状态恢复失败，请检查服务"
    try:
        with _host_errors(failure):
            view = manager.mcp_server_runtime_view
            runtime = view.get(name)
            if runtime is not None and runtime.shutdown_event is stop:
                with (
                    suppress(McpManagementError),
                    _host_errors("恢复时断开新 MCP 实例失败"),
                ):
                    await manager.disable_mcp_server(name, timeout=10)
                if view.get(name) is runtime:
                    return "本次启动的实例未能停止。"
            runtime = view.get(name)
            if runtime is previous:
                if runtime is None:
                    return "服务未运行。"
                if runtime.shutdown_event.is_set():
                    return "旧实例仍在断开，尚未恢复运行。"
                return "原实例仍在宿主运行清单中。"
            if runtime is not None:
                return "运行实例已被替换，未改动现有连接。"

        try:
            disk = _read(manager) or {"mcpServers": {}}
        except McpManagementError:
            disk = None
        if (
            disk is not None
            and not _matches(disk["mcpServers"], name, old)
            and (not saving or not _matches(disk["mcpServers"], name, new))
        ):
            return "目标配置已变化，未按旧配置重连。"
        with _host_errors(failure):
            await _start(manager, name, old, asyncio.Event())
        return "旧服务已重新连接。"
    except McpManagementError as exc:
        return str(exc)
    except (TypeError, ValueError, RecursionError) as exc:
        logger.error("比较 MCP 恢复配置失败: %s", type(exc).__name__)
        return f"{failure}（{type(exc).__name__}）。"


class McpManagement:
    def __init__(self) -> None:
        self._write_lock = asyncio.Lock()

    async def change(
        self,
        manager: FunctionToolManager,
        action: McpAction,
        name: str,
        config: dict | None = None,
        *,
        expected: dict | None = None,
    ) -> str:
        if not valid_mcp_name(name):
            raise McpManagementError("MCP 名称必须是非空的可显示文本。")
        verb = _VERBS[action]
        old = None
        if action != "add":
            old = expected if expected is not None else current_server(manager, name)
        test = action in ("add", "update")
        if test:
            if not isinstance(config, dict) or not config:
                raise McpManagementError("config 不能为空，必须是一个 JSON 对象。")
            new = config.copy()
            if old is None:
                new["active"] = True
            else:
                new.setdefault("active", old.get("active", True))
        elif action == "remove":
            new = None
        else:
            new = {**old, "active": action == "enable"}

        view = manager.mcp_server_runtime_view
        active = new is not None and new["active"]

        def checked_config(*, committing: bool = False) -> dict | None:
            doc = _read(manager)
            servers = doc["mcpServers"] if doc is not None else {}
            if old is None and (name in servers or (not committing and name in view)):
                raise McpManagementError(f"MCP 服务器已存在: {name}")
            if not _matches(servers, name, old):
                raise McpManagementError("目标配置已更改或移除，请重新提交。")
            if active:
                namespace = MCPTool.server_namespace(name)
                for other in servers.keys() | view.keys():
                    if other != name and MCPTool.server_namespace(other) == namespace:
                        raise McpManagementError(
                            "MCP 工具命名空间已被占用，请检查服务器名称。"
                        )
            return doc

        if test:
            checked_config()
            with _host_errors("连接测试失败，本次未写入配置"):
                await manager.test_mcp_server_connection(new)

        async with self._write_lock:
            checked_config()
            previous = view.get(name)
            stop = asyncio.Event()
            stage = "断开旧服务"
            try:
                if previous is not None and (test or not active):
                    await manager.disable_mcp_server(name, timeout=10)
                    if name in view:
                        raise McpManagementError("断开旧服务失败，宿主仍有运行实例。")
                if active and name not in view:
                    if previous is not None:
                        checked_config()
                    stage = "启用服务"
                    await _start(manager, name, new, stop)
                doc = checked_config(committing=True)
                stage = "保存配置"
                _commit(manager, doc, name, old, new)
            except (Exception, asyncio.CancelledError) as exc:
                if isinstance(exc, McpManagementError):
                    reason = str(exc)
                elif isinstance(exc, asyncio.CancelledError):
                    reason = f"{stage}已取消。"
                else:
                    result = "超时" if isinstance(exc, TimeoutError) else "失败"
                    reason = f"{stage}{result}（{type(exc).__name__}）。"
                saving = stage == "保存配置"
                if not saving:
                    reason += "本次未写入配置。"
                outcome = await _restore_runtime(
                    manager, name, previous, stop, old, new, saving
                )
                logger.error("MCP %s（%s）：%s", stage, type(exc).__name__, outcome)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise McpManagementError(reason + outcome) from exc

        return f"已{verb} MCP 服务器: {name}"
