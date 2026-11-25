# Home Assistant integration

PodleIlluminate shows up in Home Assistant as a light (on/off and master brightness), a profile select, and a state sensor.
Home Assistant talks to the control site's HTTP API over the LAN; nothing runs inside Home Assistant beyond the package YAML in `integrations/home-assistant/podle-illuminate.yaml`.
The companion profile for the Tuya "Pink Atmosphere" lamp script is `profiles/pink-nebula.toml`.

## On the Windows PC

Run the control site bound to the LAN instead of only this PC:

```powershell
illuminate serve pink-nebula --host 0.0.0.0
```

This drives the real lights by default and takes the dongle over from L-Connect, as in `docs/setup.md`.
The site and its API stay unelevated whatever `--host` is: only the L-Connect handoff helper is privileged, so an unauthenticated LAN client never reaches an elevated endpoint.
That helper's single startup consent prompt is the one interactive step, and it is also what the entities wait on: L-Connect owning the dongle is the ordinary case and the handoff is what resolves it, so you never have to close L-Connect yourself.
Past the handoff, wireless startup is fail-closed: if the handoff fails, the dongle is missing or busy, or the first upload fails, `illuminate serve` exits instead of serving and the entities stay unavailable.
Add `--preview-only` to bring the entities up unattended without validating or driving wireless hardware.
`--host 0.0.0.0` accepts requests addressed to any of the PC's IP addresses and does not change the output mode.
Home Assistant must call the PC by IP address, not by DNS name: only IP literals are trusted on a LAN bind.
Windows Firewall will ask once to allow Python on private networks; allow it for private networks only.

Run the device-cap check once on this PC before trusting Pink Nebula on hardware - it needs L-Connect's codec, so it is skipped everywhere else:

```powershell
pytest tests/test_wireless_transport.py -k fits_device_cap
```

## In Home Assistant

1. Copy `integrations/home-assistant/podle-illuminate.yaml` into the Home Assistant config as `packages/podle-illuminate.yaml`.
2. Replace `192.168.1.20` with the PC's LAN address, every occurrence.
   Reserve a static DHCP lease for the PC (or give it a fixed address) first: the address is hardcoded here, so a new lease breaks every entity until the YAML is edited again.
3. Make sure packages are enabled in `configuration.yaml`:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

4. Restart Home Assistant.

This creates `light.podleilluminate`, `select.podleilluminate_profile`, and `sensor.podleilluminate_state`.
The select lists profile slugs (`pink-nebula`, `sakura-frost`, ...) and follows new `profiles/*.toml` files automatically.
Turning the light off blacks out the LEDs but keeps the engine, profile, and brightness as they were; turning it on restores them.
Power covers the LEDs only: a profile that drives the pump LCD (`sakura-hydroshift`) keeps that display on while the light is off.
The control site shows the same power state and can toggle it back on, so a Home Assistant off is never a dead end.
The entities become unavailable when `illuminate serve` is not running, and recover on their own.

## API contract the package relies on

All endpoints are served by `illuminate serve` (see `src/podle/serve.py`).

| Endpoint | Used for |
|---|---|
| `GET /api/state` | `profile` (active slug), `on` (power), `masters.brightness` (0-1), `profiles` (the select's options: every slug that loads, plus the active one, so the select's state is always among its options). Polled every 10 s. |
| `POST /api/profile` `{"slug": "..."}` | the profile select |
| `POST /api/power` `{"on": true/false}` | light on/off |
| `POST /api/masters` `{"brightness": 0-1}` | light brightness |

Every POST answers with the resulting controller state, or `{"error": ...}` with status 400/500.

## Exposure and security

The API has no authentication; the PIN is planned separately (control-site issue #10).
`--host 0.0.0.0` therefore means anyone on the home LAN can switch the PC's lighting.
That is the intended scope: keep the port LAN-only, and never port-forward or tunnel it to the internet.
Requests are only trusted when their `Host` is loopback or an IP literal, and any `Origin` they carry names that same host; this blocks DNS-rebinding and cross-site requests even on the LAN.
