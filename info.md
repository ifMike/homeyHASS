## What's New in 2.1.7

### Fixed
- **Setup crash when another entity has a numeric ID**: Homey checks every entity ID at startup. If some other integration stored a number instead of text, Homey crashed before it could load. Those IDs are now skipped.
- **Error every minute when the Homey has no devices (#43)**: A new hub with an empty device list was treated as a failed Socket.IO subscription, so Home Assistant logged an error and retried every minute. An empty list from Homey is now a normal connection. A failed read, including a bad API key, still stays disconnected and keeps retrying.
- **Roborock vacuum capabilities reported as unknown (#42)**: Start, pause, dock, suction, locate, spot clean, and the related switches, sensor, and dropdowns were already created. Their names were still reported as new capabilities. They are recognized now, so this no longer opens an issue. Existing entities stay as they are.

### Permissions

Unchanged. Homey API key with **Local API** access — typically:

- `homey.device.readonly` — discover and read device states
- `homey.device.control` — control devices
- `homey.system.readonly` — Socket.IO real-time updates (recommended)
- Optional: flows, moods, logic variables (see [README](https://github.com/ifMike/homeyHASS/blob/main/README.md))

---

Update via HACS (or [Releases](https://github.com/ifMike/homeyHASS/releases)), then restart Home Assistant.

Full history: [CHANGELOG](https://github.com/ifMike/homeyHASS/blob/main/CHANGELOG.md).
