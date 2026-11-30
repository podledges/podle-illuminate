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
| Name | MAC | Kind |
|---|---|---|
| HS II S1 | 12:0e:e4:e5:66:e1 | HydroShift II pump (ring + LCD) |
| StrimerW_2 | 4c:48:ef:72:ab:e1 | GPU Strimer |
| StrimerW_7 | 81:fc:13:50:6c:e1 | 24-pin Strimer |
| TL W_LCDG3 | c5:94:53:62:32:e1 | 2 TL fans (LCD) |
| TL W_G4 | c2:a7:d8:e5:66:e1 | 3 TL fans |
| TL W_LCDG5 | b1:10:dc:62:32:e1 | 2 TL fans (LCD) |
| TL W_LCDG6 | 32:d6:ee:72:ab:3c | 3 TL fans (LCD) |

## Architecture
`signals → engine (fixed-rate loop) → theme.render() → preallocated frame buffers → outputs`
- `src/podle/signals/`: `start()`, `stop()`, and `read()`, which never blocks. Each signal runs on its own thread with bounded buffers.
- `src/podle/themes/<name>.py`: `render(t, signals, params, out)`, which writes in place. One file = one theme.
- `profiles/<name>.toml`: theme + palette + params.
- `src/podle/reactions/<name>.py`: layered on any theme via `[[reaction]]` in a profile (`intensity`, `pulse`).
  Each reaction is driven by any signal key and edits the frame in place, using preallocated scratch buffers.
- `apps.toml`: named app groups. These feed `focus.<group>` and `app.<group>`.
- Signals: `audio` (WASAPI loopback, with tempo and beats), `app_audio` (per-app volume meters), `focus` (foreground app),
  `clock`, `fake_audio`.
- `src/podle/outputs/`: `open()`, `send(frames)`, `close()`. `illuminate run --output` offers `preview` (browser) and `wireless`; `lconnect` is planned, not built.
  `leddmx` (Bluetooth LE) is not in that registry; it is reachable only through the standalone `illuminate-leddmx` CLI.
- CLI: `illuminate list | run <profile> --output <name> | serve [profile] | monitor [signals] | check-dongle`, plus `illuminate-leddmx scan | run <profile>`. Setup and commands: `docs/setup.md` and `docs/leddmx.md`.
- `illuminate serve`: control site (`src/podle/serve.py`) over a live `Controller` (`src/podle/control.py`) that swaps profiles on the engine thread via `Engine.call_soon`.
- Mode switching (decided): a bare `illuminate serve` drives the real lights and expects L-Connect already handed over; `scripts/lights.ps1` owns that handoff.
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
