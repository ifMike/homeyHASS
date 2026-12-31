"""Helpers for Homey Schedules."""
from __future__ import annotations

from typing import Any


def _looks_like_schedule(item: dict[str, Any]) -> bool:
    """Return True when a dict has fields Homey uses on a Schedule."""
    return any(key in item for key in ("id", "name", "enabled", "events", "targetUris"))


def normalize_schedules(payload: Any) -> dict[str, dict[str, Any]]:
    """Return schedules keyed by id from a Homey list or id map.

    Unknown shapes become an empty dict so a missing or unexpected response
    cannot break switch setup.
    """
    if isinstance(payload, list):
        schedules: dict[str, dict[str, Any]] = {}
        for item in payload:
            if not isinstance(item, dict) or not _looks_like_schedule(item):
                continue
            schedule_id = item.get("id")
            if isinstance(schedule_id, str) and schedule_id:
                schedules[schedule_id] = item
        return schedules

    if not isinstance(payload, dict):
        return {}

    inner = payload.get("result", payload.get("schedules"))
    if inner is not None and inner is not payload:
        return normalize_schedules(inner)

    nested_schedules = any(
        isinstance(item, dict) and _looks_like_schedule(item) for item in payload.values()
    )
    schedule_id = payload.get("id")
    if (
        not nested_schedules
        and _looks_like_schedule(payload)
        and isinstance(schedule_id, str)
        and schedule_id
    ):
        return {schedule_id: payload}

    schedules = {}
    for key, item in payload.items():
        if not isinstance(item, dict) or not _looks_like_schedule(item):
            continue
        schedule_id = item.get("id") if isinstance(item.get("id"), str) else key
        if isinstance(schedule_id, str) and schedule_id:
            schedules[schedule_id] = item
    return schedules


def schedule_is_enabled(schedule: dict[str, Any] | None) -> bool:
    """Return True only when Homey reports the schedule as enabled."""
    if not schedule:
        return False
    return schedule.get("enabled") is True


def schedule_display_name(schedule: dict[str, Any] | None) -> str:
    """Return the schedule name, or a stable fallback."""
    if not schedule:
        return "Schedule"
    name = schedule.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return "Schedule"


def schedule_permission_notice() -> tuple[str, str]:
    """Return the title and message shown when Schedule permission is missing."""
    title = "Homey: Schedule switches need a new API key"
    message = (
        "This update is installed and your devices keep working.\n\n"
        "Schedule switches need a new Homey API key with full access. "
        "Homey cannot add permissions to the current key.\n\n"
        "Create a new key in Homey, then open "
        "**Settings → Devices & services → Homey → Configure → Connection & Polling** "
        "and paste it. Do not remove the Homey integration."
    )
    return title, message
