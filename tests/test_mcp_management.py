"""Exercise MCP failures against AstrBot's runtime and an isolated config file."""

import asyncio
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .mcp_fixture import STDIO_CONFIG, STDIO_ENV
from .support import PACKAGE


@unittest.skipUnless(
    os.environ.get("SKILL_SCAN_ASTRBOT_TESTS") == "1",
    "requires opt-in AstrBot environment",
)
class McpManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {"ASTRBOT_ROOT": str(self.root), **STDIO_ENV}
        self.enterContext(patch.dict(os.environ, env))
        from astrbot.core.provider.func_tool_manager import FunctionToolManager

        module = importlib.import_module(f"{PACKAGE}.services.mcp_management")
        self.service = module.McpManagement()
        self.error = module.McpManagementError
        self.manager = FunctionToolManager()
        self.addAsyncCleanup(self.manager.disable_mcp_server)
        self.path = Path(self.manager.mcp_config_path)
        self.assertEqual(self.path.parent, self.root / "data")
        self.path.parent.mkdir(exist_ok=True)
        self.name = "目录 服务"
        self.doc = {
            "mcpServers": {self.name: STDIO_CONFIG, "peer": {"active": False}},
            "metadata": {"revision": 1},
        }
        self.assertTrue(self.manager.save_mcp_config(self.doc))

    def change(self, action, config=None):
        return self.service.change(self.manager, action, self.name, config)

    def once(self, marker):
        args = [*STDIO_CONFIG["args"], str(self.root / marker)]
        return {**STDIO_CONFIG, "args": args}

    async def assert_connected(self):
        client = self.manager.mcp_server_runtime_view[self.name].client
        response = await client.list_tools_and_save()
        self.assertEqual(response.tools, [])

    async def test_duplicate_or_reserved_namespace_never_probes_or_saves(self):
        from astrbot.core.agent.mcp_client import MCPTool

        await self.manager.enable_mcp_server(self.name, STDIO_CONFIG)
        before = self.path.read_bytes()
        with patch.object(
            self.manager,
            "test_mcp_server_connection",
            wraps=self.manager.test_mcp_server_connection,
        ) as probe:
            for name in (self.name, "peer", MCPTool.server_namespace(self.name)):
                with self.subTest(name=name), self.assertRaises(self.error):
                    await self.service.change(self.manager, "add", name, STDIO_CONFIG)
            probe.assert_not_awaited()
        self.assertEqual(self.path.read_bytes(), before)
        await self.assert_connected()

    async def test_missing_and_corrupt_config_are_not_replaced_on_probe_failure(self):
        from astrbot.core.provider.func_tool_manager import DEFAULT_MCP_CONFIG

        self.path.unlink()
        with patch.object(
            self.manager,
            "test_mcp_server_connection",
            side_effect=OSError("fixture-detail"),
        ) as probe:
            with self.assertRaisesRegex(self.error, "连接测试失败") as failure:
                await self.change("add", STDIO_CONFIG)
            self.assertNotIn("fixture-detail", str(failure.exception))
            self.assertFalse(self.path.exists())
            for invalid in (b'{"mcpServers":', b"{}", b'{"mcpServers":[]}'):
                self.path.write_bytes(invalid)
                with self.assertRaisesRegex(self.error, "配置文件"):
                    await self.change("add", STDIO_CONFIG)
                self.assertEqual(self.path.read_bytes(), invalid)
            probe.assert_awaited_once()
        self.path.unlink()
        await self.change("add", STDIO_CONFIG)
        servers = self.manager.load_mcp_config()["mcpServers"]
        self.assertTrue(servers[self.name]["active"])
        self.assertEqual(DEFAULT_MCP_CONFIG, {"mcpServers": {}})

    async def test_old_shutdown_error_never_commits_even_if_disconnect_completed(self):
        await self.manager.enable_mcp_server(self.name, STDIO_CONFIG)
        before = self.path.read_bytes()
        original_stop = self.manager.disable_mcp_server

        async def fail_after_stop(name, **kwargs):
            await original_stop(name, **kwargs)
            raise TimeoutError("fixture-detail")

        with (
            patch.object(self.manager, "disable_mcp_server", fail_after_stop),
            self.assertRaisesRegex(self.error, "断开旧服务超时") as failure,
        ):
            await self.change("update", {**STDIO_CONFIG, "active": False})
        self.assertNotIn("fixture-detail", str(failure.exception))
        self.assertIn("旧服务已重新连接", str(failure.exception))
        self.assertEqual(self.path.read_bytes(), before)
        await self.assert_connected()

    async def test_activation_failure_reports_whether_the_old_service_reconnected(self):
        for fail_restore in (False, True):
            with self.subTest(fail_restore=fail_restore):
                old = self.once("old-started") if fail_restore else STDIO_CONFIG
                self.doc["mcpServers"][self.name] = old
                self.assertTrue(self.manager.save_mcp_config(self.doc))
                await self.manager.enable_mcp_server(self.name, old)
                before = self.path.read_bytes()
                with self.assertRaisesRegex(self.error, "启用服务失败") as failure:
                    await self.change("update", self.once(f"candidate-{fail_restore}"))
                self.assertEqual(self.path.read_bytes(), before)
                if fail_restore:
                    self.assertIn("运行状态恢复失败", str(failure.exception))
                    self.assertNotIn(self.name, self.manager.mcp_server_runtime_view)
                else:
                    self.assertIn("旧服务已重新连接", str(failure.exception))
                    await self.assert_connected()
                    await self.manager.disable_mcp_server(self.name)

    async def test_cancel_after_new_connection_restores_old_runtime(self):
        started = asyncio.Event()
        candidate = None
        enable = self.manager.enable_mcp_server
        await enable(self.name, STDIO_CONFIG)
        before = self.path.read_bytes()

        async def pause_after_start(name, config, **kwargs):
            nonlocal candidate
            await enable(name, config, **kwargs)
            if config.get("env"):
                candidate = self.manager.mcp_server_runtime_view[name]
                started.set()
                await asyncio.Event().wait()

        with patch.object(self.manager, "enable_mcp_server", pause_after_start):
            new = {**STDIO_CONFIG, "env": {"FIXTURE_ROLE": "candidate"}}
            task = asyncio.create_task(self.change("update", new))
            try:
                await asyncio.wait_for(started.wait(), 60)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIsNot(self.manager.mcp_server_runtime_view[self.name], candidate)
        await self.assert_connected()

    async def test_truncated_save_requires_a_successful_and_verified_disk_repair(self):
        real_save = self.manager.save_mcp_config
        for recovery in ("saved", "false", "not_written"):
            with self.subTest(recovery=recovery):
                self.assertTrue(real_save(self.doc))

                def truncate_or_repair(doc, recovery=recovery):
                    if self.name not in doc["mcpServers"]:
                        self.path.write_bytes(b'{"mcpServers":')
                        return False
                    if recovery == "saved":
                        return real_save(doc)
                    return recovery == "not_written"

                with (
                    patch.object(self.manager, "save_mcp_config", truncate_or_repair),
                    self.assertRaisesRegex(self.error, "保存配置失败") as failure,
                ):
                    await self.change("remove")
                if recovery == "saved":
                    self.assertEqual(json.loads(self.path.read_bytes()), self.doc)
                    self.assertIn("磁盘配置已恢复", str(failure.exception))
                else:
                    self.assertEqual(self.path.read_bytes(), b'{"mcpServers":')
                    self.assertIn("磁盘配置恢复失败", str(failure.exception))
                self.assertIn("服务未运行", str(failure.exception))

    async def test_failed_save_rolls_back_only_the_value_it_wrote(self):
        real_save = self.manager.save_mcp_config
        for newer_target in (False, True):
            with self.subTest(newer_target=newer_target):
                self.assertTrue(real_save(self.doc))

                def fail_with_peer_edit(doc, newer_target=newer_target):
                    if doc["mcpServers"][self.name].get("active") is not False:
                        return real_save(doc)
                    doc["mcpServers"]["peer"] = {"command": "changed"}
                    if newer_target:
                        doc["mcpServers"][self.name] = {"command": "newer"}
                    self.assertTrue(real_save(doc))
                    return False

                with (
                    patch.object(self.manager, "save_mcp_config", fail_with_peer_edit),
                    self.assertRaises(self.error),
                ):
                    await self.change("disable")
                result = self.manager.load_mcp_config()["mcpServers"]
                self.assertEqual(result["peer"], {"command": "changed"})
                expected = {"command": "newer"} if newer_target else STDIO_CONFIG
                self.assertEqual(result[self.name], expected)
