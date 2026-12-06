"""MCP server management FunctionTool classes for LLM tool-calling."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.provider.func_tool_manager import FunctionToolManager

from ..services.mcp_management import (
    McpAction,
    McpManagement,
    McpManagementError,
    current_server,
    get_query_manager,
    list_server_summaries,
    server_details,
    valid_mcp_name,
)
from .utils import MAX_DIFF_TARGET_LEN, admin_permission_error

_REFRESH_HINT = (
    "提示: 本次会话工具集为快照，变更需下一次请求生效；请发送一条新消息刷新。"
)


def _validate_mcp_name(name: str) -> str | None:
    """Return an error JSON string if MCP server name is invalid, else None."""
    if not valid_mcp_name(name):
        return _err("MCP 名称必须是非空的可显示文本。")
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


def _get_tool_mgr(
    context: ContextWrapper[AstrAgentContext],
) -> FunctionToolManager:
    return context.context.context.get_llm_tool_manager()


@dataclass
class _McpWriteTool(FunctionTool):
    management: McpManagement = field(default_factory=McpManagement, repr=False)

    async def _change(
        self,
        context: ContextWrapper[AstrAgentContext],
        action: McpAction,
        name: str,
        config: dict | None = None,
        *,
        expected: dict | None = None,
        match_info: dict | None = None,
    ) -> ToolExecResult:
        try:
            message = await self.management.change(
                _get_tool_mgr(context), action, name, config, expected=expected
            )
        except McpManagementError as exc:
            return _err(str(exc))
        return _ok(data=match_info, message=f"{message}。{_REFRESH_HINT}")


# ---------------------------------------------------------------------------
# ListMcpServersTool
# ---------------------------------------------------------------------------


@dataclass
class ListMcpServersTool(FunctionTool):
    """List all configured MCP servers."""

    name: str = "list_mcp_servers"
    description: str = (
        "列出 MCP 服务器的配置开关、运行状态、传输方式、服务器工具原名及宿主注册的模型工具名。"
        "无需管理员权限；当前人格能否调用这些工具取决于本次请求的工具集。"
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
            manager = get_query_manager(context.context.context)
            servers = list_server_summaries(manager)
        except McpManagementError as exc:
            return _err(str(exc))
        return _ok(data={"servers": servers})


# ---------------------------------------------------------------------------
# GetMcpServerConfigTool
# ---------------------------------------------------------------------------


@dataclass
class GetMcpServerConfigTool(FunctionTool):
    """Get detailed config of a specified MCP server."""

    name: str = "get_mcp_server_config"
    description: str = (
        "管理员可查看 MCP 服务器状态、脱敏配置和已注册工具的原名与模型工具名。"
        "当前人格能否调用这些工具，以本次请求的工具集为准。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "MCP 服务器名称",
                }
            },
            "required": ["server_name"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if err := _validate_mcp_name(server_name):
            return err
        try:
            manager = get_query_manager(context.context.context)
            details = server_details(manager, server_name)
        except McpManagementError as exc:
            return _err(str(exc))
        return _ok(data=details)


# ---------------------------------------------------------------------------
# EnableMcpServerTool
# ---------------------------------------------------------------------------


@dataclass
class EnableMcpServerTool(_McpWriteTool):
    """Enable a specified MCP server."""

    name: str = "enable_mcp_server"
    description: str = (
        "启用指定的 MCP 服务器。需要管理员权限。启用后将连接该 MCP 服务器并加载其工具。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "要启用的 MCP 服务器名称",
                }
            },
            "required": ["server_name"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        return await self._change(context, "enable", server_name)


# ---------------------------------------------------------------------------
# DisableMcpServerTool
# ---------------------------------------------------------------------------


@dataclass
class DisableMcpServerTool(_McpWriteTool):
    """Disable a specified MCP server."""

    name: str = "disable_mcp_server"
    description: str = (
        "禁用指定的 MCP 服务器。需要管理员权限。禁用后将断开连接并卸载其工具。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "要禁用的 MCP 服务器名称",
                }
            },
            "required": ["server_name"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        return await self._change(context, "disable", server_name)


# ---------------------------------------------------------------------------
# AddMcpServerTool
# ---------------------------------------------------------------------------


@dataclass
class AddMcpServerTool(_McpWriteTool):
    """Add a new MCP server configuration."""

    name: str = "add_mcp_server"
    description: str = (
        "添加新的 MCP 服务器配置。需要管理员权限。"
        "支持三种传输方式: stdio（本地进程）、sse（Server-Sent Events）、streamable_http（HTTP 流式）。"
        "添加前会先测试连接，失败则不保存。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "MCP 服务器名称",
                },
                "config": {
                    "type": "object",
                    "description": (
                        "本地 stdio 使用 command 和可选的 args。HTTP 服务使用 url；"
                        "可用 transport 或 type 指定传输方式，省略时由宿主选择。"
                        "可选 env（环境变量）和 headers（请求头）。"
                    ),
                },
            },
            "required": ["server_name", "config"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        config: dict | None = None,
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        return await self._change(context, "add", server_name, config)


# ---------------------------------------------------------------------------
# UpdateMcpServerTool
# ---------------------------------------------------------------------------

_MCP_FULL_REPLACE_DESC = (
    "更新已存在的 MCP 服务器配置（全量替换模式）。需要管理员权限。"
    "先测试连接，按新配置启停服务，成功后保存。"
)
_MCP_FULL_REPLACE_PARAMS: dict = {
    "type": "object",
    "properties": {
        "server_name": {
            "type": "string",
            "description": "要更新的 MCP 服务器名称",
        },
        "config": {
            "type": "object",
            "description": "新的 MCP 服务器配置",
        },
    },
    "required": ["server_name", "config"],
}

_MCP_DIFF_DESC = (
    "更新已存在的 MCP 服务器配置（Diff 模式）。需要管理员权限。"
    "请提供要替换的原始配置文本片段和替换后的文本。"
    "系统会在当前 JSON 配置中查找原始文本并验证匹配度，匹配成功后执行替换。"
    "替换后会自动测试新配置连接。"
    f"注意: target_content 最大长度为 {MAX_DIFF_TARGET_LEN} 字符。"
    "如果需要修改的内容较多，请分多次调用，每次只替换一个片段。"
)
_MCP_DIFF_PARAMS: dict = {
    "type": "object",
    "properties": {
        "server_name": {
            "type": "string",
            "description": "要更新的 MCP 服务器名称",
        },
        "target_content": {
            "type": "string",
            "description": "要替换的原始配置文本片段（需与当前 JSON 配置中的内容匹配）",
        },
        "replacement_content": {
            "type": "string",
            "description": "替换后的新文本",
        },
    },
    "required": ["server_name", "target_content", "replacement_content"],
}


@dataclass
class UpdateMcpServerTool(_McpWriteTool):
    """Update an existing MCP server configuration."""

    name: str = "update_mcp_server"
    description: str = _MCP_FULL_REPLACE_DESC
    parameters: dict = field(default_factory=lambda: _MCP_FULL_REPLACE_PARAMS.copy())

    # Diff mode settings (injected at init time from plugin config)
    diff_mode: bool = False
    diff_match_threshold: int = 100

    def __post_init__(self) -> None:
        if self.diff_mode:
            self.description = _MCP_DIFF_DESC
            self.parameters = _MCP_DIFF_PARAMS.copy()

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        config: dict | None = None,
        target_content: str = "",
        replacement_content: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if err := _validate_mcp_name(server_name):
            return err

        if not self.diff_mode:
            return await self._change(context, "update", server_name, config)

        try:
            old = current_server(_get_tool_mgr(context), server_name)
        except McpManagementError as exc:
            return _err(str(exc))
        config, match_info = self._resolve_diff(
            old, target_content, replacement_content
        )
        if isinstance(config, str):
            return _err(config)
        return await self._change(
            context, "update", server_name, config, expected=old, match_info=match_info
        )

    def _resolve_diff(
        self,
        old_config: dict,
        target_content: str,
        replacement_content: str,
    ) -> tuple[dict | str, dict | None]:
        """Replace one matching fragment and validate the resulting config object."""
        import difflib

        if not isinstance(target_content, str) or not isinstance(
            replacement_content, str
        ):
            return "差异替换的两个片段都必须是文本。", None
        if not target_content:
            return "target_content 不能为空。", None

        # Input length limit to prevent performance issues
        if len(target_content) > MAX_DIFF_TARGET_LEN:
            return f"target_content 超出长度限制 ({MAX_DIFF_TARGET_LEN} 字符)。", None

        # Serialize old config to formatted JSON for diff
        config_text = json.dumps(old_config, ensure_ascii=False, indent=2)
        threshold = self.diff_match_threshold / 100.0

        def parsed(text: str, match_ratio: int) -> tuple[dict | str, dict | None]:
            try:
                result = json.loads(text)
            except (ValueError, RecursionError):
                return "替换后 JSON 格式无效。", None
            if not isinstance(result, dict) or not result:
                return "替换后的配置必须是非空 JSON 对象。", None
            return result, {"match_ratio": match_ratio}

        # Try exact match first (fast path)
        if target_content in config_text:
            new_text = config_text.replace(target_content, replacement_content, 1)
            return parsed(new_text, 100)

        # Fuzzy match using SequenceMatcher
        best_ratio = 0.0
        best_start = 0
        best_end = 0
        target_len = len(target_content)

        sm = difflib.SequenceMatcher(None, config_text, target_content, autojunk=False)
        blocks = sm.get_matching_blocks()

        for block in blocks:
            if block.size == 0:
                continue
            anchor_start = block.a
            for offset in range(
                -target_len, target_len // 2 + 1, max(1, target_len // 20)
            ):
                start = max(0, anchor_start + offset)
                end = min(len(config_text), start + target_len)
                if end - start < target_len // 2:
                    continue
                candidate = config_text[start:end]
                ratio = difflib.SequenceMatcher(
                    None, candidate, target_content, autojunk=False
                ).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_start = start
                    best_end = end

        match_pct = int(best_ratio * 100)

        if best_ratio < threshold:
            return (
                f"匹配失败: 最佳匹配度 {match_pct}%，"
                f"要求 {self.diff_match_threshold}%。"
                f"请检查 target_content 是否与当前配置内容一致。"
            ), None

        # Apply replacement and parse
        new_text = (
            config_text[:best_start] + replacement_content + config_text[best_end:]
        )
        return parsed(new_text, match_pct)


# ---------------------------------------------------------------------------
# RemoveMcpServerTool
# ---------------------------------------------------------------------------


@dataclass
class RemoveMcpServerTool(_McpWriteTool):
    """Remove an MCP server configuration."""

    name: str = "remove_mcp_server"
    description: str = (
        "移除 MCP 服务器配置。需要管理员权限。将删除配置并断开连接。此操作不可逆。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "要移除的 MCP 服务器名称",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "确认删除，必须为 true 才会执行",
                },
            },
            "required": ["server_name", "confirm"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        server_name: str = "",
        confirm: bool = False,
        **kwargs: Any,
    ) -> ToolExecResult:
        if err := admin_permission_error(context):
            return _err(err)
        if not confirm:
            return _err("请将 confirm 参数设为 true 以确认删除操作。")
        return await self._change(context, "remove", server_name)
