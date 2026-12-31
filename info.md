## What's New in 2.2.0

### Added
- **Homey Schedules**: Each Schedule appears as a switch under **Homey Schedules**. Turn it on or off from Home Assistant. Create and edit the weekly events in the Homey app. Needs Homey firmware 13.6.0 or later.

### Changed
- **Marketplace**: Install and update from **Settings** → **Marketplace** and **Settings** → **Updates**. HACS is no longer required on Home Assistant 2026.11 or later.
- **API key**: Grant full access to all permissions when you create the key. Homey cannot add permissions to an existing key.

### Fixed
- Light control works on Home Assistant 2026.12, where the old light attribute imports are deprecated.
- Removing the Flows, Logic, or Schedules device no longer changes which Homey devices are imported.

### Update the API key

You can keep the current key. Devices keep working after this update. If you skip the API key update, Home Assistant shows a notice that Schedule switches need a new key.

If Schedule switches do not appear:
1. In Homey, create a **new** API key with **full access to all permissions**
2. In Home Assistant, open **Settings** → **Devices & services** → **Homey** → **Configure** → **Connection & Polling**
3. Paste the new key. Leave the field blank to keep the current key
4. Save

Do not remove the Homey integration. If the new key is wrong, the old key stays in use.

Schedule permissions: `homey.schedule.readonly` and `homey.schedule`.

---

Update from **Settings** → **Updates**, then restart Home Assistant. You can also install from [Releases](https://github.com/ifMike/homeyHASS/releases).

Full history: [CHANGELOG](https://github.com/ifMike/homeyHASS/blob/main/CHANGELOG.md).
