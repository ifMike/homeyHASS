"""The Homey integration."""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.components import persistent_notification
from homeassistant.helpers import selector
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import UpdateFailed
import voluptuous as vol

from .const import (
    CONF_HOST,
    CONF_DEVICE_FILTER,
    CONF_POLL_INTERVAL,
    CONF_RECOVERY_COOLDOWN,
    CONF_MIGRATE_FROM_LEGACY_ENTRY_ID,
    SERVICE_TEST_CAPABILITY_REPORT,
    SERVICE_SET_DEVICE_TEMPERATURE_UNIT,
    CONF_TEMPERATURE_UNIT_OVERRIDES,
    DOMAIN,
    UNIQUE_ID_PREFIX,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_RECOVERY_COOLDOWN,
)
from .capability_tracking import STORAGE_VERSION, storage_key
from .coordinator import (
    HomeyDataUpdateCoordinator,
    HomeyLogicUpdateCoordinator,
    HomeyScheduleUpdateCoordinator,
)
from .device_info import build_device_identifier, extract_device_id, extract_unique_id_primary
from .migration import async_run_legacy_migration, build_migration_success_message, get_legacy_config_entries
from .homey_api import HomeyAPI
from .schedules import schedule_permission_notice
from .multi_homey import migrated_unique_id, registry_uses_hub_prefix, should_use_multi_homey

_LOGGER = logging.getLogger(__name__)


def _active_homey_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return real Homey config entries, excluding ignored discoveries.

    HA's ``async_entries`` defaults to ``include_ignore=True``. Counting ignored
    entries as hubs falsely enables multi-hub unique_id prefixing.
    """
    return hass.config_entries.async_entries(DOMAIN, include_ignore=False)


def _known_homey_ids(hass: HomeAssistant, extra: list[str] | None = None) -> list[str]:
    """Hub id strings that may already appear in unique_id prefixes."""
    ids: list[str] = list(extra or [])
    for entry in _active_homey_entries(hass):
        stored = entry.data.get("homey_id")
        host = entry.data.get(CONF_HOST)
        if stored:
            ids.append(stored)
        if host:
            ids.append(host)
    return ids


def _registry_prefix_state(
    hass: HomeAssistant, extra_homey_ids: list[str] | None = None
) -> bool | None:
    """Read whether current Homey entities are already hub-prefixed."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    unique_ids = [
        entity.unique_id
        for entity in entity_registry.entities.values()
        if isinstance(entity.unique_id, str)
        and entity.unique_id.startswith(UNIQUE_ID_PREFIX)
    ]
    device_values = [
        identifier[1]
        for device in device_registry.devices.values()
        for identifier in device.identifiers
        if identifier[0] == DOMAIN and len(identifier) > 1
    ]
    return registry_uses_hub_prefix(
        unique_ids,
        homey_ids=_known_homey_ids(hass, extra_homey_ids),
        device_identifier_values=device_values,
    )


def _resolve_multi_homey(
    hass: HomeAssistant, extra_homey_ids: list[str] | None = None
) -> tuple[bool, bool | None]:
    """Return (use_prefix, registry_state) for hub-prefixed unique_ids."""
    active = _active_homey_entries(hass)
    sticky = any(entry.data.get("multi_homey_enabled") for entry in active)
    sticky = sticky or bool(hass.data.get(DOMAIN, {}).get("multi_homey_enabled"))
    registry_state = _registry_prefix_state(hass, extra_homey_ids)
    return (
        should_use_multi_homey(
            active_hub_count=len(active),
            sticky_enabled=sticky,
            registry_uses_hub_prefix=registry_state,
        ),
        registry_state,
    )

# Module loaded

def _check_installation_conflict() -> None:
    """Check for conflicting installation methods and warn if detected.
    
    This detects if there's a manual installation conflicting with the
    Marketplace, or vice versa, and logs a warning to help users troubleshoot.
    """
    try:
        # Get the path to this integration's directory
        integration_dir = Path(__file__).parent.resolve()

        # Marketplace stores installed repositories in .storage/marketplace.repositories.
        # Older Home Assistant installs may still have the HACS marker file.
        # Path structure: config/custom_components/homey_hass/__init__.py
        custom_components_dir = integration_dir.parent
        config_dir = custom_components_dir.parent
        marketplace_installed = (
            (config_dir / ".storage" / "marketplace.repositories").exists()
            or (config_dir / ".storage" / "hacs.repositories").exists()
            or (custom_components_dir / ".hacs.json").exists()
        )

        # Check for git directory in custom_components (indicates manual git clone of entire repo)
        # Path: config/custom_components/.git
        git_dir = custom_components_dir / ".git"
        manual_git = git_dir.exists()

        # Check for git directory in integration folder itself (another manual install pattern)
        integration_git = integration_dir / ".git"
        integration_has_git = integration_git.exists()

        if marketplace_installed and (manual_git or integration_has_git):
            _LOGGER.warning(
                "Installation conflict detected: You appear to have both a Marketplace install and a manual installation. "
                "This can cause update issues. Please remove the manual installation folder "
                "(%s) and restart Home Assistant, then update from Settings > Updates.",
                integration_dir
            )
        elif marketplace_installed:
            _LOGGER.debug(
                "Marketplace installation detected - updates should be managed from Settings > Updates"
            )
        elif manual_git or integration_has_git:
            _LOGGER.debug("Manual installation detected - updates should be done manually")
    except Exception as err:
        # Don't let installation check break the integration
        _LOGGER.debug("Could not check installation method: %s", err)

# Run check on module load
_check_installation_conflict()

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the Homey integration."""

    async def _notify_legacy_installation(_event) -> None:
        """Remind 1.x users who installed 2.x files but have not migrated yet."""
        if get_legacy_config_entries(hass) and not hass.config_entries.async_entries(DOMAIN):
            persistent_notification.async_create(
                hass,
                "You still have **Homey 1.x** configured and the new 2.x integration installed.\n\n"
                "**Settings → Devices & services → Add integration → Homey 2.x** → "
                "**Migrate from Homey 1.x**.\n\n"
                "Create a backup first. See the "
                "[migration guide](https://github.com/ifMike/homeyHASS#migrating-from-1x-to-2x).",
                title="Homey: 1.x → 2.x migration available",
                notification_id=f"{DOMAIN}_legacy_migration_available",
            )

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _notify_legacy_installation)
    return True


def filter_devices(devices: dict[str, dict[str, Any]], device_filter: list[str] | None) -> dict[str, dict[str, Any]]:
    """Filter devices based on device_filter configuration."""
    if device_filter:
        return {did: dev for did, dev in devices.items() if did in device_filter}
    return devices

PLATFORMS: list[Platform] = [
    Platform.LIGHT,
    Platform.SWITCH,
    Platform.COVER,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.FAN,
    Platform.LOCK,
    Platform.MEDIA_PLAYER,
    Platform.BUTTON,  # For Homey flows and device buttons
    Platform.NUMBER,
    Platform.SELECT,
    Platform.TEXT,
    Platform.SCENE,
    Platform.VACUUM,
]


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Handle removal of a device from the device registry.
    
    This allows users to manually delete devices from the Devices page.
    When a device is deleted, we remove it from the device_filter.
    """
    device_registry = dr.async_get(hass)
    
    # Find the device_id from the device entry identifiers
    device_id = None
    for identifier in device_entry.identifiers:
        extracted = extract_device_id(identifier)
        if extracted:
            device_id = extracted
            break
    
    if not device_id:
        _LOGGER.warning("Could not find device_id for device %s", device_entry.id)
        return False

    # Virtual devices are not Homey devices. Removing one must not rewrite the device filter.
    if device_id in {"flows", "logic", "schedules"}:
        _LOGGER.debug("Ignoring removal of virtual Homey device %s", device_id)
        return False
    
    # Get current device filter
    current_filter = config_entry.data.get(CONF_DEVICE_FILTER)
    
    # If device_filter is None, it means all devices are selected
    # In that case, we need to get all devices and create a filter excluding this one
    if current_filter is None:
        # Get all devices from coordinator or API
        if config_entry.entry_id in hass.data.get(DOMAIN, {}):
            coordinator = hass.data[DOMAIN][config_entry.entry_id].get("coordinator")
            api = hass.data[DOMAIN][config_entry.entry_id].get("api")
            
            # Try to get devices from coordinator first (most up-to-date)
            if coordinator and coordinator.data:
                all_device_ids = set(coordinator.data.keys())
            elif api:
                # Fallback to API if coordinator doesn't have data yet
                try:
                    devices = await api.get_devices()
                    all_device_ids = set(devices.keys())
                except Exception:
                    _LOGGER.warning("Could not fetch devices to update filter")
                    all_device_ids = set()
            else:
                all_device_ids = set()
            
            # Remove the device being deleted
            all_device_ids.discard(device_id)
            new_filter = list(all_device_ids) if all_device_ids else []
        else:
            # Integration not loaded - fetch devices from API directly
            try:
                api = HomeyAPI(
                    host=config_entry.data["host"],
                    token=config_entry.data["token"],
                    preferred_endpoint=config_entry.data.get("working_endpoint"),
                )
                await api.connect()
                devices = await api.get_devices()
                all_device_ids = set(devices.keys())
                all_device_ids.discard(device_id)
                new_filter = list(all_device_ids) if all_device_ids else []
                await api.disconnect()
            except Exception as err:
                _LOGGER.warning("Could not fetch devices to update filter: %s", err)
                # Can't determine all devices, create filter with just this device excluded
                # This will be corrected on next reload
                new_filter = []
    else:
        # Remove device_id from filter
        new_filter = [did for did in current_filter if did != device_id]
    
    # Update config entry with new filter
    new_data = {**config_entry.data}
    new_data[CONF_DEVICE_FILTER] = new_filter if new_filter else None
    
    hass.config_entries.async_update_entry(config_entry, data=new_data)
    
    _LOGGER.info("Removed device %s from device filter", device_id)
    
    # Return True to indicate we handled the removal
    # Home Assistant will then remove the device and entities
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Homey from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Initialize Homey API client
    api = HomeyAPI(
        host=entry.data["host"],
        token=entry.data["token"],
        preferred_endpoint=entry.data.get("working_endpoint"),  # Use endpoint that worked in config flow
    )

    try:
        await api.connect()
        # Authentication already validated in config flow, but verify we can get devices
        # If system endpoint fails, try devices endpoint as fallback
        auth_result = await api.authenticate()
        if not auth_result:
            _LOGGER.warning("System endpoint authentication failed, but continuing since config flow validated connection")
            # Try to get devices to verify connection works
            devices = await api.get_devices()
            if not devices:
                _LOGGER.error("Cannot access Homey API - no devices endpoint accessible")
                return False
    except Exception as err:
        _LOGGER.error("Failed to connect to Homey: %s", err, exc_info=True)
        return False

    # Fetch zones (rooms) for device organization
    zones = await api.get_zones()
    homey_id = api.homey_id or entry.data.get("host")
    if api.homey_id is None:
        _LOGGER.warning(
            "Homey ID not available yet; falling back to host for device scoping (%s). "
            "If this host changes later, devices may need rescoping.",
            entry.data.get("host"),
        )
        persistent_notification.async_create(
            hass,
            "Homey ID not available yet; using host for device scoping. "
            "Once Homey ID is available, devices will be rescoped automatically.",
            title="Homey: Pending device rescope",
            notification_id=f"{DOMAIN}_pending_rescope",
        )

    # Abort setup if another entry points to the same Homey - prevents duplicate entities
    for other_entry in _active_homey_entries(hass):
        if other_entry.entry_id == entry.entry_id:
            continue
        other_homey_id = other_entry.data.get("homey_id") or other_entry.data.get(CONF_HOST)
        if other_homey_id == homey_id:
            _LOGGER.error(
                "Cannot set up Homey: entry %s already targets the same hub (%s). "
                "Remove the duplicate from Settings → Devices & Services.",
                other_entry.entry_id,
                homey_id,
            )
            persistent_notification.async_create(
                hass,
                f"Homey integration cannot load: you have two entries for the same hub. "
                f"Go to Settings → Devices & Services → Homey and remove the duplicate entry.",
                title="Homey: Remove duplicate hub entry",
                notification_id=f"{DOMAIN}_duplicate_hub_{entry.entry_id}",
            )
            await api.disconnect()
            return False
        if other_entry.data.get(CONF_HOST) == entry.data.get(CONF_HOST):
            _LOGGER.error(
                "Cannot set up Homey: entry %s uses the same host (%s). "
                "Remove the duplicate from Settings → Devices & Services.",
                other_entry.entry_id,
                entry.data.get(CONF_HOST),
            )
            persistent_notification.async_create(
                hass,
                f"Homey integration cannot load: you have two entries for the same host. "
                f"Go to Settings → Devices & Services → Homey and remove the duplicate entry.",
                title="Homey: Remove duplicate hub entry",
                notification_id=f"{DOMAIN}_duplicate_host_{entry.entry_id}",
            )
            await api.disconnect()
            return False

    # Prefix unique_ids only for 2+ real hubs, or when existing entities are
    # already prefixed. Never flip a working install to the other scheme.
    entries = _active_homey_entries(hass)
    multi_hub, registry_prefixed = _resolve_multi_homey(hass, [homey_id] if homey_id else None)
    preserve_existing_prefixes = registry_prefixed is True and len(entries) <= 1

    if multi_hub:
        hass.data[DOMAIN]["multi_homey_enabled"] = True
        migration_already_done = any(e.data.get("multi_homey_enabled") for e in entries)
        if preserve_existing_prefixes:
            # 2.1.2 may have prefixed IDs because ignored discoveries counted as
            # hubs, without storing multi_homey_enabled. Keep those IDs. Do not
            # rewrite them and do not announce a new multi-hub migration.
            if not entry.data.get("multi_homey_enabled"):
                hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, "homey_id": homey_id, "multi_homey_enabled": True},
                )
        elif not migration_already_done:
            await _async_enable_multi_homey(hass, skip_reload_entry_id=entry.entry_id)
        else:
            # Repair unique_ids if an older version enabled multi-hub without migrating them.
            # Use the resolved API Homey ID (not host fallback) so prefixes match entity creation.
            for existing in entries:
                existing_data = hass.data.get(DOMAIN, {}).get(existing.entry_id, {})
                existing_homey_id = (
                    existing_data.get("homey_id")
                    or existing.data.get("homey_id")
                    or existing.data.get(CONF_HOST)
                )
                # For the entry currently setting up, prefer the freshly resolved ID.
                if existing.entry_id == entry.entry_id:
                    existing_homey_id = homey_id
                if existing_homey_id:
                    await _async_migrate_entity_unique_ids_for_multi_homey(
                        hass, existing, existing_homey_id
                    )

    # Create coordinator (pass zones so it can update device registry)
    poll_interval = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
    recovery_cooldown = entry.options.get(CONF_RECOVERY_COOLDOWN, DEFAULT_RECOVERY_COOLDOWN)
    coordinator = HomeyDataUpdateCoordinator(
        hass,
        api,
        zones,
        update_interval=timedelta(seconds=poll_interval),
        recovery_cooldown=recovery_cooldown,
        homey_id=homey_id,
        multi_homey=hass.data[DOMAIN].get("multi_homey_enabled", False),
        config_entry=entry,
    )
    await coordinator.async_config_entry_first_refresh()

    # Create logic variables coordinator (non-fatal if unavailable or permissions missing)
    logic_coordinator = HomeyLogicUpdateCoordinator(
        hass,
        api,
        update_interval=timedelta(seconds=poll_interval),
    )
    try:
        await logic_coordinator.async_config_entry_first_refresh()
    except UpdateFailed as err:
        _LOGGER.debug("Logic variables unavailable during setup: %s", err)

    # Schedules are optional. Older firmware and missing permissions must not
    # stop device setup.
    schedule_coordinator = HomeyScheduleUpdateCoordinator(
        hass,
        api,
        update_interval=timedelta(seconds=poll_interval),
    )
    try:
        await schedule_coordinator.async_config_entry_first_refresh()
    except UpdateFailed as err:
        _LOGGER.debug("Schedules unavailable during setup: %s", err)

    schedule_notice_id = f"{DOMAIN}_schedule_permission_{entry.entry_id}"
    if api.schedules_permission_missing:
        notice_title, notice_message = schedule_permission_notice()
        persistent_notification.async_create(
            hass,
            notice_message,
            title=notice_title,
            notification_id=schedule_notice_id,
        )
    else:
        persistent_notification.async_dismiss(hass, schedule_notice_id)

    # Persist resolved homey_id for future migrations
    if entry.data.get("homey_id") != homey_id:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "homey_id": homey_id}
        )

    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "coordinator": coordinator,
        "logic_coordinator": logic_coordinator,
        "schedule_coordinator": schedule_coordinator,
        "zones": coordinator.zones,  # Use zones from coordinator (will be updated periodically)
        "homey_id": api.homey_id or entry.data.get("host"),
        "multi_homey": hass.data[DOMAIN].get("multi_homey_enabled", False),
    }

    # Register service to trigger test capability report (once per hass)
    if not hass.data[DOMAIN].get("services_registered"):
        async def async_test_capability_report(call) -> None:
            """Create a test notification for capability reporting."""
            entry_id = call.data.get("entry_id")
            entry_data = None

            if entry_id:
                entry_data = hass.data[DOMAIN].get(entry_id)
            else:
                # Use the first available entry
                if hass.data[DOMAIN]:
                    for data_key, data_value in hass.data[DOMAIN].items():
                        if isinstance(data_value, dict) and "coordinator" in data_value:
                            entry_data = data_value
                            break

            if not entry_data:
                _LOGGER.error("No Homey entry available to run test capability report")
                return

            coordinator_instance = entry_data.get("coordinator")
            if not coordinator_instance:
                _LOGGER.error("Homey coordinator not available for test capability report")
                return

            coordinator_instance.async_create_test_capability_notification()

        hass.services.async_register(
            DOMAIN,
            SERVICE_TEST_CAPABILITY_REPORT,
            async_test_capability_report,
            schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        )

        async def async_rename_entities_to_titles(call) -> None:
            """Rename Homey entity display names to capability titles."""
            entry_id = call.data.get("entry_id")
            entry_data = None

            if entry_id:
                entry_data = hass.data[DOMAIN].get(entry_id)
            else:
                # Use the first available entry
                if hass.data[DOMAIN]:
                    for data_key, data_value in hass.data[DOMAIN].items():
                        if isinstance(data_value, dict) and "coordinator" in data_value:
                            entry_data = data_value
                            entry_id = data_key
                            break

            if not entry_data or not entry_id:
                _LOGGER.error("No Homey entry available to rename entities")
                return

            coordinator_instance = entry_data.get("coordinator")
            if not coordinator_instance:
                _LOGGER.error("Homey coordinator not available for renaming entities")
                return

            devices = coordinator_instance.data or {}
            entity_registry = er.async_get(hass)
            device_registry = dr.async_get(hass)
            homey_id = entry_data.get("homey_id")
            multi_homey = entry_data.get("multi_homey", False)

            updated = 0
            for entity_entry in entity_registry.entities.values():
                if entity_entry.platform != DOMAIN:
                    continue
                if entity_entry.config_entry_id != entry_id:
                    continue
                if not entity_entry.unique_id or not entity_entry.device_id:
                    continue

                device_entry = device_registry.async_get(entity_entry.device_id)
                if not device_entry:
                    continue

                device_id = None
                for identifier in device_entry.identifiers:
                    device_id = extract_device_id(identifier)
                    if device_id:
                        break

                if not device_id:
                    continue

                device = devices.get(device_id)
                if not device:
                    continue

                prefix = (
                    f"{UNIQUE_ID_PREFIX}{homey_id}_{device_id}_"
                    if (multi_homey and homey_id)
                    else f"{UNIQUE_ID_PREFIX}{device_id}_"
                )
                if not entity_entry.unique_id.startswith(prefix):
                    continue

                capability_id = entity_entry.unique_id[len(prefix):]
                if capability_id == "onoff":
                    continue

                capability_data = device.get("capabilitiesObj", {}).get(capability_id, {})
                title = capability_data.get("title")
                if not title:
                    continue

                new_name = f"{device.get('name', 'Unknown')} {title}"
                if entity_entry.name == new_name or entity_entry.original_name == new_name:
                    continue

                entity_registry.async_update_entity(entity_entry.entity_id, name=new_name)
                updated += 1

            _LOGGER.info("Renamed %d Homey entities to capability titles", updated)

        hass.services.async_register(
            DOMAIN,
            "rename_entities_to_titles",
            async_rename_entities_to_titles,
            schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        )

        async def async_set_device_temperature_unit(call) -> None:
            """Override temperature unit for a device (Homey metadata wrong/missing)."""
            device_id = call.data["device_id"]
            unit = call.data["unit"]
            entry_id = call.data.get("entry_id")
            target_entry = None

            if entry_id:
                target_entry = hass.config_entries.async_get_entry(entry_id)
            else:
                active_entries = _active_homey_entries(hass)
                for candidate in active_entries:
                    overrides = candidate.options.get(
                        CONF_TEMPERATURE_UNIT_OVERRIDES, {}
                    )
                    if device_id in overrides or target_entry is None:
                        target_entry = candidate
                if len(active_entries) == 1:
                    target_entry = active_entries[0]

            if not target_entry:
                _LOGGER.error(
                    "No Homey config entry found for temperature unit override"
                )
                return

            overrides = dict(
                target_entry.options.get(CONF_TEMPERATURE_UNIT_OVERRIDES, {})
            )
            if str(unit).strip().lower() in ("auto", "automatic", "homey"):
                overrides.pop(device_id, None)
            else:
                overrides[device_id] = str(unit).strip().lower()

            hass.config_entries.async_update_entry(
                target_entry,
                options={
                    **target_entry.options,
                    CONF_TEMPERATURE_UNIT_OVERRIDES: overrides,
                },
            )
            await hass.config_entries.async_reload(target_entry.entry_id)
            _LOGGER.info(
                "Updated temperature unit override for device %s to %s",
                device_id,
                unit,
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_DEVICE_TEMPERATURE_UNIT,
            async_set_device_temperature_unit,
            schema=vol.Schema(
                {
                    vol.Required("device_id"): cv.string,
                    vol.Required("unit"): cv.string,
                    vol.Optional("entry_id"): cv.string,
                }
            ),
        )
        hass.data[DOMAIN]["services_registered"] = True

    # Forward the setup to the platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if entry.data.get(CONF_MIGRATE_FROM_LEGACY_ENTRY_ID):
        migration_result = await async_run_legacy_migration(hass, entry)
        persistent_notification.async_create(
            hass,
            build_migration_success_message(migration_result),
            title="Homey: Migration complete",
            notification_id=f"{DOMAIN}_migration_complete_{entry.entry_id}",
        )

    # Refresh zones and assign areas to devices based on Homey zones (after entities are created)
    coordinator.zones = await api.get_zones() or {}
    await coordinator._assign_areas_to_devices()
    
    # Remove devices that are no longer in device_filter
    await coordinator._remove_unselected_devices(entry)

    # Register service to trigger flows
    async def async_trigger_flow(call) -> None:
        """Service to trigger a Homey flow."""
        # Get API from the entry data
        entry_data = hass.data[DOMAIN].get(entry.entry_id)
        if not entry_data or "api" not in entry_data:
            _LOGGER.error("Homey API not available")
            return
        
        api_instance = entry_data["api"]
        flow_id = call.data.get("flow_id")
        flow_name = call.data.get("flow_name")
        entity_id = call.data.get("entity_id")
        
        # If entity_id provided, extract flow_id from the entity
        if entity_id:
            # Handle both full entity_id (e.g., "button.sova") and just the entity name
            entity_id_str = str(entity_id)
            if not entity_id_str.startswith("button."):
                entity_id_str = f"button.{entity_id_str}"
            
            entity_registry = dr.async_get(hass)
            entity = entity_registry.async_get(entity_id_str)
            if entity and entity.platform == DOMAIN and entity.unique_id:
                flow_id = extract_unique_id_primary(
                    entity.unique_id,
                    "flow",
                    homey_id=entry_data.get("homey_id"),
                    multi_homey=entry_data.get("multi_homey", False),
                )
                if flow_id:
                    _LOGGER.debug("Extracted flow_id %s from entity %s", flow_id, entity_id_str)
            else:
                # If entity not found, try to use entity_id as flow_name
                _LOGGER.debug("Entity %s not found in registry, trying as flow_name", entity_id_str)
                flow_name = entity_id_str.replace("button.", "").strip()
        
        if not flow_id and not flow_name:
            # Provide helpful error message with what was actually provided
            provided_data = {k: v for k, v in call.data.items() if v is not None and v != ""}
            _LOGGER.error(
                "homey_hass.trigger_flow service called without required parameters. "
                "Either 'entity_id', 'flow_id', or 'flow_name' must be provided. "
                "Provided data: %s. "
                "Example: service: homey_hass.trigger_flow, data: {entity_id: 'button.sova'} or {flow_name: 'Sova'}",
                provided_data
            )
            return
        
        # If flow_name provided, find flow_id
        if flow_name and not flow_id:
            flows = await api_instance.get_flows()
            flow_name_normalized = flow_name.strip().lower()
            available_flow_names = []
            
            for fid, flow in flows.items():
                flow_display_name = flow.get("name", "Unknown")
                available_flow_names.append(flow_display_name)
                
                # Try exact match first
                if flow_display_name == flow_name:
                    flow_id = fid
                    break
                
                # Try case-insensitive match
                if flow_display_name.strip().lower() == flow_name_normalized:
                    flow_id = fid
                    break
            
            if not flow_id:
                _LOGGER.error("Flow not found: '%s'. Available flows: %s", flow_name, ", ".join(available_flow_names[:10]))
                return
        
        success = await api_instance.trigger_flow(flow_id)
        if success:
            _LOGGER.info("Triggered Homey flow: %s", flow_id)
        else:
            _LOGGER.error("Failed to trigger Homey flow: %s", flow_id)

    # Register service with schema that includes entity selector for flow buttons
    # The EntitySelector will show a dropdown of available Homey flow button entities
    # Note: In button card UI, you may need to manually enter entity_id if dropdown doesn't appear
    # Format: button.<flow_name> (e.g., button.sova)
    
    hass.services.async_register(
        DOMAIN,
        "trigger_flow",
        async_trigger_flow,
        schema=vol.Schema({
            vol.Optional("entity_id"): vol.Any(
                selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="button",
                        integration=DOMAIN,
                        multiple=False,
                    )
                ),
                vol.Coerce(str),  # Allow string input as fallback
            ),
            vol.Optional("flow_id"): selector.TextSelector(
                selector.TextSelectorConfig(type="text")
            ),
            vol.Optional("flow_name"): selector.TextSelector(
                selector.TextSelectorConfig(type="text")
            ),
        }),
    )

    # Register service to enable flows
    async def async_enable_flow(call) -> None:
        """Service to enable a Homey flow."""
        entry_data = hass.data[DOMAIN].get(entry.entry_id)
        if not entry_data or "api" not in entry_data:
            _LOGGER.error("Homey API not available")
            return
        
        api_instance = entry_data["api"]
        flow_id = call.data.get("flow_id")
        flow_name = call.data.get("flow_name")
        
        if not flow_id and not flow_name:
            _LOGGER.error("Either flow_id or flow_name must be provided")
            return
        
        # If flow_name provided, find flow_id
        if flow_name and not flow_id:
            flows = await api_instance.get_flows()
            flow_name_normalized = flow_name.strip().lower()
            
            for fid, flow in flows.items():
                flow_display_name = flow.get("name", "Unknown")
                if flow_display_name == flow_name or flow_display_name.strip().lower() == flow_name_normalized:
                    flow_id = fid
                    break
            
            if not flow_id:
                _LOGGER.error("Flow not found: '%s'", flow_name)
                return
        
        success = await api_instance.enable_flow(flow_id)
        if success:
            _LOGGER.info("Enabled Homey flow: %s", flow_id)
        else:
            _LOGGER.error("Failed to enable Homey flow: %s", flow_id)

    # Register service to disable flows
    async def async_disable_flow(call) -> None:
        """Service to disable a Homey flow."""
        entry_data = hass.data[DOMAIN].get(entry.entry_id)
        if not entry_data or "api" not in entry_data:
            _LOGGER.error("Homey API not available")
            return
        
        api_instance = entry_data["api"]
        flow_id = call.data.get("flow_id")
        flow_name = call.data.get("flow_name")
        
        if not flow_id and not flow_name:
            _LOGGER.error("Either flow_id or flow_name must be provided")
            return
        
        # If flow_name provided, find flow_id
        if flow_name and not flow_id:
            flows = await api_instance.get_flows()
            flow_name_normalized = flow_name.strip().lower()
            
            for fid, flow in flows.items():
                flow_display_name = flow.get("name", "Unknown")
                if flow_display_name == flow_name or flow_display_name.strip().lower() == flow_name_normalized:
                    flow_id = fid
                    break
            
            if not flow_id:
                _LOGGER.error("Flow not found: '%s'", flow_name)
                return
        
        success = await api_instance.disable_flow(flow_id)
        if success:
            _LOGGER.info("Disabled Homey flow: %s", flow_id)
        else:
            _LOGGER.error("Failed to disable Homey flow: %s", flow_id)

    hass.services.async_register(DOMAIN, "enable_flow", async_enable_flow)
    hass.services.async_register(DOMAIN, "disable_flow", async_disable_flow)

    return True


async def _async_migrate_entity_unique_ids_for_multi_homey(
    hass: HomeAssistant, entry: ConfigEntry, homey_id: str
) -> tuple[int, int]:
    """Prefix entity unique_ids with homey_id when enabling multi-hub mode.

    Only rewrites ``homey_hass_{device}_{suffix}`` → ``homey_hass_{homey_id}_{device}_{suffix}``.
    Skips entities already scoped and skips on conflict so we never delete or
    overwrite an existing live unique_id (safe for already-broken installs).

    Returns ``(updated_count, conflict_count)``.
    """
    entity_registry = er.async_get(hass)
    updated = 0
    conflicts = 0
    conflict_entity_ids: list[str] = []

    for entity_entry in list(entity_registry.entities.values()):
        config_entry_id = getattr(entity_entry, "config_entry_id", None)
        if config_entry_id != entry.entry_id:
            continue
        new_unique_id = migrated_unique_id(entity_entry.unique_id or "", homey_id)
        if new_unique_id is None:
            continue
        conflict = any(
            ent.unique_id == new_unique_id for ent in entity_registry.entities.values()
        )
        if conflict:
            conflicts += 1
            conflict_entity_ids.append(entity_entry.entity_id)
            _LOGGER.debug(
                "Skipping unique_id migration for %s due to conflict with existing %s",
                entity_entry.entity_id,
                new_unique_id,
            )
            continue

        entity_registry.async_update_entity(
            entity_entry.entity_id, new_unique_id=new_unique_id
        )
        updated += 1

    if conflicts:
        # Log once per config entry per HA session — repair re-runs on every setup.
        hass.data.setdefault(DOMAIN, {})
        logged = hass.data[DOMAIN].setdefault("unique_id_conflict_logged", set())
        if entry.entry_id not in logged:
            logged.add(entry.entry_id)
            sample = ", ".join(conflict_entity_ids[:5])
            more = f" (+{conflicts - 5} more)" if conflicts > 5 else ""
            _LOGGER.warning(
                "Multi-hub unique_id migration skipped %d conflicting entities for "
                "entry %s (already have both old and new IDs). Remove disabled/"
                "unavailable orphans in Settings → Devices & Services → Entities. "
                "Examples: %s%s",
                conflicts,
                entry.entry_id,
                sample,
                more,
            )

    if updated or conflicts:
        _LOGGER.info(
            "Multi-hub unique_id migration for entry %s: updated=%d conflicts=%d",
            entry.entry_id,
            updated,
            conflicts,
        )
    return updated, conflicts


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old device identifiers.

    Unique ID hub-prefixing is intentionally NOT done here. On modern Home
    Assistant, ``entry.version`` cannot be assigned directly, and this hook
    also runs before we have a confirmed API Homey ID. Unique IDs are migrated
    during setup when multi-hub mode is actually active (see
    ``_async_enable_multi_homey`` / setup repair path).
    """
    if entry.version >= 3:
        return True

    # Device ID migration only when multi-homey is actively in use.
    # Ignored discoveries must not count; existing unique_ids must not flip.
    multi_homey_enabled, _registry_state = _resolve_multi_homey(hass)
    homey_id = entry.data.get("homey_id") or entry.data.get(CONF_HOST)
    if not homey_id:
        _LOGGER.debug("Skipping migration: missing homey_id")
        hass.config_entries.async_update_entry(entry, version=3)
        return True

    _LOGGER.info("Migrating Homey config entry from version %s", entry.version)

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    # Update entry data with resolved homey_id for future lookups
    new_data = dict(entry.data)
    if new_data.get("homey_id") != homey_id:
        new_data["homey_id"] = homey_id

    # Reattach entities for this entry to a Homey-scoped device entry
    if multi_homey_enabled:
        for entity_entry in entity_registry.entities.values():
            config_entry_id = getattr(entity_entry, "config_entry_id", None)
            if config_entry_id != entry.entry_id:
                continue

            if not entity_entry.device_id:
                continue

            device_entry = device_registry.async_get(entity_entry.device_id)
            if not device_entry:
                continue

            # Find the legacy device_id for this integration
            legacy_device_id = None
            already_scoped = False
            for identifier in device_entry.identifiers:
                if identifier[0] != DOMAIN:
                    continue
                legacy_device_id = extract_device_id(identifier)
                if legacy_device_id and ":" in identifier[1]:
                    already_scoped = True
                    break

            if not legacy_device_id or already_scoped:
                continue

            target_identifier = build_device_identifier(homey_id, legacy_device_id, True)
            target_device = device_registry.async_get_device(
                identifiers={target_identifier}, connections=set()
            )
            if not target_device:
                target_device = device_registry.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    identifiers={target_identifier},
                    manufacturer=device_entry.manufacturer,
                    model=device_entry.model,
                    name=device_entry.name,
                    suggested_area=device_entry.suggested_area,
                )

            entity_registry.async_update_entity(
                entity_entry.entity_id, device_id=target_device.id
            )

    # Clean up legacy device entries with unscoped identifiers
    if multi_homey_enabled:
        legacy_devices = []
        for device_entry in device_registry.devices.values():
            for identifier in device_entry.identifiers:
                if identifier[0] != DOMAIN:
                    continue
                if ":" in identifier[1]:
                    continue
                legacy_devices.append(device_entry)
                break

        for device_entry in legacy_devices:
            # Only remove if no entities are still attached
            has_entities = any(
                ent.device_id == device_entry.id
                for ent in entity_registry.entities.values()
            )
            if not has_entities:
                device_registry.async_remove_device(device_entry.id)

    # Home Assistant 2024.11+ rejects direct assignment to entry.version.
    hass.config_entries.async_update_entry(entry, data=new_data, version=3)
    _LOGGER.info("Homey config entry migration complete")
    return True


async def _async_rescope_devices(
    hass: HomeAssistant, entry: ConfigEntry, new_homey_id: str
) -> None:
    """Rescope devices when Homey ID becomes available or multi-homey is enabled."""
    _LOGGER.info("Rescoping Homey devices to %s", new_homey_id)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    # First, reattach entities for this entry
    for entity_entry in entity_registry.entities.values():
        config_entry_id = getattr(entity_entry, "config_entry_id", None)
        if config_entry_id != entry.entry_id:
            continue
        if not entity_entry.device_id:
            continue

        device_entry = device_registry.async_get(entity_entry.device_id)
        if not device_entry:
            continue

        legacy_device_id = None
        already_scoped = False
        for identifier in device_entry.identifiers:
            if identifier[0] != DOMAIN:
                continue
            value = identifier[1]
            legacy_device_id = extract_device_id(identifier)
            if value.startswith(f"{new_homey_id}:"):
                already_scoped = True
                break

        if not legacy_device_id or already_scoped:
            continue

        target_identifier = build_device_identifier(new_homey_id, legacy_device_id, True)
        target_device = device_registry.async_get_device(
            identifiers={target_identifier}, connections=set()
        )
        if not target_device:
            target_device = device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={target_identifier},
                manufacturer=device_entry.manufacturer,
                model=device_entry.model,
                name=device_entry.name,
                suggested_area=device_entry.suggested_area,
            )

        entity_registry.async_update_entity(
            entity_entry.entity_id, device_id=target_device.id
        )

    # Then, handle entities without config_entry_id but tied to our legacy devices
    for device_entry in device_registry.devices.values():
        legacy_device_id = None
        already_scoped = False
        for identifier in device_entry.identifiers:
            if identifier[0] != DOMAIN:
                continue
            legacy_device_id = extract_device_id(identifier)
            if ":" in identifier[1]:
                already_scoped = True
            break

        if not legacy_device_id or already_scoped:
            continue

        # Reattach all entities from this legacy device to the scoped device
        target_identifier = build_device_identifier(new_homey_id, legacy_device_id, True)
        target_device = device_registry.async_get_device(
            identifiers={target_identifier}, connections=set()
        )
        if not target_device:
            target_device = device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={target_identifier},
                manufacturer=device_entry.manufacturer,
                model=device_entry.model,
                name=device_entry.name,
                suggested_area=device_entry.suggested_area,
            )

        for entity_entry in entity_registry.entities.values():
            if entity_entry.device_id == device_entry.id:
                entity_registry.async_update_entity(
                    entity_entry.entity_id, device_id=target_device.id
                )

    _LOGGER.info("Rescoping Homey devices complete")


async def _async_enable_multi_homey(
    hass: HomeAssistant, *, skip_reload_entry_id: str | None = None
) -> None:
    """Enable multi-homey mode, rescope devices, and migrate entity unique_ids."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["multi_homey_enabled"] = True

    persistent_notification.async_create(
        hass,
        "Multiple Homey hubs detected. Migrating device registry identifiers "
        "and entity unique IDs to prevent collisions. This may create new devices once.",
        title="Homey: Multi-hub migration",
        notification_id=f"{DOMAIN}_multi_homey_migration",
    )

    total_updated = 0
    total_conflicts = 0
    for entry in _active_homey_entries(hass):
        if entry.domain != DOMAIN:
            continue
        homey_id = entry.data.get("homey_id") or entry.data.get(CONF_HOST)
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, "homey_id": homey_id, "multi_homey_enabled": True},
        )
        await _async_rescope_devices(hass, entry, homey_id)
        updated, conflicts = await _async_migrate_entity_unique_ids_for_multi_homey(
            hass, entry, homey_id
        )
        total_updated += updated
        total_conflicts += conflicts

    # Remove legacy unscoped devices only if no entities remain
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    for device_entry in list(device_registry.devices.values()):
        for identifier in device_entry.identifiers:
            if identifier[0] != DOMAIN:
                continue
            if ":" in identifier[1]:
                continue
            has_entities = any(
                ent.device_id == device_entry.id
                for ent in entity_registry.entities.values()
            )
            if not has_entities:
                device_registry.async_remove_device(device_entry.id)
            break

    # Reload already-loaded hubs so in-memory entities pick up multi_homey unique_ids.
    # Skip the entry currently being set up (it will continue with multi_homey=True).
    from homeassistant.config_entries import ConfigEntryState

    for entry in _active_homey_entries(hass):
        if entry.entry_id == skip_reload_entry_id:
            continue
        if entry.state == ConfigEntryState.LOADED:
            hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))

    if total_conflicts:
        done_message = (
            f"Multi-hub migration completed (updated {total_updated} unique IDs). "
            f"{total_conflicts} entities already had both old and new unique IDs — "
            "remove the disabled/unavailable orphans in Settings → Devices & Services → "
            "Entities (filter Disabled or Unavailable). Do not delete the live ones."
        )
    else:
        done_message = (
            f"Multi-hub migration completed (updated {total_updated} unique IDs). "
            "If you see duplicate devices, remove the old ones."
        )

    persistent_notification.async_create(
        hass,
        done_message,
        title="Homey: Multi-hub migration complete",
        notification_id=f"{DOMAIN}_multi_homey_migration_done",
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        if data and "api" in data:
            await data["api"].disconnect()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the persisted capability baseline of a deleted config entry."""
    await Store(hass, STORAGE_VERSION, storage_key(DOMAIN, entry.entry_id)).async_remove()
