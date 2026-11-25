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
illuminate run sakura-music --open                 # Sakura Frost that dances to the music
illuminate run voice-calm --open                   # brightness swells only while Discord talks
illuminate run audio-pulse --open                  # full beat-reactive theme
```
Ctrl+C stops.
These only drive the browser preview.

## Drive the real PC (wireless)
`-o wireless` uploads tempo-synced loops to the devices in the profile's `[wireless] targets`.
It is a dry run unless you add `--send`, and `--send` needs L-Connect and its services stopped.
Follow `data/hardware-test-2/report.md` the first time.

```bash
illuminate run sakura-hydroshift -o wireless                  # dry run: validates packets, sends nothing
illuminate run sakura-hydroshift -o wireless -o preview --send # real lights + browser preview
illuminate run sakura-hydroshift -o wireless --send --no-lcd   # leave the pump screen and pump speed alone
```

## Drive the LED DMX light (Bluetooth)
`illuminate-leddmx` renders the same profiles to the Bluetooth LE light and can leave unplugged hardware out of the colour.
Commands and flags: `docs/leddmx.md`.

## Control site
`illuminate serve` runs one engine and the control site at `http://127.0.0.1:8765/`.
Click a profile to switch live; the **Active** label follows the confirmed running profile.
The list refreshes from `profiles/*.toml` every three seconds, including newly added files.
`illuminate serve` starts `sakura-frost` by default; pass a profile name to start another one.
While the site is running, broken profiles remain in the list with an error; a failed selection leaves the running profile unchanged.
While wireless is active, a profile that would drop currently driven devices is refused so no device remains on the previous loop.
A wireless switch is shown as active only after every target upload succeeds.
The protocol cannot switch devices atomically, so a mid-sequence failure is reported loudly with the devices on each side; the previous profile remains reported active but may be wrong for devices already written.
Automatic wireless updates then stay suspended until an explicitly selected profile is applied successfully.
Brightness, Speed and the per-group sliders apply on top of any profile.
The **Power** switch blacks out the LEDs without touching the profile or the sliders; Home Assistant toggles the same state (`docs/home-assistant.md`).
The active profile's `[palette]` colours show as swatches; picking one applies it live, and **Save colours** writes the live palette back to that profile's file, leaving every other line alone.
A profile with no `[palette]` of its own lights up from its theme's colours, so it has no swatches and Save is disabled.
A palette line Save can't rewrite - anything that isn't a plain quoted `name = "#RRGGBB"` line - is refused with the colour named, and nothing is written; the limits are in `docs/control-site.md`.
By default, `illuminate serve` validates the wireless profile, takes the dongle over from L-Connect, and drives the real lights.
The site, its API and the engine stay unelevated in the terminal you started them from; only the L-Connect handoff is privileged, and it is one helper that Windows asks you to consent to once at startup.
That helper waits on this process rather than on a keypress, so L-Connect and its fan/pump curves come back unattended however the run ends - Ctrl+C, a closed console, or a kill - and only if it was this run that stopped them.
Only one `illuminate serve` may drive the real lights at a time; a second is refused before it can touch the dongle.
`--preview-only` and `--dry-run` reach no hardware, so they are never refused and can run beside the real one on another `--port`.
Wireless startup is fail-closed: if the handoff fails, the dongle is missing or busy, or the first upload fails, `illuminate serve` reports the reason and exits without ever opening the control site.
Use `--preview-only` for the site without wireless validation or output; it needs no administrator access at all.
Use `--dry-run` to validate every wireless packet without sending anything.
Preview-only switches are instant; with wireless enabled, the preview and active label wait for the confirmed loop upload.

```bash
illuminate serve --open                                  # real lights (default)
illuminate serve sakura-music --dry-run                  # validates packets, sends nothing
illuminate serve sakura-music --preview-only             # control site and preview only
illuminate serve pink-nebula --host 0.0.0.0              # real lights, also reachable from the LAN
```

`--host` only changes who can reach the site; it does not change the real-lights default.
From another machine, open the site by the PC's IP address (`http://192.168.1.20:8765`), never by its hostname: a hostname URL is refused.

LAN exposure and the Home Assistant package: `docs/home-assistant.md`.

The shortcut selects Cyberpunk by default and opens the site; `illuminate serve` does the L-Connect handoff, so the shortcut's own window stays unelevated and keeps every message it prints.
```powershell
.\scripts\lights.ps1                 # Cyberpunk
.\scripts\lights.ps1 sakura-music    # any profile
```

Spec and roadmap: `docs/control-site.md`.

## Make your own
- **New profile:** copy `profiles/sakura-music.toml` and change the theme, palette, or reactions.
- **New reaction:** copy `src/podle/reactions/intensity.py`, rename it, and edit `apply`. Use it with `type = "<file name>"`.
- **New theme:** see `docs/themes.md`.
- **Reaction sources** (any signal key): `level bass mid treble beat onset band0..band7` (system audio),
  `app.<group>` (one app's volume), `focus.<group>` (1 while that app is in front).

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
