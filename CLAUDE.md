# PodleIlluminate

Audio-reactive lighting for the user's Lian Li PC, with switchable profiles/themes and room to add
other signal sources later (temperatures, game events, webhooks). Keep it simple, efficient, and leak-free.

Full plan: `C:/Users/ayden/.claude/plans/robust-gathering-duckling.md`.
Protocol findings: `data/wireless-protocol/report.md`.

## Project conventions
### Directory contract
- `docs/`: durable, checked-in documentation a human reads (architecture, configuration, contracts).
  One topic per file.
  Edit deliberately; it is not a scratchpad.
- `data/`: generated output (investigation reports, findings, analysis artifacts).
  One folder per piece of work: `data/<short-kebab-id>/report.md`.
- `media/`: reference photos and images of the real hardware (for example `media/case-2026-10-29.jpg`).
- Source code lives where the language expects it (`src/podle/`, `tests/`), never in `docs/` or `data/`.
- Never scatter reports, notes, or scratch files in the repo root.

### Writing rules
- One sentence per line in markdown, for clean diffs.
- Point at the authoritative file instead of restating it.

### Windows rules (this machine)
- Always use forward slashes in paths (`data/my-report/report.md`).
- Never use `: * ? " < > |` in a filename. Timestamps look like `2026-10-28T1430`.
- Keep paths short; deep nesting under a long project path hits the 260-character limit.
- The filesystem is case-insensitive, so lowercase every new file and folder name (`CLAUDE.md` excepted).
- Shell commands run through Git Bash, not PowerShell or cmd.
- Scripts in the repo keep LF line endings (enforced by `.gitattributes`).

## Environment
- Native Windows 11, Python 3.12 (64-bit). Run hardware-facing code on Windows, not WSL2:
  WSL2 can't see the USB devices without `usbipd-win`, which would disconnect them from L-Connect.
- L-Connect 3 v2.1.29 at `C:\Program Files\Lian-Li\L-Connect 3`. Data in `C:\ProgramData\Lian-Li\L-Connect 3`.
- A backup of L-Connect's data is in `backups/lconnect-2026-10-29/`. Restore from it if L-Connect misbehaves.

## Hardware (all on the Lian Li wireless controller, "LWireless")
Re-derived from L-Connect on 2026-12-14: `data/fan-inventory-2026-12-14/report.md`; re-checked 2026-12-16: `data/lights-takeover-2026-12-16/report.md`.
Seven fans at three positions. All six rows are bound in L-Connect.

| Name | MAC | Kind |
|---|---|---|
| rear fans | c5:94:53:62:32:e1 | 2 TL fans (one with an LCD) |
| side fans | 32:d6:ee:72:ab:3c | 2 TL fans (LCD) |
| GPU strimer | 4c:48:ef:72:ab:e1 | GPU Strimer |
| bottom fans | 78:f3:ae:72:ab:3c | 3 TL fans |
| 24-pin strimer | 81:fc:13:50:6c:e1 | 24-pin Strimer |
| HS II S1 | 12:0e:e4:e5:66:e1 | HydroShift II pump (ring + LCD) |

## Architecture
`signals → engine (fixed-rate loop) → theme.render() → preallocated frame buffers → outputs`
- `src/podle/signals/`: `start()`, `stop()`, and `read()`, which never blocks. Each signal runs on its own thread with bounded buffers.
- `src/podle/themes/<name>.py`: `render(t, signals, params, out)`, which writes in place. One file = one theme.
- `profiles/<name>.toml`: theme + palette + params.
- `src/podle/reactions/<name>.py`: layered on any theme via `[[reaction]]` in a profile (`intensity`, `pulse`).
  Each reaction is driven by any signal key and edits the frame in place, using preallocated scratch buffers.
- `apps.toml`: named app groups. These feed `focus.<group>` and `app.<group>`.
- Signals: `audio` (WASAPI loopback, with tempo and beats), `app_audio` (per-app volume meters), `focus` (foreground app),
  `voice` (Podoodle and Liann speaking), `clock`, `fake_audio`.
- `src/podle/outputs/`: `open()`, `send(frames)`, `close()`. `illuminate run --output` offers `preview` (browser) and `wireless`; `lconnect` is planned, not built.
  `leddmx` (Bluetooth LE) is not in that registry; it is reachable only through the standalone `illuminate-leddmx` CLI.
- `src/podle/outputs/tl_lcd.py`: the TL fan screens over USB, one worker per screen, outside the engine loop; framing, cards and readings in `src/podle/screens/` (`docs/screens.md`).
- Cooling (`src/podle/cooling/`): fan and pump speeds, dry run only; a real run is locked (`docs/cooling.md`).
  Separately, every real run that drives the pump holds it at about 3000 rpm with the cooler screen's updates, unless `--no-lcd`.
- CLI: `illuminate list | run <profile> --output <name> | serve [profile] | monitor [signals] | check-dongle | doctor | inventory import | screens list|photo|identify|stats|phone|home-assistant`, plus `illuminate-leddmx scan | run <profile>`. Setup and commands: `docs/setup.md`, `docs/inventory.md`, `docs/screens.md` and `docs/leddmx.md`.
- `illuminate serve`: control site (`src/podle/serve.py`) over a live `Controller` (`src/podle/control.py`) that swaps profiles on the engine thread via `Engine.call_soon`.
  The same controller holds single fans at a colour (`FanHolds`, named per fan in `devices.toml`), painted over the render before the masters.
- Mode switching (decided): a bare `illuminate serve` resumes the last confirmed profile, drives the real lights and expects L-Connect already handed over; `scripts/lights.ps1` owns that handoff.
  Rules, based on the focused app, are not built yet.

## Rules
- No allocation in the render/send hot path. Preallocate buffers, use bounded queues, and wrap
  every `open()` in `try/finally`. `tests/` includes a `tracemalloc` no-growth test, so keep it passing.
- Never flash or update firmware. Never send raw packets to hardware without the user's explicit OK.
- Don't run our wireless output and L-Connect at the same time. Both would talk to the same devices.
- Hardware changes are verified by the user's eyes. Change one thing at a time.
- Record protocol discoveries in `data/wireless-protocol/report.md` (new topics get their own `data/<id>/report.md`).

## Sakura Frost reference palette
Warm white `#FFF1E6`, blush pink `#FF9ED8`, ice cyan `#5CE1E6`.
- Fans: flow white↔pink, slow, 60%.
- Strimers: pink pulse over a white base, 40–50%, GPU and 24-pin in opposite directions.
- Pump ring: static cyan, 50%.
