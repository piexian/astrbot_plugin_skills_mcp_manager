"""Source-aware Skill inventory for management commands and tools."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.core import resource_settings
from astrbot.core.skills.skill_manager import (
    WORKSPACE_SKILLS_ROOT,
    SkillInfo,
    SkillManager,
)
from astrbot.core.utils.astrbot_path import get_astrbot_builtin_plugin_path
from astrbot.core.workspace import resolve_workspace_root_for_umo


class SkillCatalogError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _workspace_skills(manager: SkillManager, root: Path) -> list[SkillInfo]:
    directory = root / WORKSPACE_SKILLS_ROOT
    try:
        resolved = directory.resolve(strict=True)
    except FileNotFoundError:
        if directory.is_symlink():
            raise
    else:
        if not resolved.is_relative_to(root):
            raise ValueError("Workspace skills directory is outside the workspace")
        # SkillManager silently skips directories it cannot enumerate.
        with os.scandir(resolved) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and not os.access(
                    entry.path, os.R_OK | os.X_OK
                ):
                    raise PermissionError(f"Unreadable workspace Skill: {entry.name}")
    return manager.list_workspace_skills(root)


def _readonly(skill: SkillInfo, action: str) -> SkillCatalogError:
    source = skill.resource_ref.source
    if source == "workspace":
        label = "当前会话工作区 Skill，不能全局加载"
    elif source == "plugin":
        label = f"插件级 Skill（所属插件: {skill.plugin_name}，文件只读）"
    else:
        label = "沙盒预置 Skill"
    return SkillCatalogError(
        "readonly_skill", f"'{skill.name}' 是{label}，不支持{action}。"
    )


@dataclass
class SkillCatalog:
    manager: SkillManager
    runtime: str
    skills: list[SkillInfo]
    workspace_root: Path | None
    workspace_error: str | None

    @classmethod
    async def load(cls, manager: SkillManager, umo: str, context: Any) -> SkillCatalog:
        root = None
        workspace = []
        error = None
        if umo:
            try:
                async with asyncio.timeout(3):
                    root = await resolve_workspace_root_for_umo(
                        umo, getattr(context, "_db", None)
                    )
                workspace = _workspace_skills(manager, root)
            except Exception:
                logger.warning("Could not list workspace skills", exc_info=True)
                error = "工作区 Skills 查询失败，请稍后重试。"
        else:
            error = "无法识别当前会话，不能查询工作区 Skills。"

        try:
            cfg = context.get_config(umo=umo)
            runtime = cfg.get("provider_settings", {}).get(
                "computer_use_runtime", "none"
            )
            skills = manager.list_skills(
                runtime=runtime, include_same_names=True, show_sandbox_path=False
            )
        except Exception as exc:
            logger.exception("Could not load the Skill management inventory")
            raise SkillCatalogError(
                "catalog_unavailable", "无法读取 Skill 管理清单。"
            ) from exc
        return cls(manager, runtime, [*skills, *workspace], root, error)

    def inventory(self) -> dict:
        data = {
            "skills": [],
            "global_skills": [],
            "plugin_skills": [],
            "workspace_skills": [],
            "runtime": self.runtime,
            "workspace_note": "工作区清单只表示已发现。本次可用的 Skills 和路径以宿主注入为准。",
        }
        for skill in self.skills:
            ref = skill.resource_ref
            scope = ref.source if ref.source in {"plugin", "workspace"} else "global"
            item = {
                "name": skill.name,
                "resource_key": ref.key,
                "description": skill.description,
                "active": skill.active if ref.source in {"local", "plugin"} else None,
                "level": "global" if ref.source == "local" else ref.source,
                "scope": scope,
                "global_loadable": scope != "workspace",
                "source_type": skill.source_type,
                "source_label": skill.source_label,
                "local_exists": skill.local_exists,
                "sandbox_exists": skill.sandbox_exists,
                "readonly": skill.readonly or ref.source == "sandbox",
            }
            if skill.local_exists and skill.description:
                try:
                    self._host_directory(skill)
                except (SkillCatalogError, OSError, RuntimeError):
                    item["description"] = ""
                    item["read_error"] = "无法在所选来源内读取 Skill 说明文件。"
            if scope == "plugin":
                item.update(
                    plugin_name=skill.plugin_name,
                    plugin_id=ref.source_id,
                    preset=skill.preset,
                )
            if scope == "workspace":
                item["discovered"] = True
            else:
                data["skills"].append(item)
            data[f"{scope}_skills"].append(item)
        if self.workspace_error:
            data["workspace_error"] = self.workspace_error
        return data

    def select(self, selector: str) -> SkillInfo:
        matches = [s for s in self.skills if s.resource_ref.key == selector]
        if not matches:
            if self.workspace_error:
                raise SkillCatalogError("workspace_unavailable", self.workspace_error)
            matches = [s for s in self.skills if s.name == selector]
        if not matches:
            raise SkillCatalogError("missing_skill", f"未找到 Skill: {selector}")
        if len(matches) > 1:
            keys = "\n".join(s.resource_ref.key for s in matches)
            raise SkillCatalogError(
                "ambiguous_skill",
                f"Skill '{selector}' 有多个来源，请使用资源键：\n{keys}",
            )
        skill = matches[0]
        if (
            not skill.name.rstrip(" .")
            or Path(skill.name).name != skill.name
            or "\\" in skill.name
        ):
            raise SkillCatalogError(
                "invalid_name", "清单中的 Skill 名称不是安全的目录名。"
            )
        return skill

    def local_target(self, selector: str, action: str) -> SkillInfo:
        skill = self.select(selector)
        if skill.resource_ref.source != "local":
            raise _readonly(skill, action)
        return skill

    async def set_enabled(self, selector: str, enabled: bool) -> None:
        skill = self.select(selector)
        if skill.resource_ref.source not in {"local", "plugin"}:
            raise _readonly(skill, "全局启停")
        await resource_settings.update_setting(skill.resource_ref, enabled=enabled)

    def delete(self, selector: str) -> None:
        skill = self.local_target(selector, "删除")
        try:
            self.manager.delete_skill(skill.name)
        except PermissionError as exc:
            if self.manager.is_plugin_skill(skill.name):
                raise SkillCatalogError(
                    "readonly_skill",
                    f"宿主不允许删除与插件级 Skill 同名的本地 Skill: {skill.name}",
                ) from exc
            raise

    def readable_directory(self, selector: str) -> Path:
        return self._host_directory(self.select(selector))

    def _host_directory(self, skill: SkillInfo) -> Path:
        source = skill.resource_ref.source
        if source == "sandbox":
            raise SkillCatalogError(
                "sandbox_only", "沙盒预置 Skill 没有可读取的宿主目录。"
            )

        manifest = Path(skill.path)
        if source == "plugin":
            root = Path(
                get_astrbot_builtin_plugin_path()
                if skill.preset
                else self.manager.plugins_root
            )
            relative = Path(skill.plugin_name) / "skills"
            if skill.name != skill.plugin_name or manifest.parent != root / relative:
                relative /= skill.name
        elif source == "workspace":
            assert self.workspace_root is not None
            root = self.workspace_root
            relative = Path(WORKSPACE_SKILLS_ROOT) / skill.name
        else:
            root = Path(self.manager.skills_root)
            relative = Path(skill.name)

        directory = root.resolve() / relative
        if (
            directory.resolve(strict=True) != directory
            or not manifest.resolve(strict=True).is_relative_to(directory)
            or not manifest.is_file()
        ):
            raise SkillCatalogError(
                "unsafe_target", "Skill 目录或说明文件不在所选来源内。"
            )
        return directory
