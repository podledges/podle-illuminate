# Protocol notes

Findings about how L-Connect 3 (v2.1.29) drives the wireless devices. Newest first.

## 2026-12-28: checks before building the cooling dry run (nothing was sent)
Read from the decompiled `slv3.dll` 1.5.0.146 and L-Connect's saved files.
- Pump code 0 is full speed: `RFController.SetH2SAioPumpSpeed` maps 3200 rpm to `90 - 200 * 0.45 = 0` and 1600 rpm to 1590.
- The status request is `[0x10, pages, 0, 0]` padded to 64 bytes, sent to the RX dongle; bytes 2-3 carry a fan speed only with motherboard sync on (`MasterDevice.GetDev`).
  The reply is read in pieces of up to 64 bytes, 434 bytes per page.
- **The fan slot moves with L-Connect's saved order.**
  `MasterDevice.SyncPwm` counts every bound device in list order.
  `savedDevices.config` now lists the pump first (pump, GPU Strimer, rear, side, 24-pin, bottom), which gives rear/side/bottom 3/4/6, not the 2/3/5 of the 2026-12-15 order.
  Neither is proven; only a capture of L-Connect's own packets is.
- WinUSB is for a device used by a single application ([Microsoft](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/winusb-considerations)), so no watchdog can write to the dongle while a hung process holds it.

## 2026-12-25: the registry file exists only while L-Connect's device lock is on
- `slv3\config\savedDevices.config` is written only by `RFController.LockDevice(true)` ("Lock bound devices" in L-Connect) and deleted by `LockDevice(false)`.
- `MasterDevice` calls `LockDevice(false)` itself when its locked list holds no device on the current master.
  On 2026-12-22T07:10:58Z the dongle re-enumerated, briefly reported master `01:18:cc:e5:66:e4` (an unused dongle) instead of `d6:13:7e:72:ab:3c`, and the file was deleted.
- The bindings survive it: L-Connect keeps driving all six devices, and only the file is gone.
- L-Connect re-applies its whole lighting state every few seconds (`reapplyCurrentLighting`, median 5 s apart), uploading the profile's effect and then a static colour to the fan groups and pump; that alternation is what looks like two programs fighting.
- Detail and evidence: `data/ha-control-cyberpunk-2026-12-25/report.md`.

## 2026-12-16: RX status reply parser, offline only (`src/podle/wireless/status.py`)
- Built from `MasterDevice.RefreshList` and `GetDev`; no device was opened and no request was sent.
- Request `[0x10, pages, 0, 0]` padded to 64 bytes; bytes 2-3 stay zero because they ask the receiver to sync fan PWM.
  It is still a USB write to the RX, so any live use needs its own approval.
- Reply byte 1 is the device count the receiver knows, not the records sent: one page holds 10, so a count above 10 needs a wider re-read (vendor reads 434 bytes per page).
- Bytes 2-3 are the receiver firmware when byte 2's high bit is set, otherwise a fan-sync ratio.
- Tachs: the high nibble of each tach's high byte is flags (sync line, MB light sync, PWM line, FG on the first; RF version on the third and fourth), so the RPM is that byte masked by `0x0f`, then the low byte.
- The vendor replaces an all-zero PWM with 100 when the first fan spins; the parser keeps the raw zeros.
- Fan count >= 10 means an INF fan is attached on the right; subtract 10 for the fan count.
- Device clock (bytes 14-17, big-endian, 0.625 ms ticks) is the only freshness signal we trust.
  How the receiver caches records, and when the clock wraps or restarts, is not yet measured; `ClockTracker` bounds are provisional.

## 2026-10-29: ✅ hardware test 1 passed (pump ring)
- `--find-master`: dongle [0] = `d6:13:7e:72:ab:3c` (master, fw 16). [1] = `01:18:cc:e5:66:e4` and [2] = `f9:8d:87:e5:66:e4` are not used by our devices.
  The dongle order comes from libusb enumeration and **may change after a replug**, so always pick the dongle by MAC, not by index.
- We uploaded #5CE1E6 × 0.5, sent as (44,112,112): 30 frames, 54 ms, 13 B compressed, 5 RF sends / 20 USB packets.
  It went **out in 100 ms** (70 ms of that is L-Connect's built-in pauses).
- The user confirmed: **the pump ring turned ice cyan, and nothing else changed** (no other lights, no change in fan or pump sound).
- So the packet format, channel 8, rx_type = LcdGroup, RGB order, and the yuz encoding are all confirmed on hardware.
- Restore: on restart, L-Connect logged `effect change:12:0e:… 0 65 66 fd => 1 5f 1a 60`. That is **our** effect index,
  reported back by the device, which confirms the device stored our upload. L-Connect then re-uploaded its own effect
  (`1 56 a0 72`, then `1 63 70 51`) within a few seconds. Restore works with no manual steps beyond restarting the services.
- The service must be running for L-Connect to drive the devices. The app alone logged nothing.

## 2026-10-29: transport (first written as dry-run only)
- **Three RF sender dongles** are present (0416:8040 ×3). Each is a CH hub (1A86:8091) with RX on port 2 and TX on port 3.
  Which one is the master `d6:13:7e:72:ab:3c` is unknown. `--find-master` asks each one with the read-only `0x11` query
  (`MasterDevice.QuerryMasterMac`). The reply is `[0x11, mac×6, clock×4 (×0.625 ms), fw×2]`, read from EP 0x81.
- Writes go to EP 0x01 with a 100 ms timeout (`WinUsb.InitRFDev`, `RfSend`), using L-Connect's bundled `libusb-1.0.dll` through pyusb.
- Services: `LConnectService` and `LConnectServiceWatcher`. Stop the watcher first.
- Commands we must never send (seen in `MasterDevice`):
  - `0x12 0x15` (SaveConfig broadcast)
  - `0x12 0x12` (select)
  - `0x12 0x23` (close wifi)
  - `0x12 0x24` (MB sync)
  - `0x12 0x29` (wireless theme)
  - `0x12 0x21` / `0x12 0x22` (AIO info and pictures)
  - `0x16` (close USB)
- Test plan: `data/hardware-test-1/report.md`.

## 2026-10-29: offline encoder built (`src/podle/wireless/`)
- `yuz.py`: ctypes wrapper around L-Connect's `yuz.dll`. **All 7 saved effects decode, and re-encode
  byte-identical** (`tests/test_wireless_encoder.py`, fixtures in `tests/fixtures/effects/`).
- Confirmed loop layout: `[frame][led][rgb]`, in RGB order. Brightness is baked into the values (the saved Glacier
  effect stores (1,12,5) for the colour (15,99,40)). The saved effects are 400 frames at 54 ms each, about 21.6 s per loop.
- `packets.py`: header, data and USB packet builders, plus `upload_plan()`, which reproduces L-Connect's header repeats
  and delays. Only `0x12 0x20` effect packets can be built.
- **Size budget (12,288 bytes compressed):**
  - 300 smooth 8-bit frames on the 174-LED GPU Strimer = 13,020 bytes. **Too big.**
  - Quantising to 6 bits (`effect.quantize_`) = 1,837 bytes. Use it by default.
  - Whole-strip beat-pulse loops are 177–676 bytes (30–120 frames), which is 1–4 data payloads.
- **Upload cost:**
  - A small pulse loop is about 4 header sends + 2 data sends = 24 USB packets, with at least 70 ms of fixed delays.
  - All 7 devices one after another is roughly 0.5–1 s, an estimate that still needs hardware measurement.
  - `BROADCAST_MAC` might allow one upload for all devices, but `led_num` differs per device. Untested.

## 2026-10-29: decompiled (`decompiled/`, ilspycmd 11.2)

### Verdict
- **The UDP server is dead code.** `slv3.UdpServer` (port 61447, commands 101–105) is never started. Nothing
  references `StartServer`, and the port isn't listening. We can't drive devices through L-Connect.
- **There is no per-frame streaming for the wireless RGB.** `SetFrameRate` and the frame queue are for the LCD screens only.
  Lighting works by uploading a compressed loop to each device, which plays it by itself.
- **Recommended approach: our own Python driver for the RF sender dongle, uploading loops.** L-Connect (app + service)
  must be stopped while it runs, because both would claim the WinUSB device.
- **Audio reactivity = tempo-synced loops.** Detect the BPM and energy, render a loop whose period matches the beat, and
  re-upload when the music changes (every few seconds, or on a drop). Instant per-beat reaction depends on
  upload latency, which we haven't measured yet.

### USB
- RF **sender** (we send to this): VID 0x0416 / PID 0x8040, or VID 0x1A86 / PID 0xE304. WinUSB via LibUsbDotNet.
- RF **receiver**: VID 0x0416 / PID 0x8041, or VID 0x1A86 / PID 0xE305.
- USB packets are 64 bytes. `WinUsb.RfSend(byte[64])`.

### RF framing (`MasterDevice.SendRfData`)
A 240-byte RF payload is split into 4 USB packets: `[0x10, seq(0..3), channel, rx_type, 60 bytes payload]`.

### Effect upload (`MasterDevice.SyncRgbData`)
For each device whose `effect_index` changed, the compressed data is sent as 240-byte RF payloads:
- Bytes 0–1: `0x12 0x20`.
- Bytes 2–7: device MAC, or `FF×6` to broadcast.
- Bytes 8–13: master MAC.
- Bytes 14–17: `effect_index`, 4 bytes. A new value triggers a re-upload.
- Byte 18: packet index.
- Byte 19: total packets + 1.
- **Packet 0 (header):**
  - Bytes 20–23: compressed length (big-endian).
  - Bytes 25–26: `total_frame` (big-endian).
  - Byte 27: `led_num`.
  - Bytes 32–34: interval, as integer ms (big-endian) followed by a fractional byte.
  - Bytes 35–36: sub_interval.
  - Byte 37: `isOuterMatchMax`.
  - Bytes 38–39: `total_sub_frame`.
  - The header is sent 4 times, with 20 ms sleeps between sends.
- **Packets 1..n:** 220 bytes of compressed data each.
- Afterwards: `await Task.Delay(10)`.
- Compressed size cap: `MasterDevice.LzoMaxRgbDataLen = 12288` bytes, so at most 56 data packets.

### Compression (`Util`)
- `yuz.dll` (native, cdecl):
  - `uint TuzEnc(byte[] input, int inputLen, byte[] out)`
  - `void TuzDec(byte[] comp, int compLen, int origLen, byte[] out)`
- Before compressing, the frames are flattened as `[frame][led][rgb]` (`Util.GetRgbData`). `DecYuz` reshapes the output to `[frame, 3, led]`.
  Callable from Python with `ctypes.CDLL(r"C:\Program Files\Lian-Li\L-Connect 3\yuz.dll")`. It's 64-bit, which matches our Python.
- Round-trip test: decode the existing `slv3\config\*.effect` files and check that re-encoding them matches.

### Device registry (`slv3\config\savedDevices.config`)
- Master MAC `d6:13:7e:72:ab:3c`, RF channel 8. `rx_type` = the device's `LcdGroup` (1–7).
- LED counts:

  | Device | LEDs | Notes |
  |---|---|---|
  | HS II (pump) | 24 | |
  | StrimerW 81:fc (24-pin) | 132 | |
  | StrimerW 4c:48 (GPU) | 174 | |
  | TL 2-fan groups | 52 | 26 per fan |
  | TL 3-fan groups | 78 | 26 per fan |

- Some fans have `IsReverse` set, which flips the LED order per fan.

### ⚠ Safety
- The **same RF link also carries fan and pump PWM**. Our driver must only ever send effect packets (`0x12 0x20`).
  Never send PWM or bind commands.
- While L-Connect is closed, **its fan and pump curves stop updating**. The fans and pump keep their last PWM
  (the pump was at 117/255). Before using our wireless output, confirm the fixed speeds are safe under gaming load, or add our own
  curve later.

## 2026-10-29: first pass (reflection only, no decompilation yet)

### Data on disk (`C:\ProgramData\Lian-Li\L-Connect 3\`)
- `profile\<hash>`, `settings\<name>`: gzip-compressed JSON. A profile holds `DeviceList` (MAC, name,
  `ProductType`, `FanCount`) + `MergeLightingSetting` (`Mode`, `Colors[]`, `Speed`, `Brightness`, `Direction`).
- `slv3\config\<mac-no-colons>.effect`: plain JSON for each wireless device, containing the effect that was
  last uploaded. Fields: `effect_index` (4 bytes, base64), `total_frame` (e.g. 400), `interval` (ms per frame, e.g. 54),
  `led_num`, and `data` (base64 of yuz-compressed RGB frames).
- `slv3\config\BindingSet.Config`: the order of the bound devices. `savedDevices.config`: device registry.
- `logs\Slv3.log`: logs every effect change as `effect change:<mac> <old idx> => <new idx> SDK:<idx>`.
- Backup: `backups/lconnect-2026-10-29/`.

### Key point: the wireless devices play pre-rendered loops
The PC renders `[frames, leds, 3]` RGB, compresses it with `yuz.dll`, and uploads it over RF. The device
firmware then loops it by itself. There is no obvious per-frame streaming mode for wireless.
For audio reactivity, this means we either (a) re-upload short loops repeatedly, which is limited by RF upload
time, or (b) find a direct or streaming command. This is the open question.

### Relevant code (`C:\Program Files\Lian-Li\L-Connect 3\`, .NET Framework 4.7.2)
`lianli.slv3.dll`:
- `slv3.RFController.SetLightEffect(string macstr, byte[] effectData, int frameNum, int PlaybackRate)`:
  the per-device upload entry point. There is also an overload that takes `byte[,,]`.
- `slv3.MasterDevice.SendRfData(byte channel, byte rx, byte[] RFdata, bool syncClock)` and `SyncRgbData(bool syncAll)`.
- `slv3.WinUsb`: the USB RF sender (LibUsbDotNet/WinUSB). Methods: `GetRFSender()`, `RfSend(byte[])`,
  `Send(CmdType, byte[], bool)`, `GetBaseCmdBuf(byte cmd, ref long t)`, `SetFrameRate(byte)`, `SendHeartBeat()`, and
  `ClearFrameQueue()`/`IsFrameQueueEmpty()`. The frame queue suggests buffered streaming. Investigate.
- `slv3.Util.CompressYuz(byte[] rgb, int totalFrame, int interval)`, `DecYuz(byte[] code, int frameNum, int ledNum)`,
  and `GetRgbData(byte[,,], total_frame, led_num)` (flattening order). These wrap the native `yuz.dll`.
- `slv3.UdpServer.SaveEffect(byte[] recData)` / `SaveEffectFile()`: **L-Connect listens for effects over UDP.**
  This could be an inbound integration point. We need its port and packet format.
- `slv3.OpenRGBController`: L-Connect acts as an OpenRGB SDK *client* (TCP, `BuildUpdateLEDsPacket`, `SetDirectMode`,
  `StartOpenRgb`/`KillOpenRgb`). It probably drives motherboard or other-brand RGB through OpenRGB. This is not an
  inbound API, but it shows L-Connect can push per-frame data into OpenRGB.
- `slv3.LightingEffectUtil.SetAllEffect(...)`, `StopLightEffect(uid)`, and `FrameManager` (frame sync across devices).

### Next
1. Decompile `lianli.slv3.dll` + `slv3.models.dll` (ilspycmd) into `decompiled/` (git-ignored). Read `UdpServer`
   (port and format), `WinUsb` (USB VID/PID, command bytes, frame queue), `Util.CompressYuz` (P/Invoke signature),
   and `RFController.SetLightEffect`.
2. Decide between: (a) the UDP server, which keeps L-Connect running and is the safest; (b) our own WinUSB driver, which
   requires L-Connect to be closed; (c) uploading loops through L-Connect's files.
3. Estimate the upload time for a short loop. That sets the audio reaction latency.

## 2026-10-29: pictures, labels, cooling (static) → `data/lcd-pictures-cooling/report.md`
- The pump is `dev_type` 11, so the H2S pump table applies (1600–3200 rpm = codes 1590…0).
- `0x12 0x22` picture framing is documented there.
  It is unreachable in L-Connect and would deadlock if called.
- Custom pictures officially go over USB (`0x1CBE:0xA034`, "advanced mode"), not RF.
- Fan PWM is bytes 17–20 of the bind packet `0x12 0x10`.
  Never send PWM 6.
- Sequenced-command ack: status record byte 40 (`cmd_seq`).
  The 42-byte record layout is in that report.
- Other sequenced commands seen in `SyncControlInfo`: `0x12 0x16` (reboot LCD), `0x12 0x19` (AIO switch to wireless theme), `0x12 0x26`/`0x27` (light switches), `0x12 0x28` (send colours).
  Never send any of them.
