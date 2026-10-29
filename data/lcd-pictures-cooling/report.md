# HS II S1 LCD pictures, LCD labels, and wireless cooling control

Static analysis only (2026-10-29), against L-Connect 3 v2.1.29. No packets were sent.
Sources:
- `decompiled/lianli.slv3/slv3/` (`MasterDevice.cs`, `RFController.cs`, `RfDevice.cs`, `RF_CMD.cs`), from the earlier decompile.
- `L-Connect.Core.dll`, `L-Connect-Service.exe` and `lianli.lcd207.dll`, newly decompiled with ilspycmd 11.2 into `C:/Users/ayden/AppData/Local/Temp/podle-decomp/` (outside the repo).
- `C:/ProgramData/Lian-Li/L-Connect 3/`, read-only: `slv3/config/savedDevices.config`, the gzip JSON under `device/`, `logs/`, and `hydroshift-ii-lcd-s/wireless-template/`.
- A read-only `Get-PnpDevice` listing.

Builds on `data/hydroshift-lcd/report.md` and `data/wireless-protocol/report.md`.

## Summary
- Pump type resolved: the pump reports `dev_type` 11 (`WaterBlock2`), so L-Connect uses the H2S pump-speed table (1600–3200 rpm, codes 1590…0).
- RF pictures (`0x12 0x22`): the code exists, but nothing calls it, and as written it would hang L-Connect's RF loop.
  There is no firmware evidence either way.
  Confidence that it works on the S1: low, about 25%.
- The official custom-picture path is USB, not RF.
  It is "advanced mode", which uses an H2S USB LCD device (VID `0x1CBE`, PID `0xA034`, 480×480, JPEG/PNG/H.264).
  That device is not present on this PC.
- LCD labels are drawn by the firmware.
  No packet field carries text.
  You can recolour them or drop whole pages, but you can't rename them.
- Cooling: L-Connect does not cap fans below 100%.
  It clamps the pump to 1600–3200 rpm, and 3200 rpm is code 0, the fastest value in the table.

## 1. Custom pictures

### Confirmed from code: the RF path (`0x12 0x22`, `RF_CMD.RF_SendPic` = 34)
- Entry point: `RFController.SendAioPic(mac, imgData)`.
  It rejects anything over 20,480 bytes, then sets `aio_send_image` and `imageData` on the device.
- Sender: `MasterDevice.SendAioInfo()`, in the 1 s block of `Run()`.
  It sends `0x12 0x21` first, then streams the queued picture.
- RF bytes in each chunk:
  - 0–1: `0x12 0x22`.
  - 2–7: pump MAC.
  - 8–13: master MAC.
  - 14: target rx_type.
  - 15: target channel.
  - 16: 0.
  - 17: `targe_cmd_seq` (device `cmd_seq` + 1).
  - 18: chunk index, or `0xFF` for the final packet.
  - 19–238: 220 data bytes.
- Up to 94 chunks.
  The 220-byte buffer is reused, so a short last chunk carries stale bytes.
- Terminator: chunk index `0xFF`, with bytes 19–20 holding the total image length (big-endian).
- Handshake: each chunk is re-sent every 2 ms until the status record's byte 40 (`cmd_seq`) equals the target.
- Image format: never defined, because no caller builds `imgData`.

### Confirmed from code: unreachable and broken
- Only `lianli.slv3.dll` contains `SendAioPic`, checked with ASCII and UTF-16 greps over every `.dll`, `.exe`, `.js` and `.json` in the install.
- No UI path, flag or model check leads to it.
- `cmd_seq` is only refreshed by `RefreshList()`, which runs on the same thread that spins in `SendPicDataOnce`.
  The other refresher, `GetRFList`, is only reached from `GetRFListNoLock`, which is never called.
  So a call would hang the RF loop, flooding chunk 0.

### Confirmed from code: the official path is advanced mode over USB
- `IsAdvanceMode` hands the LCD to `HydroShiftIILCDController` → `lcd207.H2SController` / `WinUsbH2S`.
- `H2SSDK.DevType` = 11, and the USB device is paired with the RF device by MAC.
- USB IDs: `0x1CBE:0xA034`.
  `CmdType` includes `PushJpg` = 101, H.264 play, and `SetPumpSpeed` = 97.
  Canvas 480×480.
- That device is absent here (PnP listing and service logs), and the saved config has `IsAdvanceMode: false`.

### Inferred
- Custom pictures need the pump's USB LCD link.
  RF mode is limited to the 13 built-in designs.
- The 20 KB RF limit suggests a JPEG, as on the USB path.
- No RF picture capability bit is visible (`RFVer` 0, `fans_type` `[0,0,0,34]`).
- Confidence that `0x12 0x22` works: about 25%.

### Smallest safe test (needs OK)
1. Read-only RX status poll (`0x10, page`) to log the pump's record byte 40.
2. One `0x12 0x22` chunk 0 (220 bytes of a tiny JPEG, `cmd_seq` + 1), sent once, then poll for 2 s for the echo.
   It has no pump field.
   Recovery is restarting L-Connect.
3. Only if it echoes: a full 2–5 KB image plus the `0xFF` terminator, waiting for each ack.

## 2. Labels

### Confirmed from code
- `aio_param` has no text field.
  The labels ("WATER", "PUMP", "RPM", "°C", "CPU", "GPU") are firmware-drawn (`wireless-template/0.png`).
- Controllable:
  - Label colour: bytes 13–16, ARGB.
  - Value colour: bytes 17–20.
  - Unit colour: bytes 21–24.
  - Page toggles: bytes 7–12.
  - Seconds per page: byte 6.
  - Design: byte 27.
- Disabling bytes 8–11 removes the CPU/GPU pages entirely.

### Inferred / untested
- Whether the firmware honours label alpha 0, and what all toggles at 0 shows.
  Keep pump code ≤ 330 in any such test.

## 3. Cooling

### Confirmed from code: fans
- PWM rides in `0x12 0x10` bytes 17–20 (4 slots), sent when a slot differs by more than 5 from the reported PWM, checked every 1 s (`MasterDevice.SyncPwm`).
- The same packet carries rx_type, channel and slave index, so a wrong value would rebind the device.
- Curve → rpm → duty:
  - `TLV2Fan120LCD`: `0.0586·rpm − 11.34`, so 1900 rpm = 100%.
  - TL LED: rpm / 2600.
- Duty is then mapped 0–100 → 0–255 and constrained to 0–255.
- Minimum duty: 10% (TL LCD), 11% (TL LED), and 5% when the curve asks for 0 rpm.
  No cap below 100%.
- Per device, not per fan: all 4 slots get the same duty.
- PWM 6 is replaced by 0 (the motherboard-sync sentinel).
  Motherboard RPM sync disables the curves.
- Current curves: LCD groups reach 1900 rpm at 90 °C, G4 reaches 2600.
  The last saved PWM was 183–191 (72–75%).

### Confirmed from code: pump
- Speed is only in `0x12 0x21` bytes 28–29.
  `dev_type` 11 → `SetH2SAioPumpSpeed`, clamped to 1600–3200 rpm (codes 1590…0).
  The UI limits are the same.
- Current curve: water temperature, 3200 rpm at 34 °C.
  Measured 3180 rpm.

### Inferred
- Codes above 1590 are never sent by L-Connect and are unknown.
  Never send them.
- Floor: 1600 rpm.
  For cooling, keep `MAX_SAFE_PUMP_CODE` = 330 and default to code 0–90 under load.
- With L-Connect stopped, the pump and fans hold their last values.

### Tests (need OK)
1. Raise the L-Connect curves to max speed (no packets from us).
2. Our pump sender with `pump_code` 0.
3. Fan PWM from us only after diffing against a captured L-Connect `0x12 0x10` packet.

## 42-byte device status record (`MasterDevice.RefreshList`)
Records start at byte 4 of the reply to the RX query `[0x10, page, fg_hi, fg_lo]`.
- 0–5: device MAC.
- 6–11: master MAC.
- 12: channel.
- 13: rx_type.
- 14–17: clock.
- 18: `dev_type`.
- 19: fan count.
- 20–23: effect_index.
- 24–27: `fans_type` (for a pump, [3] = water °C).
- 28–35: rpm ×4, with flag nibbles packed in.
- 36–39: PWM ×4.
- 40: `cmd_seq`.
- 41: `0x1C`.
