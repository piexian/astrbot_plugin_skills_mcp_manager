"""Offline ZIP transfer and active-sandbox synchronization with the AstrBot SDK."""

import asyncio
import importlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from .support import PACKAGE


def archive(member, content):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        bundle.writestr(member, content)
    return stream.getvalue()


@unittest.skipUnless(
    os.environ.get("SKILL_SCAN_ASTRBOT_TESTS") == "1",
    "requires opt-in AstrBot environment",
)
class SandboxTransferTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}))
        self.temp = self.root / "data" / "temp"
        self.temp.mkdir(parents=True)
        self.tools = importlib.import_module(f"{PACKAGE}.tools.skill_tools")
        self.client = importlib.import_module(
            "astrbot.core.astr_agent_runtime.computer.computer_client"
        )
        self.booters = self.enterContext(
            patch.object(self.client, "session_booter", {})
        )
        self.umo = "test:GroupMessage:room-a"
        self.config = {"provider_settings": {"computer_use_runtime": "sandbox"}}

        def get_config(*, umo):
            if umo != self.umo:
                raise ValueError("no configuration for this session")
            return self.config

        self.star = SimpleNamespace(get_config=Mock(side_effect=get_config))
        self.context = SimpleNamespace(
            context=SimpleNamespace(
                event=SimpleNamespace(role="admin", unified_msg_origin=self.umo),
                context=self.star,
            )
        )
        self.host = self.root / "guide.zip"
        self.original = archive("SKILL.md", b"Host guide")
        self.host.write_bytes(self.original)
        self.installed = self.root / "data" / "skills" / "guide" / "SKILL.md"

    async def install(self, **kwargs):
        return json.loads(
            await self.tools.InstallSkillTool().call(
                self.context, zip_path=str(self.host), **kwargs
            )
        )

    async def test_sandbox_shadows_host_for_install_and_replace(self):
        from astrbot.core.astr_agent_runtime.computer.booters.shipyard_neo import (
            ShipyardNeoBooter,
        )

        bundles = []

        async def reject_upload(_remote, content):
            with zipfile.ZipFile(io.BytesIO(content)) as bundle:
                bundles.append(bundle.read("guide/SKILL.md"))
            raise OSError("sandbox offline during sync")

        filesystem = SimpleNamespace(
            download=AsyncMock(
                side_effect=[
                    archive("SKILL.md", b"Sandbox guide"),
                    archive("guide/SKILL.md", b"Updated"),
                ]
            ),
            upload=AsyncMock(side_effect=reject_upload),
        )
        booter = ShipyardNeoBooter(endpoint_url="", access_token="")
        booter._sandbox = SimpleNamespace(
            filesystem=filesystem, status="running", refresh=AsyncMock()
        )
        booter._shell = SimpleNamespace(exec=AsyncMock(return_value={"success": True}))
        self.booters[self.umo] = booter
        with (
            patch.object(
                self.client, "get_booter", wraps=self.client.get_booter
            ) as get_booter,
            patch.object(
                booter, "download_file", wraps=booter.download_file
            ) as transfer,
            self.assertLogs("astrbot", level="WARNING") as logs,
        ):
            first = await self.install()
            self.assertTrue(first["ok"], first)
            self.assertEqual(self.installed.read_bytes(), b"Sandbox guide")
            update = json.loads(
                await self.tools.UpdateSkillFromZipTool().call(
                    self.context,
                    skill_name="guide",
                    zip_path=str(self.host),
                    confirm=True,
                )
            )
        self.assertTrue(update["ok"], update)
        self.assertEqual(update["operation_status"], "completed")
        self.assertEqual(self.installed.read_bytes(), b"Updated")
        self.assertEqual(self.host.read_bytes(), self.original)
        self.assertEqual(bundles, [b"Sandbox guide", b"Updated"])
        self.assertTrue(
            any("sandbox offline during sync" in msg for msg in logs.output)
        )
        self.assertEqual(get_booter.await_count, 2)
        for call in get_booter.await_args_list:
            self.assertEqual(call.args, (self.star, self.umo))
        self.assertEqual(transfer.await_count, 2)
        directories = set()
        for call in transfer.await_args_list:
            remote, local = call.args
            self.assertEqual(remote, str(self.host))
            directories.add(Path(local).parent)
            self.assertFalse(Path(local).parent.exists())
        self.assertEqual(len(directories), 2)

    async def test_denial_and_cancellation_remove_partial_downloads(self):
        started = asyncio.Event()
        partials = []

        async def download(_remote, local):
            path = Path(local)
            path.write_bytes(b"partial zip")
            partials.append(path)
            if len(partials) == 1:
                raise PermissionError("Access denied: path must be within workspace")
            started.set()
            await asyncio.Future()

        booter = SimpleNamespace(
            available=AsyncMock(return_value=True),
            download_file=AsyncMock(side_effect=download),
            shell=SimpleNamespace(exec=AsyncMock()),
        )
        self.booters[self.umo] = booter
        with self.assertLogs("astrbot", level="ERROR"):
            denied = await asyncio.wait_for(self.install(), 3)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["scan"]["status"], "incomplete")
        booter.download_file.assert_awaited_once()
        self.assertFalse(partials[0].parent.exists())

        task = asyncio.create_task(self.install())
        try:
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual(partials[-1].read_bytes(), b"partial zip")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(partials[-1].parent.exists())
        self.assertEqual(booter.download_file.await_count, 2)
        booter.shell.exec.assert_not_awaited()
        self.assertFalse(self.installed.exists())
        self.assertEqual(self.host.read_bytes(), self.original)

    async def test_local_and_none_only_borrow_existing_absolute_files(self):
        with patch.object(self.client, "get_booter") as get_booter:
            for runtime in ("local", "none"):
                self.config["provider_settings"]["computer_use_runtime"] = runtime
                result = await self.install(skill_name_hint=runtime)
                self.assertTrue(result["ok"], result)
                target = self.installed.parents[1] / runtime / "SKILL.md"
                self.assertEqual(target.read_bytes(), b"Host guide")
                for path in (
                    os.path.relpath(self.host),
                    self.root,
                    self.root / "missing.zip",
                ):
                    with self.assertLogs("astrbot", level="ERROR"):
                        denied = json.loads(
                            await self.tools.InstallSkillTool().call(
                                self.context, zip_path=str(path)
                            )
                        )
                    self.assertEqual(denied["operation_status"], "not_performed")
            get_booter.assert_not_awaited()
        self.assertEqual(self.host.read_bytes(), self.original)

    async def test_unrecognized_or_unreadable_config_never_borrows_host_file(self):
        with patch.object(self.client, "get_booter") as get_booter:
            for profile in (
                {"provider_settings": {"computer_use_runtime": "other"}},
                {"provider_settings": {}},
                {},
                None,
                ValueError("invalid session config"),
            ):
                with (
                    self.subTest(profile=profile),
                    self.assertLogs("astrbot", level="ERROR"),
                ):
                    self.star.get_config.side_effect = [profile]
                    result = await self.install()
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["scan"]["status"], "incomplete")
            get_booter.assert_not_awaited()
        self.assertFalse(self.installed.exists())
        self.assertEqual(self.host.read_bytes(), self.original)

    async def test_install_and_delete_wait_for_serialized_sync(self):
        self.config["provider_settings"]["computer_use_runtime"] = "local"
        snapshots = []
        syncing = asyncio.Event()
        deleted = asyncio.Event()
        release = asyncio.Event()

        async def synchronize():
            snapshots.append(
                self.installed.read_bytes() if self.installed.exists() else None
            )
            if len(snapshots) == 1:
                syncing.set()
                await release.wait()
                raise OSError("sync unavailable")

        delete_skill = self.tools.SkillManager.delete_skill

        def observe_deletion(manager, name):
            delete_skill(manager, name)
            deleted.set()

        with (
            patch.object(self.tools.SkillManager, "delete_skill", observe_deletion),
            patch.object(
                self.client, "sync_skills_to_active_sandboxes", side_effect=synchronize
            ),
            self.assertLogs("astrbot", level="WARNING"),
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                installation = tasks.create_task(self.install())
                await syncing.wait()
                deletion = tasks.create_task(
                    self.tools.DeleteSkillTool().call(
                        self.context, skill_name="guide", confirm=True
                    )
                )
                await deleted.wait()
                self.assertFalse(self.installed.exists())
                self.assertFalse(installation.done())
                self.assertFalse(deletion.done())
                self.assertEqual(snapshots, [b"Host guide"])
                release.set()
        self.assertEqual(snapshots, [b"Host guide", None])
        self.assertTrue(installation.result()["ok"])
        self.assertEqual(installation.result()["operation_status"], "completed")
        self.assertIn("沙盒同步失败", installation.result()["message"])
        self.assertTrue(json.loads(deletion.result())["ok"])
