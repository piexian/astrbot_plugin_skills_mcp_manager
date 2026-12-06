"""Management selection with AstrBot's actual SkillManager and SQLite settings."""

import asyncio
import importlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .support import PACKAGE
from .test_management_permissions import chat_event, sent_text


@unittest.skipUnless(
    os.environ.get("SKILL_SCAN_ASTRBOT_TESTS") == "1", "requires AstrBot"
)
class SkillCatalogTests(unittest.IsolatedAsyncioTestCase):
    name = "指南"

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ASTRBOT_ROOT": str(self.root)}))
        (self.root / "data" / "temp").mkdir(parents=True)

        from astrbot.api.agents import AgentPermissions, ContextWrapper
        from astrbot.core import resource_settings
        from astrbot.core.db.sqlite import SQLiteDatabase
        from astrbot.core.resource_settings import ResourceRef
        from astrbot.core.skills import skill_manager
        from astrbot.core.star.star import StarMetadata
        from astrbot.core.utils.shared_preferences import SharedPreferences
        from astrbot.core.workspace import resolve_workspace_root_for_umo

        self.db = SQLiteDatabase(str(self.root / "settings.db"))
        self.addAsyncCleanup(self.db.engine.dispose)
        await self.db.initialize()
        prefs = SharedPreferences(self.db)
        self.addAsyncCleanup(prefs.close)
        self.enterContext(patch.object(skill_manager, "sp", prefs))
        self.enterContext(patch.object(resource_settings, "sp", prefs))
        self.scope = resource_settings.SETTINGS_SCOPE

        self.event = chat_event()
        self.config = {"provider_settings": {"computer_use_runtime": "local"}}
        context = SimpleNamespace(
            _db=self.db, get_config=lambda umo: self.config, add_llm_tools=Mock()
        )
        main = importlib.import_module(f"{PACKAGE}.main")
        self.plugin = main.Main(context, {})
        self.tools = {t.name: t for t in context.add_llm_tools.call_args.args}
        self.wrapper = ContextWrapper(
            context=SimpleNamespace(
                event=self.event,
                context=context,
                permissions=AgentPermissions.from_event(self.event),
            )
        )
        workspace = await resolve_workspace_root_for_umo(
            self.event.unified_msg_origin, self.db
        )
        self.manager = skill_manager.SkillManager()
        self.roots = {
            "local": Path(self.manager.skills_root),
            "workspace": workspace / "skills",
        }
        self.keys = {
            s: ResourceRef("skill", s, None, self.name).key for s in self.roots
        }
        plugins = []
        for source in ("first", "second"):
            folder = "pkg-" + source
            plugin = StarMetadata(name=source, author="Team", root_dir_name=folder)
            plugins.append(plugin)
            self.roots[source] = Path(self.manager.plugins_root) / folder / "skills"
            self.keys[source] = ResourceRef(
                "skill", "plugin", plugin.plugin_id, self.name
            ).key
        self.enterContext(patch("astrbot.core.star.star.star_registry", plugins))
        for source, root in self.roots.items():
            directory = root / self.name
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_text(source, encoding="utf-8")
            (directory / f"{source}.txt").touch()

    async def tool(self, name, **kwargs):
        return json.loads(await self.tools[name].call(self.wrapper, **kwargs))

    async def command(self, name, *args):
        await getattr(self.plugin, f"skill_{name}")(self.event, *args)
        return self.event.get_result().get_plain_text()

    async def settings(self):
        rows = await self.db.get_preferences(self.scope, "global")
        return {row.key: row.value["val"] for row in rows}

    async def test_same_name_inventory_and_exact_reads(self):
        data = (await self.tool("list_skills"))["data"]
        self.assertNotIn(str(self.root), json.dumps(data, ensure_ascii=False))
        self.assertEqual(
            [x["resource_key"] for x in data["global_skills"]], [self.keys["local"]]
        )
        self.assertEqual(
            {x["plugin_name"] for x in data["plugin_skills"]},
            {"pkg-first", "pkg-second"},
        )
        self.assertTrue(all(x["readonly"] for x in data["plugin_skills"]))
        (workspace,) = data["workspace_skills"]
        self.assertEqual(workspace["resource_key"], self.keys["workspace"])
        self.assertTrue(workspace["discovered"] and workspace["readonly"])
        self.assertIsNone(workspace["active"])
        self.assertFalse(workspace["global_loadable"])
        self.assertNotIn("overrides_plugin", workspace)
        listing = await self.command("ls")
        self.assertIn("[已发现] [工作区级·只读]", listing)
        self.config["provider_settings"]["computer_use_runtime"] = "sandbox"
        for source, key in self.keys.items():
            self.assertIn(key, listing)
            self.assertIn(f"\n{source}\n", await self.command("read", key, "SKILL.md"))
            self.assertIn(f"{source}.txt", await self.command("files", key))
        self.config.clear()
        self.assertEqual((await self.tool("list_skills"))["data"]["runtime"], "none")

    async def test_ambiguous_and_missing_targets_do_not_mutate(self):
        for name, args in (
            ("on", ()),
            ("off", ()),
            ("del", ()),
            ("read", ("SKILL.md",)),
            ("files", ()),
        ):
            result = await self.command(name, self.name, *args)
            for key in self.keys.values():
                self.assertIn(key, result)
        async with asyncio.timeout(3):
            await self.plugin.skill_update(self.event, self.name)
        for key in self.keys.values():
            self.assertIn(key, sent_text(self.event))
        for selector in ("不存在", "skills/%2E%2E%2Fsecret", "skills/指南"):
            for tool, kwargs in (
                ("disable_skill", {}),
                ("enable_skill", {}),
                ("delete_skill", {"confirm": True}),
            ):
                result = await self.tool(tool, skill_name=selector, **kwargs)
                self.assertFalse(result["ok"])
                self.assertIn("未找到", result["error"])
        self.assertEqual(await self.settings(), {})
        for root in self.roots.values():
            self.assertTrue((root / self.name / "SKILL.md").is_file())

    async def test_scoped_switch_preserves_the_stored_row(self):
        key = self.keys["second"]
        await self.db.insert_preference_or_update(
            self.scope, "global", key, {"val": {"extra": "keep"}}
        )
        self.assertTrue((await self.tool("disable_skill", skill_name=key))["ok"])
        self.assertIn("成功", await self.command("off", self.keys["local"]))
        expected = {
            key: {"enabled": False, "extra": "keep"},
            self.keys["local"]: {"enabled": False},
        }
        self.assertEqual(await self.settings(), expected)
        items = (await self.tool("list_skills"))["data"]["skills"]
        switches = {item["resource_key"]: item["active"] for item in items}
        self.assertEqual(
            switches, {self.keys["local"]: False, self.keys["first"]: True, key: False}
        )
        self.assertIn("成功", await self.command("on", key))
        expected[key]["enabled"] = True
        for source, reason in (
            ("first", "pkg-first"),
            ("workspace", "工作区 Skill"),
            ("local", "宿主不允许"),
        ):
            selector = self.keys[source]
            self.assertIn(reason, await self.command("del", selector))
            result = await self.tool("delete_skill", skill_name=selector, confirm=True)
            self.assertFalse(result["ok"])
            self.assertIn(reason, result["error"])
            self.assertTrue((self.roots[source] / self.name / "SKILL.md").exists())
        result = await self.tool("enable_skill", skill_name=self.keys["workspace"])
        self.assertFalse(result["ok"])
        self.assertIn("工作区 Skill", result["error"])
        self.assertEqual(await self.settings(), expected)

    async def test_new_install_and_existing_local_update(self):
        from astrbot.core.resource_settings import ResourceRef

        name = "会话指南"
        workspace = self.roots["workspace"] / name / "SKILL.md"
        workspace.parent.mkdir()
        workspace.write_text("Workspace", encoding="utf-8")
        archive = self.root / "upload.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(f"{name}/SKILL.md", "New guide")
        args = {"zip_path": str(archive), "confirm": True}
        result = await self.tool("update_skill_from_zip", skill_name=name, **args)
        self.assertEqual(result["scan"]["limitations"][0]["code"], "readonly_skill")
        local = self.roots["local"] / name / "SKILL.md"
        self.assertFalse(local.exists())
        self.assertTrue((await self.tool("install_skill", zip_path=str(archive)))["ok"])
        plugin = self.roots["first"] / name / "SKILL.md"
        plugin.parent.mkdir()
        plugin.write_text("Plugin", encoding="utf-8")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(f"{name}/SKILL.md", "Replacement")
        result = await self.tool("install_skill", zip_path=str(archive))
        self.assertFalse(result["ok"])
        result = await self.tool("update_skill_from_zip", skill_name=name, **args)
        self.assertEqual(result["scan"]["limitations"][0]["code"], "ambiguous_skill")
        self.assertEqual(local.read_text(), "New guide")
        key = ResourceRef("skill", "local", None, name).key
        result = await self.tool("update_skill_from_zip", skill_name=key, **args)
        self.assertTrue(result["ok"], result)
        self.assertEqual(local.read_text(), "Replacement")
        self.assertEqual(workspace.read_text(), "Workspace")
        self.assertEqual(plugin.read_text(), "Plugin")

    async def test_read_boundaries_and_sandbox_only(self):
        external = self.root / "outside" / "preset" / "SKILL.md"
        external.parent.mkdir(parents=True)
        external.write_text(
            "---\ndescription: Private description\n---\n", encoding="utf-8"
        )
        (external.parent / "private.txt").touch()
        local = self.roots["local"] / self.name
        (local / "link").symlink_to(external)
        (local / "subdir").symlink_to(external.parent, target_is_directory=True)
        listing = await self.command("files", self.keys["local"])
        self.assertIn("link [符号链接]", listing)
        self.assertNotIn("private.txt", listing)
        result = await self.command("read", self.keys["local"], "link")
        self.assertIn("非法文件路径", result)
        plugin_link = self.roots["first"] / "escaped"
        plugin_link.symlink_to(external.parent, target_is_directory=True)
        self.assertIn("[失败]", await self.command("read", "escaped", "SKILL.md"))
        manifest = local / "SKILL.md"
        manifest.unlink()
        manifest.symlink_to(external)
        self.assertIn("[失败]", await self.command("files", self.keys["local"]))
        workspace = self.roots["workspace"] / self.name
        peer = workspace.parent / "peer" / "SKILL.md"
        peer.parent.mkdir()
        peer.write_text("Peer guide", encoding="utf-8")
        (workspace / "SKILL.md").unlink()
        (workspace / "SKILL.md").symlink_to(peer)
        result = await self.command("read", self.keys["workspace"], "workspace.txt")
        self.assertIn("[失败]", result)
        self.assertNotIn("Private description", await self.command("ls"))
        data = (await self.tool("list_skills"))["data"]
        self.assertNotIn("Private description", json.dumps(data))
        self.config["provider_settings"]["computer_use_runtime"] = "sandbox"
        self.manager.set_sandbox_skills_cache(
            [{"name": "preset", "path": str(external)}]
        )
        for command, args in (
            ("read", ("SKILL.md",)),
            ("files", ()),
            ("off", ()),
            ("del", ()),
        ):
            result = await self.command(command, "sandbox/skills/preset", *args)
            self.assertIn("沙盒预置", result)
        self.assertEqual(await self.settings(), {})

    async def test_failed_workspace_lookup_does_not_authorize_a_bare_name(self):
        directory = self.roots["local"] / "无重名"
        directory.mkdir()
        (directory / "SKILL.md").touch()
        self.assertIn("成功", await self.command("off", directory.name))
        before = await self.settings()
        workspace = self.roots["workspace"]
        workspace.rename(workspace.with_name("saved-skills"))
        workspace.touch()
        data = (await self.tool("list_skills"))["data"]
        self.assertIn("查询失败", data["workspace_error"])
        self.assertIn(data["workspace_error"], await self.command("on", directory.name))
        self.assertEqual(await self.settings(), before)
