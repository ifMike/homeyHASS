"""Socket.IO stays disconnected unless the device list was actually read."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

_ROOT = Path(__file__).resolve().parents[1]
_API_PATH = _ROOT / "custom_components" / "homey_hass" / "homey_api.py"


def _load_subscription_check():
    sys.modules.setdefault("aiohttp", MagicMock())
    sys.modules.setdefault("socketio", MagicMock())
    ha_exc = sys.modules.get("homeassistant.exceptions")
    if ha_exc is None:
        ha_exc = MagicMock()
        ha_exc.ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
        sys.modules["homeassistant.exceptions"] = ha_exc

    const_path = _ROOT / "custom_components" / "homey_hass" / "const.py"
    const_spec = importlib.util.spec_from_file_location("const_for_socketio", const_path)
    assert const_spec is not None and const_spec.loader is not None
    const_mod = importlib.util.module_from_spec(const_spec)
    const_spec.loader.exec_module(const_mod)
    sys.modules["custom_components.homey_hass.const"] = const_mod

    permissions_path = _ROOT / "custom_components" / "homey_hass" / "permissions.py"
    perm_spec = importlib.util.spec_from_file_location(
        "permissions_for_socketio", permissions_path
    )
    assert perm_spec is not None and perm_spec.loader is not None
    perm_mod = importlib.util.module_from_spec(perm_spec)
    perm_spec.loader.exec_module(perm_mod)
    sys.modules["custom_components.homey_hass.permissions"] = perm_mod

    schedules_path = _ROOT / "custom_components" / "homey_hass" / "schedules.py"
    schedules_spec = importlib.util.spec_from_file_location(
        "schedules_for_socketio", schedules_path
    )
    assert schedules_spec is not None and schedules_spec.loader is not None
    schedules_mod = importlib.util.module_from_spec(schedules_spec)
    schedules_spec.loader.exec_module(schedules_mod)
    sys.modules["custom_components.homey_hass.schedules"] = schedules_mod

    spec = importlib.util.spec_from_file_location(
        "homey_api_under_test",
        _API_PATH,
        submodule_search_locations=[str(_API_PATH.parent)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "custom_components.homey_hass"
    spec.loader.exec_module(module)
    return module.socketio_subscription_succeeded


socketio_subscription_succeeded = _load_subscription_check()


def test_empty_hub_stays_connected_when_the_list_was_read() -> None:
    assert (
        socketio_subscription_succeeded(
            fetch_ok=True,
            manager_subscribed=True,
            device_count=0,
            subscribed_count=0,
        )
        is True
    )


def test_failed_read_does_not_count_as_an_empty_hub() -> None:
    """A 401 or network error also looks like an empty list. Keep retrying."""
    assert (
        socketio_subscription_succeeded(
            fetch_ok=False,
            manager_subscribed=True,
            device_count=0,
            subscribed_count=0,
        )
        is False
    )


def test_empty_hub_without_manager_subscription_stays_disconnected() -> None:
    assert (
        socketio_subscription_succeeded(
            fetch_ok=True,
            manager_subscribed=False,
            device_count=0,
            subscribed_count=0,
        )
        is False
    )


def test_devices_still_require_a_successful_subscribe() -> None:
    assert (
        socketio_subscription_succeeded(
            fetch_ok=True,
            manager_subscribed=True,
            device_count=2,
            subscribed_count=0,
        )
        is False
    )
    assert (
        socketio_subscription_succeeded(
            fetch_ok=True,
            manager_subscribed=False,
            device_count=2,
            subscribed_count=2,
        )
        is True
    )
