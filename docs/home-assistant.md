# Home Assistant integration

PodleIlluminate shows up in Home Assistant as lights (everything, and each kind of LED), a profile select, a state sensor, and a script that switches any single light.
Home Assistant talks to the control site's HTTP API over the LAN; nothing runs inside Home Assistant beyond the package YAML in `integrations/home-assistant/podle_illuminate.yaml`.
The companion profile for the Tuya "Pink Atmosphere" lamp script is `profiles/pink-nebula.toml`.

The package names no profile and no device.
The select's options are the PC's `profiles/*.toml`, and the lights come from its `devices.toml`, both read from `GET /api/state`, so adding a profile or a device on the PC needs no edit in Home Assistant.

## On the Windows PC

Run the shortcut bound to the LAN instead of only this PC:

```powershell
.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser
```

That one command takes the lights over from L-Connect and serves them (Cyberpunk unless `-Name` picks another profile), so there is never a second `illuminate serve` competing for the dongle.
`-NoBrowser` keeps it from opening a browser window on the PC, which an unattended Home Assistant machine does not want.
`illuminate serve` - the control site and its HTTP API - runs unelevated in the window you started, whatever `-Host` you pass, so an unauthenticated LAN client never reaches an elevated endpoint.
The rest of the shortcut's contract - what it elevates, what it stops and restores, and its fail-closed wireless startup - is in `docs/setup.md`; when it refuses to serve, these entities stay unavailable.
To bring the entities up without driving wireless hardware, add `-DryRun` to the same command - `.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser -DryRun` - which needs no admin and leaves L-Connect alone.
When L-Connect has deleted its registry file, add `-Registry snapshot` as well (`docs/inventory.md`).
Keep `-Host 0.0.0.0`: without it the site binds to loopback and every entity stays unavailable.
`-Host 0.0.0.0` accepts requests addressed to any of the PC's IP addresses and does not change the output mode.
Home Assistant must call the PC by IP address, not by DNS name: only IP literals are trusted on a LAN bind.
Windows Firewall will ask once to allow Python on private networks; allow it for private networks only.

Run the device-cap check once on this PC before trusting a new profile on hardware - it needs L-Connect's codec, so it is skipped everywhere else:

```powershell
pytest tests/test_wireless_transport.py -k fits_device_cap
```

## In Home Assistant

1. Copy `integrations/home-assistant/podle_illuminate.yaml` into the Home Assistant config as `packages/podle_illuminate.yaml`.
   Keep the underscore: Home Assistant keys a package by its file name and refuses one that is not a slug (`podle-illuminate` is rejected).
2. Replace `192.168.1.20` with the PC's LAN address, every occurrence.
   Reserve a static DHCP lease for the PC (or give it a fixed address) first: the address is hardcoded here, so a new lease breaks every entity until the YAML is edited again.
3. Make sure packages are enabled in `configuration.yaml`:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

4. Restart Home Assistant.

This creates:

| Entity | What it does |
|---|---|
| `light.podleilluminate` | Everything: on/off blacks out every LED, brightness is the master |
| `light.podleilluminate_fans` | Every fan group: on/off and brightness, on top of the master |
| `light.podleilluminate_strimers` | Both Strimers, the same way |
| `light.podleilluminate_pump_ring` | The pump ring, the same way |
| `select.podleilluminate_profile` | The running profile, by slug (`cyberpunk`, `neon-runner`, ...) |
| `sensor.podleilluminate_state` | The active profile, with `on`, `masters`, `profiles` and `lights` attributes |
| `script.podleilluminate_light` | One light by id: any group (`fans`, `strimer`, `pump`) or any device, on/off and/or brightness |

Turning a light off blacks out its LEDs but keeps the engine, profile, and brightness as they were; turning it on restores them, at the brightness it had.
The group lights and the per-device switches sit under the master light, so turning the master off darkens everything whatever the others say, and a group or device that is off stays dark when the master comes back on.
Power covers the LEDs only: a profile that drives the pump LCD (`sakura-hydroshift`) keeps that display on while the light is off.
The control site shows the same switches and can flip them back, so a Home Assistant off is never a dead end.
The entities become unavailable when `illuminate serve` is not running, and recover on their own.

### A single light

Every device in `devices.toml` has an id: its name in lowercase with dashes (`gpu-strimer`, `24-pin-strimer`, `bottom-fans`, `hs-ii-s1`).
The sensor's `lights` attribute lists them all under `devices`, with each one's group, switch, brightness, and why it is not driven when it is not.
`script.podleilluminate_light` switches one of them, or a whole group:

```yaml
- action: script.podleilluminate_light
  data:
    light: gpu-strimer   # or a group: fans, strimer, pump
    "on": false          # optional
    brightness: 40       # optional, 0-100 %
```

### A profile from a script or scene

A profile is one action, so any script or scene can carry one:

```yaml
- action: select.select_option
  target:
    entity_id: select.podleilluminate_profile
  data:
    option: cyberpunk
  continue_on_error: true
```

While the PC is off or not serving, the select is unavailable and Home Assistant skips the action without an error, so the rest of the script still runs.
`continue_on_error` covers the moment between the PC going away and the next poll noticing, when the call itself fails.

## API contract the package relies on

All endpoints are served by `illuminate serve` (see `src/podle/serve.py`).

| Endpoint | Used for |
|---|---|
| `GET /api/state` | `profile` (active slug), `on` (power), `masters.brightness` (0-1), `profiles` (the select's options: every slug that loads, plus the active one, so the select's state is always among its options), `lights` (below). Polled every 10 s. |
| `POST /api/profile` `{"slug": "..."}` | the profile select |
| `POST /api/power` `{"on": true/false}` | the master light's on/off |
| `POST /api/masters` `{"brightness": 0-1}` | the master light's brightness |
| `POST /api/lights` `{"group": "strimer", "on": false}` or `{"device": "gpu-strimer", "brightness": 0.5}` | the group lights and the light script; name exactly one group or device, and give `on`, `brightness` (0-1), or both (`null` keeps what it has) |

`lights` in the state is:

```json
{
  "groups": {"strimer": {"on": true, "brightness": 1.0, "devices": ["gpu-strimer", "24-pin-strimer"]}, "...": {}},
  "devices": {"gpu-strimer": {"name": "GPU strimer", "group": "strimer", "on": true, "brightness": 1.0, "unavailable": null}, "...": {}}
}
```

`unavailable` is the reason a device is not driven (not bound in L-Connect, gone from its registry, an LED count `devices.toml` disagrees with), or `null`.
Every POST answers with the resulting controller state, or `{"error": ...}` with status 400/500.

## Tested against a real Home Assistant

`tests/test_home_assistant_package.py` checks the package against the API on every run: every endpoint it calls is served, every field it reads is returned, its file name is a valid package slug, and it names no profile or device.
On 2026-12-25 the package also ran in Home Assistant 2026.12.3 against `illuminate serve --preview-only`, and every entity and the light script drove the PC as described above (`data/ha-control-cyberpunk-2026-12-25/report.md`).

## Exposure and security

The API has no authentication; the PIN is planned separately (control-site issue #10).
`--host 0.0.0.0` therefore means anyone on the home LAN can switch the PC's lighting.
That is the intended scope: keep the port LAN-only, and never port-forward or tunnel it to the internet.
Requests are only trusted when their `Host` is loopback or an IP literal, and any `Origin` they carry names that same host; this blocks DNS-rebinding and cross-site requests even on the LAN.
