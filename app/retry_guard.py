"""Revalidate the authorization of a queued retry before connecting."""

from __future__ import annotations

from typing import Any

from . import permissions
from .actions import get_action
from .config import settings
from .database import query_one


def allowed(
    user_id: Any, username: str, action_name: str, device_id: int, params: dict[str, Any],
) -> bool:
    """Check the submitting account, current scope, and secondary devices."""
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return False
    row = query_one(
        "SELECT username, is_active FROM users WHERE id=?", (user_id,)
    )
    if not row or not row["is_active"] or row["username"] != username:
        return False
    user = permissions.load(user_id)
    if params.get("_retry_requires_full") is True and not permissions.has(user, permissions.FULL):
        return False
    if not permissions.can_run(user, action_name) or not permissions.can_touch(user, [device_id]):
        return False
    if not query_one("SELECT id FROM devices WHERE id=? AND enabled=1", (device_id,)):
        return False
    show_sensitive = str(params.get("show_sensitive") or "").strip().lower() in (
        "1", "true", "yes", "on", "да",
    )
    if show_sensitive and not {
        "backup": settings.backup_allow_sensitive,
        "upgrade_ros": settings.update_allow_sensitive,
    }.get(action_name, True):
        return False
    try:
        action = get_action(action_name)
        for param in action.params:
            if param.type != "device" or not params.get(param.name):
                continue
            target_id = int(str(params[param.name]))
            if (
                target_id == device_id
                or not permissions.can_touch(user, [target_id])
                or not query_one("SELECT id FROM devices WHERE id=? AND enabled=1", (target_id,))
            ):
                return False
    except (ValueError, TypeError):
        return False
    return True
