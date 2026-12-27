# Home Assistant control, the L-Connect conflict, and Cyberpunk on every light, 2026-12-25

Reported: the lights keep changing on their own as if L-Connect and PodleIlluminate were fighting; the Strimers are not lit in Cyberpunk; the bottom fans sit on one static colour.
Asked for: every light and every profile controllable from Home Assistant, simply and in a way that grows.
Everything below was read on the PC, read-only: services, processes, the event log, L-Connect's `slv3\config`, `slv3\cache`, `device\` and `logs\`, and its decompiled `slv3.dll`.
No packet was sent and nothing was stopped; every PodleIlluminate run was `--dry-run` or `--preview-only`.

## 1. PodleIlluminate is not running, and cannot start

- No `illuminate` process runs; `LConnectService` and `LConnectServiceWatcher` run (Automatic, LocalSystem, since boot at 2026-12-23T13:59Z).
  The services' logs hold no "stopping" line since 2026-10-29, so no `lights.ps1` handoff has happened since.
- `C:\ProgramData\Lian-Li\L-Connect 3\slv3\config\savedDevices.config` does not exist.
  The folder was last modified at 2026-12-22T07:10:57Z, the second L-Connect's `Slv3.log` shows the dongle closing (`RFDevice CloseUSB`) and coming back with an empty device list (`MasterDevice.RFList.Count == 0 && MasterDevice.rfList.Count != 0`).
- `slv3.dll` writes that file only from `RFController.LockDevice(true)` (L-Connect's "Lock bound devices" option) and deletes it from `LockDevice(false)`, which `MasterDevice` calls on its own when no saved device matches the master.
  At 07:10:58Z the re-enumerated dongle reported master `01:18:cc:e5:66:e4` while every saved device names `d6:13:7e:72:ab:3c`, which is that condition.
  The 2026-12-21 boots log `CheckLockAndInitData Read Lock List`, and no boot since does.
- So every PodleIlluminate run with the default `--registry lconnect` stops at startup.
  On this branch's code, from the PC: `couldn't start: no L-Connect registry at C:\ProgramData\...\savedDevices.config. L-Connect keeps that file only while "Lock bound devices" is on ...` (before this branch, a bare `[Errno 2] No such file or directory`).

## 2. The "fighting" is L-Connect alone

There is nothing to fight with: PodleIlluminate has not run since 2026-10-29 (section 1).
What the case shows is L-Connect re-applying two lighting states back and forth, every few seconds, all day:

- In the 24 h from 16:00Z on 2026-12-24, L-Connect's service logged 2,737 `[LWireless] reapplyCurrentLighting` lines; the median gap between two is 5 s.
- Each one uploads the profile's effects (`Slv3.log`: GPU and 24-pin Strimers `Rainbow`, rear fans `Runway`, bottom fans `Rainbow`, pump `Rainbow` then `StaticColor`), and within about a second a second pass uploads `StaticColor` to the pump, rear fans and bottom fans.
  In the same 24 h the bottom fans got 2,073 `StaticColor` and about as many `Rainbow` uploads.
- The `.effect` files L-Connect last wrote (decoded with `yuz.dll`) are one flat colour, `#007F55`, on the rear fans, side fans, bottom fans and pump, and on the GPU Strimer at double that, `#00FEA9`: a static mint at half brightness.
  The 24-pin Strimer's is the only moving one.
- L-Connect re-applies whenever a wireless device re-joins: 808 `newDev` re-joins in that window (bottom fans 385, side fans 296), and 1,392 of the 2,737 re-applies follow one within 60 s.
- L-Connect's own state is inconsistent: its lighting settings (`device\...\8e0cc612...0`) still list the two groups gone since 2026-12-12 (`b1:10:dc:62:32:e1`, `c2:a7:d8:e5:66:e1`), and its per-group cache (`slv3\cache\*.set`) holds a static mint for the fan groups that the profile does not.

## 3. Every group is bound; nothing needs an adapter

The last full registry L-Connect logged (2026-12-22T07:10:58Z) and its live `BindingSet.Config` agree with `devices.toml`:

| Device | MAC | Master, channel, rx | LEDs | Fans, RPM |
|---|---|---|---|---|
| rear fans | c5:94:53:62:32:e1 | d6:13:7e:72:ab:3c, 8, 5 | 52 | 2, 1426 / 1846 |
| side fans | 32:d6:ee:72:ab:3c | d6:13:7e:72:ab:3c, 8, 7 | 52 | 2, 1418 / 1426 |
| GPU strimer | 4c:48:ef:72:ab:e1 | d6:13:7e:72:ab:3c, 8, 4 | 174 | - |
| bottom fans | 78:f3:ae:72:ab:3c | d6:13:7e:72:ab:3c, 8, 10 | 78 | 3, 1736 / 1724 / 1744 |
| 24-pin strimer | 81:fc:13:50:6c:e1 | d6:13:7e:72:ab:3c, 8, 9 | 132 | - |
| HS II S1 | 12:0e:e4:e5:66:e1 | d6:13:7e:72:ab:3c, 8, 8 | 24 | pump 3180 |

`bind_to_master` is true for all six, and each is still answering on RF today (`effect change` acknowledgements from every one in `Slv3.log`).
The 2026-12-14 inventory's "bottom fans, 24-pin Strimer and pump not bound" is out of date: all three were bound on 2026-12-15 (`data/lights-takeover-2026-12-16/report.md`).

So the bottom fans are static because L-Connect tells them to be, half the time: its second pass uploads a static colour to them (section 2).
They are bound, report their speeds, and take every upload; no hub or adapter is missing.
The side fans are the one group not in L-Connect's current lighting at all (no upload to them since 2026-12-22), so they hold whatever they were last given.
The bottom and side groups re-join far more often than the rest (385 and 296 a day against 3 for the rear fans), which reads as a weaker radio link at those two positions; it does not stop either from taking uploads.

## 4. Cyberpunk, with PodleIlluminate driving

Cyberpunk names no `[wireless] targets`, so it drives every device in `devices.toml`, both Strimers included; it already did before this branch.
This branch keeps the look and adds motion to the fans: the magenta bands travel round each ring five times faster (`aurora_drift` 0.07 to 0.34 turns/s), and the fans sit at 70% instead of 40% in a quiet room (`floor`), so the rings are bright and moving with no music playing.

`illuminate serve cyberpunk --dry-run --registry snapshot` on the PC, every packet decoded with L-Connect's `yuz.dll`, silence (no music):

| Device | Loop | Peak | Mean | Change per frame | Swing per LED over the loop |
|---|---|---|---|---|---|
| rear fans | 48 x 52, 2113 B | 104 | 52.6 | 4.67 | 37.0 |
| side fans | 48 x 52, 2129 B | 104 | 52.6 | 4.67 | 37.1 |
| GPU strimer | 48 x 174, 12031 B | 152 | 76.5 | 6.74 | 53.1 |
| bottom fans | 48 x 78, 4767 B | 104 | 52.6 | 4.68 | 37.2 |
| 24-pin strimer | 48 x 132, 7730 B | 152 | 76.5 | 6.75 | 52.9 |
| HS II S1 | 48 x 24, 792 B | 152 | 76.5 | 6.77 | 53.1 |

Before the change the fans peaked at 60 with a swing of 20 in silence.
`pytest tests/test_wireless_transport.py -k fits_device_cap` passes on the PC with `yuz.dll`: every profile fits every device at every tempo.
The GPU Strimer drops to 5-bit colour on its slowest tempo loops, as `effect.fit_loop` allows; the old profile already did at 70 bpm.
`tests/test_serve.py::test_cyberpunk_lights_and_moves_every_device_including_both_strimers` fails on the old profile and passes on this one.

## 5. Home Assistant

Every light and profile is controllable from Home Assistant, and nothing in the package names a profile or a device (`docs/home-assistant.md`):
lights for everything, the fans, the Strimers and the pump ring; a profile select; and a script that switches any one device by id.
New in `illuminate serve`: an on/off switch and brightness per group and per device (`POST /api/lights`, `lights` in `GET /api/state`), applied in the same in-place masters pass as before, so the switches reach the uploaded loops, survive profile switches, and allocate nothing per frame.

Proven:
- Home Assistant 2026.12.3, with the shipped package, against `illuminate serve --preview-only`: every light on/off and brightness, the light script on a device and on a group, the profile select, and the master light all changed the PC's state and read back in Home Assistant (16 of 16 checks).
- `.\scripts\lights.ps1 -Name cyberpunk -Host 0.0.0.0 -NoBrowser -DryRun -Registry snapshot` on the PC: the API answered on the LAN bind, every `POST /api/lights`, `/api/profile` and `/api/power` was accepted, and each re-rendered and re-uploaded the loop (dry run, no errors).
- A `select.select_option` on an unavailable select is skipped by Home Assistant without an error, so a scene keeps running when the PC is off.

Not proven: the captain's Home Assistant VM (VirtualBox NAT) reaching 192.168.0.7:8877.
From WSL the PC's LAN address is unreachable (WSL's own NAT), and the API answered on the WSL gateway address instead.
Windows Firewall's only inbound rules for this Python are "Public" profile, and the Wi-Fi is "Private", so the first real run may need the one-time firewall prompt allowed for private networks.

## 6. Keeping the lights on PodleIlluminate

L-Connect has to stay installed: it is the only thing that runs the fan and pump curves, and PodleIlluminate borrows its `yuz.dll` and `libusb-1.0.dll`.
`scripts/lights.ps1` already does the right thing - it stops L-Connect's service, its watcher and its app for exactly the length of a run, and starts back what it stopped - so the conflict ends whenever it is used; it was simply never run.
What is left for the captain, in order:

1. In L-Connect, tick **Lock bound devices** again, so `savedDevices.config` comes back (section 1); or run with `-Registry snapshot` after `illuminate inventory import` (`docs/inventory.md`).
2. Update the PC's project folder to this branch and reinstall (`.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`); the folder in use is still at commit `84c11ed` of 2026-12-16.
3. Start the lights with `.\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser` from a normal PowerShell and approve the one admin prompt.
   While it runs, L-Connect is stopped and cannot re-apply anything, so nothing changes the lights but PodleIlluminate and Home Assistant.
4. When Windows Firewall asks about Python, allow it on private networks.

Tradeoffs considered and not recommended:
- Disabling `LConnectService` and its watcher outright: no more conflict, but no fan or pump curve either while PodleIlluminate is not running, and L-Connect's watcher restarts a stopped service if only the service is stopped.
- Leaving L-Connect running and only reducing its effects: its `reapplyCurrentLighting` loop overwrites any upload within seconds, so the two can never share the devices.
- Starting `lights.ps1` at logon: it would keep the lights on PodleIlluminate across reboots, but needs an elevated scheduled task and decides the startup order, which is the captain's open call and out of scope here.

## What changed in the repo

- `POST /api/lights` and `lights` in `/api/state`: per-group and per-device on/off and brightness (`src/podle/control.py`, `src/podle/serve.py`), with a row per device in the control site.
- The Home Assistant package, renamed to `podle_illuminate.yaml` (Home Assistant refuses a package named `podle-illuminate`), with group lights, the light script, and a test that keeps it in step with the API.
- `scripts/lights.ps1 -Registry snapshot`, and a missing L-Connect registry now says why and how to recover.
- Cyberpunk: brighter, faster-moving fans; every device still driven.
