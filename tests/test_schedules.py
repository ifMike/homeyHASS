"""Homey Schedule parsing and wiring that must not disturb existing entities."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PKG = _ROOT / "custom_components" / "homey_hass"


def _load_schedules():
    path = _PKG / "schedules.py"
    spec = importlib.util.spec_from_file_location("schedules_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_schedules = _load_schedules()
normalize_schedules = _schedules.normalize_schedules
schedule_is_enabled = _schedules.schedule_is_enabled
schedule_display_name = _schedules.schedule_display_name


def test_normalize_id_map() -> None:
    payload = {
        "abc": {"id": "abc", "name": "Kitchen", "enabled": True},
        "def": {"name": "Heating", "enabled": False},
    }
    schedules = normalize_schedules(payload)
    assert set(schedules) == {"abc", "def"}
    assert schedules["abc"]["name"] == "Kitchen"


def test_normalize_list_skips_items_without_id() -> None:
    payload = [
        {"id": "abc", "name": "Kitchen", "enabled": True},
        {"name": "No id"},
        "skip",
    ]
    schedules = normalize_schedules(payload)
    assert list(schedules) == ["abc"]


def test_normalize_unexpected_payload_is_empty() -> None:
    assert normalize_schedules(None) == {}
    assert normalize_schedules("nope") == {}
    assert normalize_schedules({"result": []}) == {}


def test_normalize_single_schedule_object_does_not_invent_switches() -> None:
    payload = {
        "id": "abc",
        "name": "Kitchen",
        "enabled": True,
        "target": {"type": "device", "classGroup": "light"},
        "events": [],
    }
    schedules = normalize_schedules(payload)
    assert "target" not in schedules
    assert schedules["abc"]["name"] == "Kitchen"


def test_enabled_and_name() -> None:
    assert schedule_is_enabled({"enabled": True}) is True
    assert schedule_is_enabled({"enabled": False}) is False
    assert schedule_is_enabled({}) is False
    assert schedule_display_name({"name": "  Evening  "}) == "Evening"
    assert schedule_display_name({}) == "Schedule"


def test_schedule_device_is_kept_when_device_filter_is_set() -> None:
    text = (_PKG / "coordinator.py").read_text(encoding="utf-8")
    assert 'virtual_devices = {"flows", "logic", "schedules"}' in text


def test_schedule_switches_are_created_from_the_switch_platform() -> None:
    text = (_PKG / "switch.py").read_text(encoding="utf-8")
    assert "HomeyScheduleSwitch" in text
    assert '"schedule"' in text
    assert "set_schedule_enabled" in text


def test_docs_require_a_new_full_access_api_key() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    info = (_ROOT / "info.md").read_text(encoding="utf-8")
    strings = (_PKG / "strings.json").read_text(encoding="utf-8")
    translations = (_PKG / "translations" / "en.json").read_text(encoding="utf-8")
    supported = (_ROOT / "SUPPORTED_DEVICES.md").read_text(encoding="utf-8")
    for text in (readme, info, strings, translations, supported):
        assert "full access" in text
    for text in (readme, info, supported):
        assert "homey.schedule.readonly" in text
        assert "homey.schedule" in text
    for text in (strings, translations):
        assert "Schedule switches" in text
    for text in (readme, info):
        assert "Configure" in text
        assert "Do not remove" in text


def test_virtual_schedule_device_does_not_rewrite_the_device_filter() -> None:
    text = (_PKG / "__init__.py").read_text(encoding="utf-8")
    assert 'if device_id in {"flows", "logic", "schedules"}:' in text


def test_options_checks_a_new_api_key_before_replacing_the_old_one() -> None:
    text = (_PKG / "config_flow.py").read_text(encoding="utf-8")
    assert "resolve_api_key_update(" in text
    assert "await _async_validate_host_token(" in text
    assert "if not accepted or not valid:" in text
