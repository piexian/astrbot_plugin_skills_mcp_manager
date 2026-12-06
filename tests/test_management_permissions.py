"""Offline integration tests for management permissions and reply routing."""

import asyncio
import importlib
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from .mcp_fixture import STDIO_CONFIG, STDIO_ENV
from .support import PACKAGE


def chat_event(text="", *, sender="alice", room="group-a", role="admin"):
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import (
        AstrBotMessage,
        AstrMessageEvent,
        MessageMember,
        MessageType,
        PlatformMetadata,
    )

    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.sender = MessageMember(sender)
    message.message = [Plain(text)]
    event = AstrMessageEvent(text, message, PlatformMetadata("test", "", "test"), room)
    event.role = role
    event.send = AsyncMock()
    return event


def sent_text(event):
    return event.send.await_args.args[0].get_plain_text()


@unittest.skipUnless(
    os.environ.get("SKILL_SCAN_ASTRBOT_TESTS") == "1",
    "requires opt-in AstrBot environment",
)
class ManagementPermissionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        sdk_root = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"ASTRBOT_ROOT": sdk_root}))
        cls.main = importlib.import_module(f"{PACKAGE}.main")
        cls.sessions = importlib.import_module("astrbot.core.utils.session_waiter")

    def setUp(self):
        from astrbot.core.pipeline.process_stage.stage import ProcessStage
        from astrbot.core.provider.func_tool_manager import FunctionToolManager

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {"ASTRBOT_ROOT": str(self.root), **STDIO_ENV}
        self.enterContext(patch.dict(os.environ, env))
        (self.root / "data" / "temp").mkdir(parents=True)

        self.stage = ProcessStage()
        self.stage.ctx = SimpleNamespace(
            astrbot_config={"provider_settings": {"enable": False}}
        )
        self.mcp = FunctionToolManager()
        self.initial = {
            "mcpServers": {
                "catalog": {
                    "command": "local-catalog",
                    "args": ["--format", "compact"],
                    "active": False,
                },
                "manual": {"url": "http://127.0.0.1:8000/manual", "active": False},
            }
        }
        self.assertEqual(Path(self.mcp.mcp_config_path).parent, self.root / "data")
        self.assertTrue(self.mcp.save_mcp_config(self.initial))
        self.mcp.save_mcp_config = Mock(wraps=self.mcp.save_mcp_config)
        self.addAsyncCleanup(self.mcp.disable_mcp_server)
        self.mcp.test_mcp_server_connection = AsyncMock(
            wraps=self.mcp.test_mcp_server_connection
        )
        self.mcp.enable_mcp_server = AsyncMock(wraps=self.mcp.enable_mcp_server)
        self.mcp.disable_mcp_server = AsyncMock(wraps=self.mcp.disable_mcp_server)
        self.context = SimpleNamespace(
            add_llm_tools=Mock(),
            get_llm_tool_manager=lambda: self.mcp,
            get_config=lambda umo: {},
        )
        self.plugin = self.main.Main(self.context, {})
        self.tools = {t.name: t for t in self.context.add_llm_tools.call_args.args}

    def tool_context(self, event, permissions=None):
        from astrbot.api.agents import ContextWrapper

        return ContextWrapper(
            context=SimpleNamespace(
                context=self.context, event=event, permissions=permissions
            )
        )

    def archive(self):
        path = self.root / "guide.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("guide/SKILL.md", "# Guide\nLocal documentation.\n")
        return path

    async def dispatch(self, event):
        async for _ in self.stage.process(event):
            pass

    @asynccontextmanager
    async def waiting(
        self, command, origin, *args, prompt_receipt=None, prompt_contains=""
    ):
        key = self.main._ManagementSessionFilter(origin).session_id
        prompted = asyncio.Event()

        async def record_prompt(message):
            if not prompted.is_set() and prompt_contains in message.get_plain_text():
                prompted.set()
                if prompt_receipt is not None:
                    await prompt_receipt

        origin.send.side_effect = record_prompt
        task = asyncio.create_task(command(origin, *args))
        try:
            await asyncio.wait_for(prompted.wait(), 2)
            if task.done():
                await task
            waiter = self.sessions.USER_SESSIONS[key]
            self.assertIsInstance(waiter, self.sessions.SessionWaiter)
            self.assertIn(waiter.session_filter, self.sessions.FILTERS)
            yield task, waiter
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self.assertNotIn(key, self.sessions.USER_SESSIONS)
        self.assertNotIn(waiter.session_filter, self.sessions.FILTERS)
        self.assertNotIn(key, self.plugin._active_management_sessions)

    def assert_no_mcp_changes(self):
        self.mcp.test_mcp_server_connection.assert_not_awaited()
        self.mcp.disable_mcp_server.assert_not_awaited()
        self.mcp.enable_mcp_server.assert_not_awaited()
        self.mcp.save_mcp_config.assert_not_called()
        self.assertEqual(self.mcp.load_mcp_config(), self.initial)

    async def test_snapshot_controls_both_tool_families_but_not_public_lists(self):
        from astrbot.api.agents import AgentPermissions

        guide = self.root / "data" / "skills" / "permission-guide" / "SKILL.md"
        guide.parent.mkdir(parents=True)
        guide.write_text("# Guide\n", encoding="utf-8")
        event = chat_event(role="member")
        member = self.tool_context(event, AgentPermissions.from_event(event))
        event.role = "admin"
        delete = self.tools["delete_skill"]
        get_config = self.tools["get_mcp_server_config"]
        self.assertEqual(len(self.tools), 13)
        for tool, args in (
            (delete, {"skill_name": guide.parent.name, "confirm": True}),
            (get_config, {"server_name": "catalog"}),
        ):
            with self.subTest(tool=tool.name):
                result = json.loads(await tool.call(member, **args))
                self.assertEqual(
                    result, {"ok": False, "error": "本次调用无管理员权限。"}
                )
        self.assertTrue(guide.is_file())

        admin = self.tool_context(event, AgentPermissions.from_event(event))
        event.role = "member"
        for name, group, expected in (
            ("list_skills", "global_skills", guide.parent.name),
            ("list_mcp_servers", "servers", "catalog"),
        ):
            result = json.loads(await self.tools[name].call(member))
            self.assertTrue(result["ok"])
            self.assertIn(expected, [item["name"] for item in result["data"][group]])

        config = json.loads(await get_config.call(admin, server_name="catalog"))
        self.assertEqual(
            config["data"]["config"],
            {**self.initial["mcpServers"]["catalog"], "args": "***"},
        )
        result = json.loads(
            await delete.call(admin, skill_name=guide.parent.name, confirm=True)
        )
        self.assertTrue(result["ok"])
        self.assertFalse(guide.exists())

    async def test_zip_tools_preserve_scan_contract_for_restricted_event(self):
        event = chat_event()
        event.set_extra("_api_key_allow_admin_role", False)
        context = self.tool_context(event)
        path = str(self.archive())
        for name, args in (
            ("install_skill", {"zip_path": path}),
            (
                "update_skill_from_zip",
                {"skill_name": "guide", "zip_path": path, "confirm": True},
            ),
        ):
            with self.subTest(tool=name):
                result = json.loads(await self.tools[name].call(context, **args))
                self.assertFalse(result["ok"])
                self.assertIn("本次调用", result["error"])
                self.assertEqual(result["operation_status"], "not_performed")
                self.assertEqual(result["scan"]["status"], "incomplete")
                self.assertEqual(
                    result["scan"]["limitations"][0]["code"], "permission_denied"
                )
        self.assertFalse((self.root / "data" / "skills" / "guide").exists())

    async def test_anonymous_sender_cannot_start_a_management_session(self):
        await self.assert_start_rejected("无法识别发起人", sender="")

    async def test_api_restricted_admin_cannot_start_a_management_session(self):
        await self.assert_start_rejected("无管理员权限", allow_admin=False)

    async def assert_start_rejected(self, error, *, sender="alice", allow_admin=True):
        sessions = self.sessions.USER_SESSIONS.copy()
        filters = self.sessions.FILTERS.copy()
        with patch.object(
            self.mcp, "load_mcp_config", wraps=self.mcp.load_mcp_config
        ) as load:
            for command, args in (
                (self.plugin.skill_install, ()),
                (self.plugin.skill_update, ("guide",)),
                (self.plugin.mcp_add, ("new",)),
                (self.plugin.mcp_update, ("catalog",)),
            ):
                with self.subTest(command=command.__name__):
                    origin = chat_event(sender=sender, role="admin")
                    origin.set_extra("_api_key_allow_admin_role", allow_admin)
                    await asyncio.wait_for(command(origin, *args), 2)
                    origin.send.assert_awaited_once()
                    self.assertIn(error, sent_text(origin))
                    self.assertTrue(origin.is_stopped())
                    self.assertEqual(self.sessions.USER_SESSIONS, sessions)
                    self.assertEqual(self.sessions.FILTERS, filters)
                    self.assertFalse(self.plugin._active_management_sessions)
            load.assert_not_called()
        self.assert_no_mcp_changes()

    async def test_update_prompt_omits_values_and_config_query_redacts_them(self):
        update = self.plugin.mcp_update
        for name, value in (
            ("catalog", "--format"),
            ("manual", "http://127.0.0.1:8000/manual"),
        ):
            with self.subTest(name=name):
                origin = chat_event()
                async with self.waiting(update, origin, name) as (task, _):
                    prompt = sent_text(origin)
                    self.assertIn(name, prompt)
                    self.assertIn("JSON", prompt)
                    self.assertIn("取消", prompt)
                    self.assertNotIn(value, prompt)
                    await self.dispatch(chat_event("取消"))
                    await asyncio.wait_for(task, 2)
                query = chat_event()
                await self.plugin.mcp_config(query, name)
                details = query.get_result().get_plain_text()
                self.assertIn("***", details)
                self.assertNotIn(value, details)
        self.assert_no_mcp_changes()

    async def test_four_mcp_queries_expose_only_their_display_fields(self):
        url = (
            "https://fixture-private-user:fixture-private-pass@fixture-private.invalid/"
            "fixture-private-path?key=fixture-private-query#fixture-private-fragment"
        )
        auto = {
            "url": url,
            "command": "local-launcher",
            "args": ["--value", "fixture-private-arg"],
            "env": {"COLOR": "fixture-private-env"},
            "headers": {"X-Route": "fixture-private-header"},
            "metadata": [[{"api-key": "fixture-private-key", "note": "See " + url}]],
        }
        doc = {
            "mcpServers": {
                "auto": auto,
                "typed": {"url": url, "type": "streamable_http"},
                "both": {"url": url, "transport": "sse", "type": "streamable_http"},
                "stdio": {"command": "local-launcher", "type": "sse", "active": False},
                "wrapped": {"mcpServers": {"remote": {"url": url, "type": "sse"}}},
            }
        }
        self.assertTrue(self.mcp.save_mcp_config(doc))
        path = Path(self.mcp.mcp_config_path)
        before = path.read_bytes()

        public = chat_event(role="member")
        listed = await self.tools["list_mcp_servers"].call(self.tool_context(public))
        await self.plugin.mcp_ls(public)
        ls = public.get_result().get_plain_text()
        rows = json.loads(listed)["data"]["servers"]
        self.assertEqual(
            {row["name"]: row["transport"] for row in rows},
            {
                "auto": "auto",
                "typed": "streamable_http",
                "both": "sse",
                "stdio": "stdio",
                "wrapped": "sse",
            },
        )
        for row in rows:
            self.assertNotIn("config", row)
            self.assertEqual(row["tools"], [])
            self.assertEqual(row["model_tools"], [])
            enabled = row["name"] != "stdio"
            self.assertIs(row["active"], enabled)
            self.assertEqual(row["status"], "enabled" if enabled else "disabled")
        self.assertIn("auto: 配置已启用，未运行", ls)
        self.assertNotIn("local-launcher", listed + ls)

        admin = chat_event()
        details = await self.tools["get_mcp_server_config"].call(
            self.tool_context(admin), server_name="auto"
        )
        await self.plugin.mcp_config(admin, "auto")
        text = admin.get_result().get_plain_text()
        self.assertNotIn("fixture-private", listed + ls + details + text)
        masked = json.loads(details)["data"]["config"]
        for field in ("url", "args", "env", "headers"):
            self.assertEqual(masked[field], "***")
        self.assertEqual(masked["metadata"], [[{"api-key": "***", "note": "***"}]])
        self.assertEqual(masked["command"], "local-launcher")
        displayed = text.split("```json\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(json.loads(displayed), masked)
        self.assertEqual(path.read_bytes(), before)
        self.mcp.test_mcp_server_connection.assert_not_awaited()

    async def test_registered_mcp_tool_names_come_from_the_running_host(self):
        from astrbot.core import resource_settings
        from astrbot.core.agent.mcp_client import MCPTool
        from astrbot.core.db.sqlite import SQLiteDatabase
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star_handler import star_handlers_registry
        from astrbot.core.utils.shared_preferences import SharedPreferences

        db = SQLiteDatabase(str(self.root / "mcp-settings.db"))
        self.addAsyncCleanup(db.engine.dispose)
        await db.initialize()
        prefs = SharedPreferences(db)
        self.addAsyncCleanup(prefs.close)
        self.enterContext(patch.object(resource_settings, "sp", prefs))
        name = "目录 服务"
        config = {
            **STDIO_CONFIG,
            "args": [*STDIO_CONFIG["args"], "--catalog"],
            "active": False,
        }
        doc = self.mcp.load_mcp_config()
        doc["mcpServers"][name] = config
        self.assertTrue(self.mcp.save_mcp_config(doc))
        await self.mcp.enable_mcp_server(name, config, timeout=30)
        (tool,) = [
            tool
            for tool in self.mcp.func_list
            if isinstance(tool, MCPTool) and tool.mcp_server_name == name
        ]
        raw = tool.mcp_tool.name
        self.assertEqual(raw, "catalog.read")
        self.assertNotIn(raw, tool.name)
        self.assertTrue(await self.mcp.deactivate_llm_tool_async(tool.name))
        self.assertFalse(tool.active)

        admin = chat_event(f"mcp config {name}")
        lookup = self.tools["get_mcp_server_config"].call
        context = self.tool_context(admin)
        public = chat_event(role="member")
        listed = await self.tools["list_mcp_servers"].call(self.tool_context(public))
        rows = {row["name"]: row for row in json.loads(listed)["data"]["servers"]}
        self.assertEqual(rows["manual"]["model_tools"], [])
        self.assertEqual(
            rows[name]["model_tools"], [{"raw_name": raw, "model_name": tool.name}]
        )
        self.assertEqual(rows[name]["tools"], [raw])
        self.assertFalse(rows[name]["active"])
        self.assertEqual(rows[name]["status"], "running")
        details = json.loads(await lookup(context, server_name=name))["data"]
        self.assertEqual(details.pop("config"), {**config, "args": "***"})
        self.assertEqual(details, rows[name])
        await self.plugin.mcp_ls(public)
        ls = public.get_result().get_plain_text()
        self.assertIn(f"{name}: 配置已禁用，运行中", ls)

        handlers = star_handlers_registry.get_handlers_by_module_name(
            self.main.__name__
        )
        command = next(h for h in handlers if h.handler_name == "mcp_config")
        parser = next(f for f in command.event_filters if isinstance(f, CommandFilter))
        admin.is_at_or_wake_command = True
        self.assertTrue(parser.filter(admin, {}))
        await self.plugin.mcp_config(admin, **admin.get_extra("parsed_params"))
        text = admin.get_result().get_plain_text()
        self.assertIn(f"{raw} → {tool.name}", text)
        self.assertIn("本次请求", text)
        self.assertNotIn("--catalog", text)

        await self.mcp.disable_mcp_server(name)
        stopped = json.loads(await lookup(context, server_name=name))["data"]
        self.assertEqual(stopped["status"], "disabled")
        self.assertEqual(stopped["tools"], [])
        self.assertEqual(stopped["model_tools"], [])

    async def test_mcp_query_failures_do_not_return_host_exception_text(self):
        with patch.object(
            self.context, "get_llm_tool_manager", side_effect=OSError("fixture-private")
        ):
            for command, args in (
                (self.plugin.mcp_ls, ()),
                (self.plugin.mcp_config, ("catalog",)),
            ):
                event = chat_event()
                await command(event, *args)
                text = event.get_result().get_plain_text()
                self.assertIn("[失败]", text)
                self.assertNotIn("fixture-private", text)
            for tool, args in (
                ("list_mcp_servers", {}),
                ("get_mcp_server_config", {"server_name": "catalog"}),
            ):
                context = self.tool_context(chat_event())
                result = json.loads(await self.tools[tool].call(context, **args))
                self.assertFalse(result["ok"])
                self.assertNotIn("fixture-private", result["error"])

    async def test_mcp_commands_ignore_other_chats_and_users_and_recheck_reply(self):
        for command, name in (
            (self.plugin.mcp_add, "new"),
            (self.plugin.mcp_update, "catalog"),
        ):
            with self.subTest(command=command.__name__):
                origin = chat_event()
                async with self.waiting(command, origin, name) as (task, waiter):
                    self.assertIn("JSON", sent_text(origin))
                    controller = waiter.session_controller
                    timer = controller.current_event
                    for other in (
                        chat_event(json.dumps(STDIO_CONFIG), sender="bob"),
                        chat_event("取消", room="group-b"),
                        chat_event("取消", sender=""),
                    ):
                        await self.dispatch(other)
                        self.assertFalse(other.is_stopped())
                        other.send.assert_not_awaited()
                        self.assertIs(controller.current_event, timer)
                        self.assertFalse(controller.future.done())
                    reply = chat_event(json.dumps(STDIO_CONFIG))
                    reply.set_extra("_api_key_allow_admin_role", False)
                    await self.dispatch(reply)
                    await asyncio.wait_for(task, 2)
                    self.assertIn("无管理员权限", sent_text(reply))
                self.assert_no_mcp_changes()

    async def test_fast_replies_are_saved_and_reported_to_the_original_command(self):
        for command, name, active in (
            (self.plugin.mcp_add, "new", True),
            (self.plugin.mcp_update, "catalog", False),
        ):
            with self.subTest(command=command.__name__):
                origin = chat_event()
                receipt = asyncio.get_running_loop().create_future()
                pending = self.waiting(command, origin, name, prompt_receipt=receipt)
                async with pending as (task, waiter):
                    timer = waiter.session_controller.current_event
                    invalid = chat_event("还在整理配置")
                    await self.dispatch(invalid)
                    self.assertIn("重新发送", sent_text(invalid))
                    self.assertIsNot(waiter.session_controller.current_event, timer)
                    reply = chat_event(json.dumps(STDIO_CONFIG))
                    await self.dispatch(reply)
                    self.assertTrue(reply.is_stopped())
                    self.assertTrue(waiter.session_controller.future.done())
                    self.assertFalse(receipt.done())
                    receipt.set_result(None)
                    await asyncio.wait_for(task, 60)
                    reply.send.assert_not_awaited()
                    progress = origin.send.await_args_list[-2].args[0].get_plain_text()
                    self.assertIn("正在测试", progress)
                    self.assertIn("[成功]", sent_text(origin))
                saved = self.mcp.load_mcp_config()["mcpServers"][name]
                self.assertEqual(saved, STDIO_CONFIG | {"active": active})
        self.assertEqual(self.mcp.test_mcp_server_connection.await_count, 2)

    async def test_waiting_update_preserves_other_admin_changes(self):
        for removed in ("manual", "catalog"):
            with self.subTest(removed=removed):
                self.assertTrue(self.mcp.save_mcp_config(self.initial))
                origin = chat_event()
                pending = self.waiting(self.plugin.mcp_update, origin, "catalog")
                async with pending as (task, _):
                    bob = self.tool_context(chat_event(sender="bob"))
                    result = await self.tools["remove_mcp_server"].call(
                        bob, server_name=removed, confirm=True
                    )
                    self.assertTrue(json.loads(result)["ok"])
                    self.mcp.test_mcp_server_connection.reset_mock()
                    reply = chat_event(json.dumps(STDIO_CONFIG))
                    await self.dispatch(reply)
                    await asyncio.wait_for(task, 60)
                reply.send.assert_not_awaited()
                servers = self.mcp.load_mcp_config()["mcpServers"]
                self.assertNotIn(removed, servers)
                if removed == "catalog":
                    self.assertIn("重新提交", sent_text(origin))
                    self.mcp.test_mcp_server_connection.assert_not_awaited()
                else:
                    self.assertIn("[成功]", sent_text(origin))
                    self.assertEqual(
                        servers["catalog"], {**STDIO_CONFIG, "active": False}
                    )

    async def test_diff_rejects_non_object_without_echoing_its_value(self):
        tool = self.main.UpdateMcpServerTool(diff_mode=True)
        old = self.initial["mcpServers"]["catalog"]
        for replacement in ('"fixture-private-value"', "[]", "null", "{}"):
            with self.subTest(replacement=replacement):
                result = json.loads(
                    await tool.call(
                        self.tool_context(chat_event()),
                        server_name="catalog",
                        target_content=json.dumps(old, ensure_ascii=False, indent=2),
                        replacement_content=replacement,
                    )
                )
                self.assertFalse(result["ok"])
                self.assertNotIn("fixture-private-value", result["error"])
        self.assert_no_mcp_changes()

    async def test_diff_does_not_overwrite_a_change_during_the_probe(self):
        probe = self.mcp.test_mcp_server_connection
        newer = {**STDIO_CONFIG, "active": False, "args": ["newer.py"]}

        async def probe_then_edit(config):
            tools = await probe(config)
            doc = self.mcp.load_mcp_config()
            doc["mcpServers"]["catalog"] = newer
            self.assertTrue(self.mcp.save_mcp_config(doc))
            return tools

        tool = self.main.UpdateMcpServerTool(
            management=self.plugin.mcp_management, diff_mode=True
        )
        old = self.initial["mcpServers"]["catalog"]
        with patch.object(self.mcp, "test_mcp_server_connection", probe_then_edit):
            result = json.loads(
                await tool.call(
                    self.tool_context(chat_event()),
                    server_name="catalog",
                    target_content=json.dumps(old, indent=2),
                    replacement_content=json.dumps(STDIO_CONFIG),
                )
            )
        self.assertFalse(result["ok"])
        self.assertIn("重新提交", result["error"])
        self.mcp.enable_mcp_server.assert_not_awaited()
        self.assertEqual(self.mcp.load_mcp_config()["mcpServers"]["catalog"], newer)

    async def test_connection_failure_is_reported_to_the_original_command(self):
        origin = chat_event()
        reply = chat_event(json.dumps(STDIO_CONFIG))
        self.mcp.test_mcp_server_connection.side_effect = OSError("local test failed")
        async with self.waiting(self.plugin.mcp_update, origin, "catalog") as (task, _):
            with self.assertLogs("astrbot", level="ERROR"):
                await self.dispatch(reply)
                await asyncio.wait_for(task, 2)
        self.assertIn("连接测试失败", sent_text(origin))
        reply.send.assert_not_awaited()
        self.mcp.save_mcp_config.assert_not_called()

    async def test_prompt_failure_or_cancellation_releases_the_waiter(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                origin = chat_event()
                receipt = asyncio.get_running_loop().create_future()
                pending = self.waiting(
                    self.plugin.mcp_add, origin, "new", prompt_receipt=receipt
                )
                async with pending as (task, _):
                    if cancel:
                        receipt.cancel()
                        error = asyncio.CancelledError
                    else:
                        receipt.set_exception(OSError("prompt delivery failed"))
                        error = OSError
                    with self.assertRaises(error):
                        await asyncio.wait_for(task, 2)
                origin.send.assert_awaited_once()
        self.assert_no_mcp_changes()

    async def test_prompt_timeout_does_not_apply_an_early_reply(self):
        origin = chat_event()
        receipt = asyncio.get_running_loop().create_future()
        pending = self.waiting(
            self.plugin.mcp_add, origin, "new", prompt_receipt=receipt
        )
        with patch.object(self.main, "_MCP_CONFIG_TIMEOUT", 0.25):
            async with pending as (task, _):
                reply = chat_event(json.dumps(STDIO_CONFIG))
                await self.dispatch(reply)
                self.assertTrue(reply.is_stopped())
                async with asyncio.timeout(2):
                    with self.assertRaises(TimeoutError):
                        await task
        self.assertTrue(receipt.cancelled())
        origin.send.assert_awaited_once()
        self.assert_no_mcp_changes()

    async def test_shared_guard_and_independent_cancellation(self):
        origin = chat_event()
        update = self.plugin.mcp_update
        async with self.waiting(self.plugin.mcp_add, origin, "new") as (task, waiter):
            for command, args in (
                (self.plugin.skill_install, ()),
                (update, ("catalog",)),
            ):
                duplicate = chat_event()
                await asyncio.wait_for(command(duplicate, *args), 2)
                self.assertIn("已有管理任务", sent_text(duplicate))
                self.assertIs(self.sessions.USER_SESSIONS[waiter.session_id], waiter)
            for identity in ({"sender": "bob"}, {"room": "group-b"}):
                other = chat_event(**identity)
                async with self.waiting(update, other, "catalog") as (other_task, _):
                    await self.dispatch(chat_event("取消", **identity))
                    await asyncio.wait_for(other_task, 2)
                self.assertFalse(waiter.session_controller.future.done())
            cancel = chat_event("cancel")
            await self.dispatch(cancel)
            self.assertIn("已取消", sent_text(cancel))
            await asyncio.wait_for(task, 2)
        self.assert_no_mcp_changes()

    async def test_timeout_and_reply_delivery_error_release_the_session(self):
        origin = chat_event()
        receipt = asyncio.get_running_loop().create_future()
        pending = self.waiting(
            self.plugin.mcp_add, origin, "new", prompt_receipt=receipt
        )
        async with pending as (task, waiter):
            waiter.session_controller.keep(timeout=0.01, reset_timeout=True)
            await asyncio.wait_for(task, 2)
            self.assertTrue(receipt.cancelled())
            self.assertIn("超时", sent_text(origin))
        async with self.waiting(self.plugin.mcp_add, chat_event(), "new") as (task, _):
            reply = chat_event("取消")
            reply.send.side_effect = OSError("local reply unavailable")
            await self.dispatch(reply)
            with self.assertRaisesRegex(OSError, "local reply unavailable"):
                await asyncio.wait_for(task, 2)
        self.assert_no_mcp_changes()

    async def test_skill_upload_link_and_confirmation_check_event_permissions(self):
        from astrbot.api.message_components import File
        from astrbot.core.astr_agent_runtime.computer import computer_client

        path = self.archive()
        attachment = File(name=path.name, file=str(path))
        self.plugin.scan_delivery.deliver = AsyncMock()
        self.plugin.skill_sources.resolve = AsyncMock()
        sync = self.enterContext(
            patch.object(computer_client, "sync_skills_to_active_sandboxes")
        )
        restricted = chat_event()
        restricted.set_extra("_api_key_allow_admin_role", False)
        for prepare, source in (
            (self.plugin._prepare_skill_upload, attachment),
            (self.plugin._prepare_skill_link, "https://github.com/example/guide"),
        ):
            result, candidate = await prepare(restricted, source)
            self.assertIsNone(candidate)
            self.assertEqual(
                result["scan"]["limitations"][0]["code"], "permission_denied"
            )
        self.assertTrue(path.is_file())
        self.plugin.skill_sources.resolve.assert_not_awaited()

        origin = chat_event()
        upload = chat_event()
        upload.message_obj.message = [attachment]
        confirmation = chat_event("确认")
        confirmation.set_extra("_api_key_allow_admin_role", False)

        async def respond(message):
            text = message.get_plain_text()
            if "请在 120 秒内" in text:
                await self.dispatch(upload)
            elif "待确认内容" in text:
                await self.dispatch(confirmation)

        origin.send.side_effect = respond
        await asyncio.wait_for(self.plugin.skill_install(origin), 3)
        self.assertIn("权限已失效", sent_text(confirmation))
        self.assertIn("取消", sent_text(origin))
        self.assertFalse((self.root / "data" / "skills" / "guide").exists())
        sync.assert_not_awaited()

    async def test_event_cleanup_only_removes_new_native_downloads(self):
        from astrbot.api.message_components import File
        from astrbot.core.message import components
        from astrbot.core.platform.astr_message_event import event_context

        content = self.archive().read_bytes()
        platform_file = self.root / "data" / "temp" / "fileseg_platform.zip"
        platform_file.write_bytes(content)
        url = "https://files.example/guide.zip"
        downloads = []

        async def download(_url, path):
            downloads.append(Path(path))
            Path(path).write_bytes(content)

        class PlatformFile(File):
            async def get_file(self, allow_return_url=False):
                return str(platform_file)

        self.plugin.scan_delivery.deliver = AsyncMock()
        with patch.object(components, "download_file", side_effect=download):
            for attachment in (
                File(name="guide.zip", file=platform_file.as_uri(), url=url),
                PlatformFile(name="guide.zip", url=url),
            ):
                upload = chat_event()
                with event_context(upload):
                    result, _ = await self.plugin._prepare_skill_upload(
                        upload, attachment
                    )
                    self.assertTrue(result["ok"], result)
                self.assertEqual(platform_file.read_bytes(), content)
            self.assertFalse(downloads)

            attachment = File(name="guide.zip", file=url, url=url)
            upload = chat_event()
            with event_context(upload):
                result, candidate = await self.plugin._prepare_skill_upload(
                    upload, attachment
                )
                self.assertTrue(result["ok"], result)
                self.assertEqual(len(downloads), 1)
                self.assertEqual(downloads[0].read_bytes(), content)
            self.assertFalse(downloads[0].exists())
            self.assertEqual(attachment.file_, url)
            self.assertEqual(
                candidate.files["guide/SKILL.md"], b"# Guide\nLocal documentation.\n"
            )
        self.assertEqual(platform_file.read_bytes(), content)

    async def test_skill_prompt_failure_and_cancellation_release_both_waiters(self):
        sources = importlib.import_module(f"{PACKAGE}.services.skill_sources")
        link = "https://github.com/example/guide"
        self.plugin.skill_sources.resolve = AsyncMock(
            return_value=sources.SourceBundle(
                "guide", {"SKILL.md": b"Guide"}, {"url": link}
            )
        )
        self.plugin.scan_delivery.deliver = AsyncMock()
        for source in ("", link):
            for outcome in ("send_error", "send_cancelled", "command_cancelled"):
                with self.subTest(source=source, outcome=outcome):
                    receipt = asyncio.get_running_loop().create_future()
                    async with self.waiting(
                        self.plugin.skill_install,
                        chat_event(),
                        source,
                        prompt_receipt=receipt,
                        prompt_contains="待确认内容" if source else "请在 120 秒内",
                    ) as (task, waiter):
                        if source:
                            reply = chat_event("确认")
                            await self.dispatch(reply)
                            self.assertTrue(waiter.session_controller.future.done())
                            reply.send.assert_not_awaited()
                        if outcome == "send_error":
                            receipt.set_exception(OSError("prompt failed"))
                            error = OSError
                        else:
                            if outcome == "send_cancelled":
                                receipt.cancel()
                            else:
                                task.cancel()
                            error = asyncio.CancelledError
                        with self.assertRaises(error):
                            await asyncio.wait_for(task, 2)
                    self.assertTrue(receipt.done())
                    self.assertFalse((self.root / "data" / "skills" / "guide").exists())

    async def test_cancelled_upload_report_releases_the_command(self):
        from astrbot.api.message_components import File

        self.plugin.scan_delivery.deliver = AsyncMock(
            side_effect=asyncio.CancelledError
        )
        path = self.archive()
        upload = chat_event()
        upload.message_obj.message = [File(name=path.name, file=str(path))]
        async with self.waiting(self.plugin.skill_install, chat_event()) as (task, _):
            with self.assertRaises(asyncio.CancelledError):
                await self.dispatch(upload)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertTrue(path.is_file())
        self.assertFalse((self.root / "data" / "skills" / "guide").exists())

    async def test_confirmation_queued_during_upload_is_not_an_install_request(self):
        from astrbot.api.message_components import File

        reporting = asyncio.Event()
        release = asyncio.Event()
        early = asyncio.Event()
        prompted = asyncio.Event()
        origin = chat_event()
        delayed = chat_event("确认")
        upload = chat_event()
        upload.message_obj.message = [File(name="guide.zip", file=str(self.archive()))]

        async def report(*_):
            reporting.set()
            await release.wait()

        async def early_confirmation():
            early.set()
            await self.dispatch(chat_event("确认"))

        async def record(message):
            if "待确认内容" in message.get_plain_text():
                prompted.set()

        self.plugin.scan_delivery.deliver = report
        async with self.waiting(self.plugin.skill_install, origin) as (task, _):
            origin.send.side_effect = record
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                tasks.create_task(self.dispatch(upload))
                await reporting.wait()
                tasks.create_task(early_confirmation())
                await early.wait()
                release.set()
            await asyncio.wait_for(prompted.wait(), 2)
            await self.dispatch(delayed)
            await self.dispatch(chat_event("取消"))
            await asyncio.wait_for(task, 2)
        self.assertIn("取消", sent_text(origin))
        self.assertFalse((self.root / "data" / "skills" / "guide").exists())

    async def test_webchat_update_receipt_survives_confirmation_request_end(self):
        from astrbot.core.astr_agent_runtime.computer import computer_client
        from astrbot.core.pipeline.scheduler import PipelineScheduler
        from astrbot.core.platform.sources.webchat import webchat_event
        from astrbot.core.platform.sources.webchat.message_parts_helper import (
            parse_webchat_message_parts,
        )
        from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
            WebChatQueueMgr,
        )
        from astrbot.core.utils.metrics import Metric

        attachments = self.root / "data" / "attachments"
        attachments.mkdir()
        path = attachments / "uploaded.md"
        path.write_bytes(b"Updated guide")
        target = self.root / "data" / "skills" / "guide" / "SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"Original guide")
        self.plugin.scan_delivery.deliver = AsyncMock()
        queues = WebChatQueueMgr()
        self.enterContext(patch.object(webchat_event, "webchat_queue_mgr", queues))
        self.enterContext(
            patch.object(webchat_event, "attachments_dir", str(attachments))
        )
        self.enterContext(patch.object(Metric, "upload", new_callable=AsyncMock))
        ctx = Mock()
        config_mgr = ctx.plugin_manager.context.astrbot_config_mgr
        config_mgr._create_message_config.return_value = ({}, frozenset())
        scheduler = PipelineScheduler(ctx)

        async def process(event):
            if event.message_obj.message_id == "command":
                await self.plugin.skill_update(event, "guide")
            else:
                await self.dispatch(event)

        scheduler.stages = [SimpleNamespace(process=process)]
        snapshots = []

        async def sync():
            snapshots.append(target.read_bytes() if target.exists() else None)

        self.enterContext(
            patch.object(
                computer_client, "sync_skills_to_active_sandboxes", side_effect=sync
            )
        )

        def request(request_id, text):
            base = chat_event(text)
            base.message_obj.message_id = request_id
            event = webchat_event.WebChatMessageEvent(
                text, base.message_obj, base.platform_meta, base.session_id
            )
            event.role = "admin"
            return event, queues.get_or_create_back_queue(request_id)

        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                origin, results = request("command", "/skill update guide")
                upload, upload_queue = request("upload", "")
                upload.message_obj.message, _, _ = await parse_webchat_message_parts(
                    [{"type": "file", "path": str(path), "filename": "SKILL.md"}],
                    strict=True,
                )
                async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                    command = tasks.create_task(scheduler.execute(origin))
                    self.assertIn("上传文件", (await results.get())["data"])
                    await scheduler.execute(upload)
                    self.assertEqual((await upload_queue.get())["type"], "end")
                    queues.remove_back_queue("upload")
                    self.assertEqual(path.read_bytes(), b"Updated guide")
                    self.assertIn("待确认内容", (await results.get())["data"])
                    if conflict:
                        target.write_bytes(b"Concurrent edit")
                    reply, reply_queue = request("reply", "确认")
                    await scheduler.execute(reply)
                    self.assertEqual((await reply_queue.get())["type"], "end")
                    queues.remove_back_queue("reply")
                    await command
                    receipt = await results.get()
                    self.assertEqual(receipt["message_id"], "command")
                    expected = "已改变" if conflict else "已安装或更新"
                    self.assertIn(expected, receipt["data"])
                    self.assertEqual((await results.get())["type"], "end")
                queues.remove_back_queue("command")
                self.assertEqual(
                    target.read_bytes(),
                    b"Concurrent edit" if conflict else b"Updated guide",
                )
                self.assertEqual(snapshots, [b"Updated guide"])
        deletion = chat_event()
        await self.plugin.skill_del(deletion, "guide")
        self.assertIn("已删除", deletion.get_result().get_plain_text())
        self.assertEqual(snapshots, [b"Updated guide", None])
