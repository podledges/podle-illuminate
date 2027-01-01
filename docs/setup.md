# Setup and everyday commands

Everything runs in a normal (non-admin) PowerShell from the project folder:

```powershell
cd C:\Users\ayden\Documents\projects\PodleIlluminate
```

## One-time setup
```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"    # installs podle + audio libraries
.\.venv\Scripts\Activate.ps1                              # puts `illuminate` on PATH for this window
```
If `Activate.ps1` is blocked, run this once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## See what the app hears
```powershell
illuminate monitor                 # system audio + per-app levels + focused app, live
illuminate monitor audio           # just the music analysis (level, bass, beat, bpm, ...)
illuminate monitor focus app_audio # find the .exe names for apps.toml
```
Play music to see `level`/`beat`/`bpm` move. The `app_audio` section shows a `playing:` line with every
app making sound, and `focus` shows the focused `.exe`. Copy the names you need into `apps.toml`.

## Try profiles in the browser preview
```powershell
illuminate list                                    # profiles, themes, signals, reactions
illuminate run sakura --react music --open         # Sakura that dances to the music
illuminate run voice-calm --open                   # calm until Podoodle or Liann speaks
illuminate run audio-pulse --open                  # full beat-reactive theme
```
Ctrl+C stops.
These only drive the browser preview.

## Drive the real PC (wireless)
`-o wireless` uploads tempo-synced loops to the devices in the profile's `[wireless] targets`.
It is a dry run unless you add `--send`, and `--send` needs L-Connect and its services stopped.
Follow `data/hardware-test-2/report.md` the first time.
A target L-Connect no longer has bound (or whose LED count no longer matches `devices.toml`) is left dark rather than stopping the run: the start prints a `not driven` line naming each one and why.

```bash
illuminate run sakura -o wireless                   # dry run: validates packets, sends nothing
illuminate run sakura -o wireless -o preview --send # real lights + browser preview
illuminate run sakura -o wireless --send --no-lcd   # never touch the pump screen or pump speed
```
A real run that drives the pump also shows live readings on the cooler screen, which holds the pump at about 3000 rpm (`docs/screens.md`, `docs/cooling.md`).

## Check the PC and the device inventory
`illuminate doctor` is a read-only health check, safe while L-Connect is running: which devices L-Connect has bound, the slot and speed-limit evidence, `devices.toml` drift, the DLLs the wireless output needs, and who owns the devices right now.
`illuminate inventory import` saves our own snapshot of L-Connect's bindings, and `--registry snapshot` on `run` or `serve` drives from it.
Details: `docs/inventory.md`.

## Screens
`illuminate screens photo`, `identify` and `stats` drive the three TL fan screens over USB; `illuminate serve --screens` adds them, and the CPU cooler screen when configured, to the control site (`docs/screens.md`).
They are dry runs unless `--send`, which takes one `--serial` at a time.
`illuminate screens phone` is a separate page for a phone on Tailscale: it prints a secret URL, keeps the control site's picture library loopback-only, and still needs `--send` for a live write.
`illuminate serve --screens --phone` runs that page inside the control site, and `illuminate screens home-assistant` makes the key for the Home Assistant card (`docs/home-assistant.md`).
Details: `docs/screens.md`.

## Drive the LED DMX light (Bluetooth)
`illuminate-leddmx` renders the same profiles to the Bluetooth LE light and can leave unplugged hardware out of the colour.
Commands and flags: `docs/leddmx.md`.

## Control site
`illuminate serve` runs one engine and the control site at `http://127.0.0.1:8877/`.
Click a profile to switch live; the **Active** label follows the confirmed running profile.
The list refreshes from `profiles/*.toml` every three seconds, including newly added files.
`illuminate serve` resumes the last confirmed profile; on the first launch, or if that profile is missing, pass an installed profile slug explicitly.
Preview and dry-run start from that same profile and never change it.
While the site is running, broken profiles remain in the list with an error; a failed selection leaves the running profile unchanged.
While wireless is active, a profile that would drop currently driven devices is refused so no device remains on the previous loop.
A wireless switch is shown as active only after every target upload succeeds.
The protocol cannot switch devices atomically, so a mid-sequence failure is reported loudly with the devices on each side; the previous profile remains reported active but may be wrong for devices already written.
Automatic wireless updates then stay suspended until an explicitly selected profile is applied successfully.
**React to** chooses off, music or voice on any profile, and shows what is being heard (`docs/reactivity.md`).
`sakura-frost`, `sakura-music` and `sakura-hydroshift` are now the one `sakura`, and the old names no longer work.
A saved Home Assistant scene, script or shortcut naming one must be changed to `sakura` and set the mode with `POST /api/react`: `off` for Frost, `music` for Music and HydroShift.
The old HydroShift profile's sound levels on the pump screen and its pump speed setting were not carried over; Sakura covers every light.
Brightness, Speed and the per-group sliders apply on top of any profile.
Each group, and each light on its own (one row per device in `devices.toml`), has an on/off switch beside its brightness; switching one off and on again brings back the brightness it had.
The **Power** switch blacks out the LEDs without touching the profile or the sliders; Home Assistant toggles the same state (`docs/home-assistant.md`).
The active profile's `[palette]` colours show as swatches; picking one applies it live, and **Save colours** writes the live palette back to that profile's file, leaving every other line alone.
A profile with no `[palette]` of its own lights up from its theme's colours, so it has no swatches and Save is disabled.
A palette line Save can't rewrite - anything that isn't a plain quoted `name = "#RRGGBB"` line - is refused with the colour named, and nothing is written; the limits are in `docs/control-site.md`.
By default, `illuminate serve` validates the wireless profile and drives the real lights.
It never stops, starts or elevates for L-Connect: it expects the dongle to have been handed over already, which is what `.\scripts\lights.ps1` below is for.
`illuminate serve` never elevates itself, so unless you started the terminal as administrator the site and its API run unprivileged.
Wireless startup is fail-closed: if L-Connect still holds the dongle, the dongle is missing or busy, or the first upload fails, `illuminate serve` reports the reason and exits without ever opening the control site.
Use `--preview-only` for the site without wireless validation or output; it touches no hardware, so it runs happily beside a real-lights session on another `--port`.
Use `--dry-run` to validate every wireless packet without sending anything.
`illuminate check-dongle` answers whether there is an RF sender to drive at all, exit 0 with the count or 1 with the reason; counting claims nothing, so it answers the same while L-Connect still owns the dongle, which is why `.\scripts\lights.ps1` asks it before taking anything down.
Preview-only switches are instant; with wireless enabled, the preview and active label wait for the confirmed loop upload.
`--cooling-replay demo` (or a trace file) shows the offline cooling policy replaying a trace in the site's Cooling panel; it is display only and controls no fan or pump (`docs/cooling.md`).
`--dry-run --cooling fixed-full --fan-reference <captures>` steps the policy live against a simulated receiver and records the commands it would send.
Nothing is sent, and a real run is refused (`docs/cooling.md`).

Run the real-lights lines directly only when L-Connect is already stopped; otherwise use `.\scripts\lights.ps1` below, which stops it for you.
The `--dry-run` and `--preview-only` lines open no dongle, so they need nothing stopped.
```bash
illuminate serve --open                                  # real lights (default)
illuminate serve sakura --react music --dry-run          # validates packets, sends nothing
illuminate serve sakura --preview-only                   # control site and preview only
illuminate serve pink-nebula --host 0.0.0.0              # real lights, also reachable from the LAN
```

`--host` only changes who can reach the site; it does not change the real-lights default.
From another machine, open the site by the PC's IP address (`http://192.168.1.20:8877`), never by its hostname: a hostname URL is refused.

LAN exposure and the Home Assistant package: `docs/home-assistant.md`.

The shortcut is what takes the lights over from L-Connect, in one command: it asks for admin once, stops L-Connect, runs `illuminate serve` for you, and starts back exactly what it stopped the moment the run ends, so the fan and pump curves resume before the prompt returns.
Ctrl+C is enough; killing the server or the window outright still brings L-Connect back.
Only its L-Connect helper is elevated, and that helper never runs the server: the site and its API stay unprivileged in the window you started, whatever `-Host` you pass.
Start it from an elevated window and it refuses rather than serving the site as administrator.
It resumes the last confirmed profile and opens the site; `-NoBrowser` leaves the browser alone, and `-DryRun` skips the handoff entirely.
L-Connect fan and pump curves are paused throughout a real session.
Illuminate does not replace them: it holds the pump at about 3000 rpm and leaves the fan speeds alone.
For delayed sign-in launch, safe stop and rollback, see [Windows startup](startup.md).
```powershell
.\scripts\lights.ps1                                             # last confirmed profile
.\scripts\lights.ps1 sakura                                      # any profile
.\scripts\lights.ps1 -Name pink-nebula -Host 0.0.0.0 -NoBrowser  # real lights, reachable from the LAN
.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser -Screens           # and the screens, for the Home Assistant card
.\scripts\lights.ps1 -DryRun -NoBrowser                          # wireless dry run, L-Connect left alone
.\scripts\lights.ps1 -Registry snapshot                          # bindings from our snapshot (docs/inventory.md)
```

`-Registry snapshot` is for when L-Connect has deleted its registry file, which it does whenever its "Lock bound devices" option goes off; `docs/inventory.md` says how to make the snapshot.

Spec and roadmap: `docs/control-site.md`.

## Make your own
- **New profile:** copy `profiles/sakura.toml` and change the theme, palette, or reactions.
- **New reaction:** copy `src/podle/reactions/intensity.py`, rename it, and edit `apply`. Use it with `type = "<file name>"`.
- **New theme:** see `docs/themes.md`.
- **Reaction sources** (any signal key), and the block each works in (`docs/reactivity.md`):

  | Source | Block | Needs in `signals` |
  |---|---|---|
  | `level bass mid treble beat onset band0..band7` (system audio) | `[[reaction]]` | nothing; `audio` too if it lists `app_audio` |
  | `voice`, `voice.speaking` (Podoodle and Liann) | `[[voice]]` | nothing |
  | `app.<group>` (one app's volume) | `[[reaction]]` | `app_audio` |
  | `focus.<group>` (1 while that app is in front) | either | `focus` |

  A source whose signal the mode does not run is refused when the profile is picked.

## Control site styles
The site's CSS is built from `web/src/site.css` (Tailwind v4 + DaisyUI, theme `neon`) into `src/podle/web/site.css`, which is committed.
Only needed when you change the styles or add classes to `src/podle/web/*.html`:
```powershell
cd web; npm ci; npm run build      # or `npm run watch` while editing
```
Commit the rebuilt `src/podle/web/site.css` with your change.
Spec: `docs/control-site.md`.

## Run the tests
```powershell
python -m pytest -q
```
The profile-switcher page tests use Node's built-in test runner (no extra dependencies):
```powershell
cd web; npm test
```
