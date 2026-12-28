# Home Assistant integration

PodleIlluminate shows up in Home Assistant as lights (everything, and each kind of LED), a profile select, a state sensor, and a script that switches any single light.
Home Assistant talks to the control site's HTTP API over the LAN; nothing runs inside Home Assistant beyond the package YAML in `integrations/home-assistant/podle_illuminate.yaml`, plus the optional screens package and card (below).
The companion profile for the Tuya "Pink Atmosphere" lamp script is `profiles/pink-nebula.toml`.

The package names no profile and no device.
The select's options are the PC's `profiles/*.toml`, and the lights come from its `devices.toml`, both read from `GET /api/state`, so adding a profile or a device on the PC needs no edit in Home Assistant.

## On the Windows PC

Run the shortcut bound to the LAN instead of only this PC:

```powershell
.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser
```

That one command takes the lights over from L-Connect and serves them (last confirmed profile unless `-Name` picks another profile), so there is never a second `illuminate serve` competing for the dongle.
`-NoBrowser` keeps it from opening a browser window on the PC.
For sign-in launch with the same explicit LAN and optional screen settings, see [Windows startup](startup.md).
Profile selections and screen Play/Stop are remembered after a successful change; HA dropdown and crop drafts are not.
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
Power covers the LEDs only: a profile that drives the pump LCD (one with an `[lcd]` table) keeps that display on while the light is off.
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

The select takes only the names it lists.
A saved scene or script naming one of the old Sakura profiles has to change: `docs/setup.md`, "Control site".

While the PC is off or not serving, the select is unavailable and Home Assistant skips the action without an error, so the rest of the script still runs.
`continue_on_error` covers the moment between the PC going away and the next poll noticing, when the call itself fails.

## The screens card

A second package and a card pick a picture or clip from the PC's library, play it on a fan screen or the square CPU cooler screen, stop it, and add new files, all inside the Home Assistant app.
The live CPU cooler takes still pictures only for now: **Play** with a GIF, MP4 or MOV on it is refused, and clips come after the first supervised still test.
The card is made of Home Assistant's own cards: no HACS and no custom JavaScript.
Both lists come from the PC (the three round 400x400 fan screens, plus the square 480x480 `CPU cooler` when configured).
The card names no picture and only one screen: the two **Edit / crop** conditions match the PC's `CPU cooler` label, so they must stay the same as it.

### Install it

1. On the PC, make the key: `.\.venv\Scripts\illuminate.exe screens home-assistant`.
   It writes `state/podle_illuminate_screens.header` and prints the path, never the key.
2. Copy that file and `integrations/home-assistant/podle_illuminate_screens.yaml` into Home Assistant's `packages` folder, beside `podle_illuminate.yaml`.
   Replace `192.168.1.20` as before, every occurrence.
   On Home Assistant OS the package's `/config` and `/media` paths are right as they are.
3. Start the PC with the screens: `.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser -Screens`.
   It prints the `edit page` address.
4. Restart Home Assistant.
5. In a dashboard choose **Edit > Add card > Manual** and paste `integrations/home-assistant/podle_illuminate_screens_card.yaml`.
   Replace `100.64.0.1` with the address from step 3, both occurrences; it stays the same across restarts.

### Use it

- **Play** shows the picked picture on the picked screen, and **Stop** stops that screen, which keeps its last frame.
  Picking alone changes nothing on the PC.
- **Upload** opens Home Assistant's own media picker.
  For a new file: **Pick media > My media > Manage > Add media**, close that list, pick the file, then **Run**.
  The PC adds it to its library and the card selects it.
  Home Assistant lets only administrators add media, takes 20 MB at most, and keeps its own copy under My media.
  The PC takes JPEG, PNG, WebP, GIF, MP4 and MOV; anything else is refused with a notification saying why.
- **Edit / crop** opens the phone page, for placement, cropping, and files over 20 MB.
  It works on your own devices with Tailscale on, not on the PC itself.
  When `CPU cooler` is selected in the card, the button links to `/edit?target=h2s` and opens straight onto the square 1:1 (480x480) crop preview.
  For a fan screen it opens on the first screen, with the round 400x400 mask.
  It shows what each screen has now, so play a picture first, then choose its screen there.
  Until the cooler's USB 2.0 cable is connected and its serial is pinned in `state/screens.toml`, the card shows why the cooler is unavailable for live playback while upload and dry-run/preview remain usable (`docs/screens.md`).

From a script or scene, name both, or leave either out for the card's pick:

```yaml
- action: script.podleilluminate_screen_play
  data:
    screen: <a name from select.podleilluminate_screen>
    picture: <a name from select.podleilluminate_picture>
- action: script.podleilluminate_screen_stop
  data:
    screen: <a name>
```

Every picture is listed with the first eight characters of its id after its name, such as `frost sky (1a2b3c4d)`.
Use that full name in scenes and scripts: it never changes, whatever else is added or removed.

One or two missed polls change nothing on the card; after about half a minute without an answer it says the screens are not running, and the picks start afresh.
Until the PC lists its screens again the card shows that reason and **Edit / crop**, which needs neither the key nor `illuminate serve`; the pickers and the other buttons come back with the screens.
In a dry run the list is headed **Would show**, not **Showing now**, under a notice that nothing is sent.
A refused key is shown on the card in the PC's own words.

### What Home Assistant holds

- **The key** is in the header file only.
  It is in no entity, dashboard or log; Home Assistant administrators who can read its config folder can read it.
- **The phone page's secret** never reaches Home Assistant.
  The card holds only the fixed `/edit` address, and the PC asks Tailscale who is calling before it sends a device on to the secret page.
- Every Home Assistant user can see the screen and picture names and run the scripts, as with any entity there.

The full trust boundary is in `docs/screens.md`, "Who can do what".

## API contract the package relies on

All endpoints are served by `illuminate serve` (see `src/podle/serve.py`).

| Endpoint | Used for |
|---|---|
| `GET /api/state` | `profile` (active slug), `on` (power), `masters.brightness` (0-1), `profiles` (the select's options: every slug that loads, plus the active one, so the select's state is always among its options), `lights` (below). Polled every 10 s. |
| `POST /api/profile` `{"slug": "..."}` | the profile select |
| `POST /api/react` `{"mode": "off"}` (or `music`, `voice`) | not used by the package yet; what the lights react to (`docs/reactivity.md`) |
| `POST /api/power` `{"on": true/false}` | the master light's on/off |
| `POST /api/masters` `{"brightness": 0-1}` | the master light's brightness |
| `POST /api/lights` `{"group": "strimer", "on": false}` or `{"device": "gpu-strimer", "brightness": 0.5}` | the group lights and the light script; name exactly one group or device, and give `on`, `brightness` (0-1), or both (`null` keeps what it has) |

The screens package uses these, with the key on each request:

| Endpoint | Used for |
|---|---|
| `GET /api/ha/screens` | `screens` (by name: `mode`, `picture`, `error`, `shape`, `size`, `available`, `reason`), `pictures` (full names, newest first), `sending`. Polled every 10 s, and after each action. |
| `POST /api/ha/screens/play` `{"screen": "...", "picture": "..."}` | Play; answers like the list |
| `POST /api/ha/screens/stop` `{"screen": "..."}` | Stop; answers like the list |
| `POST /api/ha/screens/upload?name=<file>` (raw bytes) | Upload; answers `{"added": "<full name>"}` |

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

`tests/test_home_assistant_screens.py` does the same for the screens package and card.
On 2026-12-27 both also ran in Home Assistant 2026.12.3 against `illuminate serve --preview-only --screens`: pick, play, stop and upload, from the card in a phone-sized browser.
Not tried yet: the iPhone app itself, and the real screens.

## Exposure and security

The API has no authentication, except the screens' own endpoints, which need their key; the PIN is planned separately (control-site issue #10).
`--host 0.0.0.0` therefore means anyone on the home LAN can switch the PC's lighting.
That is the intended scope: keep the port LAN-only, and never port-forward or tunnel it to the internet.
Switching what the lights react to (`POST /api/react`) is open to the LAN like any other lighting change.
What is being listened to is not: from any address but the PC itself, `react` in the state holds only `mode`, `modes` and `delay`, never the sound device or what a voice agent is doing.
Requests are only trusted when their `Host` is loopback or an IP literal, and any `Origin` they carry names that same host; this blocks DNS-rebinding and cross-site requests even on the LAN.
