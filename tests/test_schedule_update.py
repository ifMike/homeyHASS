"""The 2.2.0 update must keep existing installs working with the old API key."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

_ROOT = Path(__file__).resolve().parents[1]
_PKG = _ROOT / "custom_components" / "homey_hass"


def _load(name: str, filename: str):
    path = _PKG / filename
    spec = importlib.util.spec_from_file_location(
        name,
        path,
        submodule_search_locations=[str(_PKG)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "custom_components.homey_hass"
    spec.loader.exec_module(module)
    return module


def _load_api():
    sys.modules.setdefault("aiohttp", MagicMock())
    sys.modules.setdefault("socketio", MagicMock())
    ha_exc = sys.modules.get("homeassistant.exceptions")
    if ha_exc is None:
        ha_exc = MagicMock()
        ha_exc.ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
        sys.modules["homeassistant.exceptions"] = ha_exc

    sys.modules["custom_components.homey_hass.const"] = _load(
        "const_for_schedule_update", "const.py"
    )
    sys.modules["custom_components.homey_hass.permissions"] = _load(
        "permissions_for_schedule_update", "permissions.py"
    )
    sys.modules["custom_components.homey_hass.schedules"] = _load(
        "schedules_for_schedule_update", "schedules.py"
    )
    return _load("homey_api_for_schedule_update", "homey_api.py")


_api_mod = _load_api()
_schedules = sys.modules["custom_components.homey_hass.schedules"]
_key_update = _load("api_key_update_under_test", "api_key_update.py")
HomeyAPI = _api_mod.HomeyAPI
resolve_api_key_update = _key_update.resolve_api_key_update
schedule_permission_notice = _schedules.schedule_permission_notice


class _FakeResponse:
    def __init__(self, status: int, payload=None) -> None:
        self.status = status
        self._payload = payload if payload is not None else {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple] = []

    def get(self, url: str) -> _FakeResponse:
        self.calls.append(("GET", url))
        return self._responses.pop(0)

    def put(self, url: str, json=None) -> _FakeResponse:
        self.calls.append(("PUT", url, json))
        return self._responses.pop(0)


def _api_with(responses: list[_FakeResponse]) -> HomeyAPI:
    api = HomeyAPI("192.168.1.10", "old-key")
    api.session = _FakeSession(responses)
    return api


def test_old_api_key_without_schedule_permission_does_not_raise() -> None:
    api = _api_with([_FakeResponse(403), _FakeResponse(403)])
    schedules = asyncio.run(api.get_schedules())
    assert schedules == {}
    assert api.schedules_permission_missing is True


def test_unauthorized_schedule_read_is_treated_as_missing_permission() -> None:
    api = _api_with([_FakeResponse(401), _FakeResponse(401)])
    schedules = asyncio.run(api.get_schedules())
    assert schedules == {}
    assert api.schedules_permission_missing is True


def test_homey_without_schedules_does_not_ask_for_a_new_key() -> None:
    api = _api_with([_FakeResponse(404), _FakeResponse(404)])
    schedules = asyncio.run(api.get_schedules())
    assert schedules == {}
    assert api.schedules_permission_missing is False


def test_schedule_read_with_permission_returns_switches() -> None:
    payload = {
        "abc": {"id": "abc", "name": "Kitchen", "enabled": False},
    }
    api = _api_with([_FakeResponse(200, payload)])
    schedules = asyncio.run(api.get_schedules())
    assert schedules["abc"]["name"] == "Kitchen"
    assert api.schedules_permission_missing is False


def test_schedule_network_error_does_not_raise() -> None:
    class _BrokenSession:
        def get(self, url: str):
            raise OSError("offline")

    api = HomeyAPI("192.168.1.10", "old-key")
    api.session = _BrokenSession()
    schedules = asyncio.run(api.get_schedules())
    assert schedules == {}
    assert api.schedules_permission_missing is False


def test_turning_a_schedule_on_without_write_permission_fails_safely() -> None:
    api = _api_with([_FakeResponse(403), _FakeResponse(403)])
    api.schedules = {"abc": {"id": "abc", "enabled": False}}
    assert asyncio.run(api.set_schedule_enabled("abc", True)) is False
    assert api.schedules["abc"]["enabled"] is False


def test_blank_api_key_keeps_the_current_key() -> None:
    token, accepted = resolve_api_key_update("old-key", "  ", True)
    assert token == "old-key"
    assert accepted is True


def test_invalid_new_api_key_keeps_the_current_key() -> None:
    token, accepted = resolve_api_key_update("old-key", "bad-key", False)
    assert token == "old-key"
    assert accepted is False


def test_valid_new_api_key_replaces_the_current_key() -> None:
    token, accepted = resolve_api_key_update("old-key", " new-key ", True)
    assert token == "new-key"
    assert accepted is True


def test_missing_schedule_permission_notice_says_devices_keep_working() -> None:
    title, message = schedule_permission_notice()
    assert "Schedule switches" in title
    assert "devices keep working" in message
    assert "Configure" in message
    assert "Do not remove" in message


def test_setup_shows_and_clears_the_schedule_permission_notice() -> None:
    text = (_PKG / "__init__.py").read_text(encoding="utf-8")
    assert "api.schedules_permission_missing" in text
    assert "schedule_permission_notice()" in text
    assert "persistent_notification.async_create" in text
    assert "persistent_notification.async_dismiss" in text
    assert "schedule_coordinator" in text


def test_schedule_setup_failure_does_not_stop_device_setup() -> None:
    init_text = (_PKG / "__init__.py").read_text(encoding="utf-8")
    coordinator_text = (_PKG / "coordinator.py").read_text(encoding="utf-8")
    assert "Schedules are optional" in init_text
    assert "await coordinator.async_config_entry_first_refresh()" in init_text
    assert "return {}" in coordinator_text


def test_docs_say_the_old_key_still_works() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    info = (_ROOT / "info.md").read_text(encoding="utf-8")
    for text in (readme, info):
        assert "keep the current key" in text
        assert "Devices keep working" in text or "devices keep working" in text
        assert "Do not remove" in text
