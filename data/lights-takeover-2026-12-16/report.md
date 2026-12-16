# Lights takeover, 2026-12-16

Reported: the case still shows L-Connect's lighting, the GPU Strimer is dark, and no PodleIlluminate profile is running.
Everything below was read on the PC itself, read-only: process and service lists, scheduled tasks, L-Connect's `slv3\config`, `profile\` and `logs\`.
No packet was sent; every PodleIlluminate run here was `--dry-run`.

## 1. PodleIlluminate never drove the hardware

- No `illuminate` process is running, and no scheduled task, Run key or Startup shortcut launches one.
- `LConnectService` and `LConnectServiceWatcher` are running, and the services' logs show only boot-time starts since 2026-10-29.
  The only "Service stopping" lines in all 96 L-Connect logs are from 2026-10-28 and 2026-10-29, the two hardware tests.
  So `scripts/lights.ps1` has never handed the lights over since then, and nothing reached the dongle from us.
- The project folder on the PC (`C:\Users\ayden\Documents\projects\PodleIlluminate`) is still at commit `fd34349` of 2026-10-29.
  It predates every later merge: real lights by default, the hand-over helper, per-fan control, and the 2026-12-14 `devices.toml`.
  Its `devices.toml` still names `TL W_G4`, and its `illuminate serve cyberpunk --wireless` stops with `error: TL W_G4 (c2:a7:d8:e5:66:e1) is not bound in L-Connect`.

## 2. The GPU Strimer is dark because L-Connect paints it black

- The Strimer is bound (`4c:48:ef:72:ab:e1`, rx 4, 174 LEDs) and answers on RF: `Slv3.log` holds 2,355 `effect change` acknowledgements from it.
- L-Connect's last upload to it, `slv3\config\4c48ef72abe1.effect`, decodes with `yuz.dll` to 90 frames of pure black (every byte 0).
- The active L-Connect profile has that Strimer's sub-profile at `Brightness: 0` (mode 20).
- In `Slv3.log` its effect compressed to 195 bytes once, at 2026-12-15 06:54:00, and to 3-5 bytes (black) on all 924 uploads since.
  That is the re-binding session of 2026-12-15 06:52, so the brightness went to 0 then, inside L-Connect.
- This is not a PodleIlluminate defect and not an unbound device: any PodleIlluminate profile overwrites that black loop with its own once it drives the lights.

## 3. The registry changed on 2026-12-15

`Slv3.log` records `bind dev` for `12:0e:e4:e5:66:e1`, `78:f3:ae:72:ab:3c` and `81:fc:13:50:6c:e1` at 2026-12-15 06:52.
`savedDevices.config` now has six bound devices on master `d6:13:7e:72:ab:3c`, channel 8:

| MAC | L-Connect name | Fans | LEDs | rx |
|---|---|---|---|---|
| 4c:48:ef:72:ab:e1 | StrimerW_4 | - | 174 | 4 |
| c5:94:53:62:32:e1 | TL W_LCDG5 | 2 | 52 | 5 |
| 32:d6:ee:72:ab:3c | - | 2 | 52 | 7 |
| 12:0e:e4:e5:66:e1 | HS II S4 | - | 24 | 8 |
| 81:fc:13:50:6c:e1 | StrimerW_6 | - | 132 | 9 |
| 78:f3:ae:72:ab:3c | TL W_G6 | 3 | 78 | 10 |

The bottom three fans came back under a new MAC, `78:f3:ae:72:ab:3c`, not the `c2:a7:d8:e5:66:e1` that `devices.toml` named.
It is the only 3-fan group, so it is the bottom group by the same elimination as `data/fan-inventory-2026-12-14/report.md`.
With the old MAC, every run reported the bottom fans as "gone from L-Connect's registry" and left them dark.

## 4. Code defect: profiles with reactions crashed on any undriven device

The wireless loop holds only the devices it can drive, but the `intensity` and `pulse` reactions indexed every device they target.
So with any device unavailable, `illuminate serve` of a profile with reactions died with `KeyError` before uploading anything.
Reproduced on the PC with current `main` and the live registry, `--dry-run`: `cyberpunk` (the `scripts/lights.ps1` default), `sakura-music` and `voice-calm` all exited 1 with `KeyError: 'bottom fans'`.
Profiles without reactions started, which is why it went unnoticed: the tests drove `sakura-frost`.

## What changed

- `intensity` and `pulse` skip a device that is not in the frame set they are given, as fan holds already did.
- `devices.toml` names the bottom fans by `78:f3:ae:72:ab:3c`.
- With both, `illuminate serve <profile> --dry-run` on the PC drives all six groups for every shipped profile.
  Decoding the packets it would send shows a lit loop on every device, the GPU Strimer included (Cyberpunk: peak 152 on the Strimer).

## What only the user can do

1. Update the PC's project folder to this branch's merge, then `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`.
2. Run `.\scripts\lights.ps1` from a normal PowerShell and approve the one admin prompt; it stops L-Connect and drives the lights until Ctrl+C.
3. Look at the case: every fan group, both Strimers and the pump ring should change from L-Connect's colours to the profile's.
   With Cyberpunk: violet and cyan on everything, magenta bands rolling, the Strimers flashing amber on the beat when music plays.
4. Optionally, set the GPU Strimer's brightness back above 0 in L-Connect, so it is not dark whenever L-Connect is in charge.
