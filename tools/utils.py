"""Shared utilities for Skills & MCP management tools."""

from __future__ import annotations

from typing import Any

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runtime import get_agent_permissions
from astrbot.core.astr_agent_context import AstrAgentContext

# Sensitive config keys whose values should be masked in output
SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "secret",
        "password",
        "authorization",
        "auth",
        "credential",
        "credentials",
        "private_key",
        "access_token",
        "refresh_token",
    }
)

# Maximum length for diff target_content to prevent performance issues
MAX_DIFF_TARGET_LEN = 50000


def admin_permission_error(context: ContextWrapper[AstrAgentContext]) -> str | None:
    if get_agent_permissions(context).is_admin:
        return None
    return "本次调用无管理员权限。"


def mask_sensitive(config: dict) -> dict:
    """Return a display copy without credentials, endpoints or launch arguments."""

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                label = key.casefold().replace("-", "_")
                if (
                    label in {"args", "headers", "env"}
                    or label.endswith("url")
                    or any(part in label for part in SENSITIVE_KEYS)
                ):
                    result[key] = "***"
                else:
                    result[key] = redact(item)
            return result
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, str) and "://" in value:
            return "***"
        return value

    return redact(config)
