# HydroShift II wireless LCD (HS II S1)

Source: `decompiled/lianli.slv3/slv3/` (`MasterDevice.SendAioInfo`, `RFController.SetAioParams`, `SetAioThemeIndex`, `SendAioPic`).

## What the PC can control
The wireless LCD-S does not stream pictures from the PC.
It renders one of 13 built-in designs stored on the pump.
L-Connect keeps their thumbnails in `C:/ProgramData/Lian-Li/L-Connect 3/hydroshift-ii-lcd-s/wireless-template/0.png`–`12.png`.
The PC sends one 32-byte block (`aio_param`) that picks the design, colours, brightness and the numbers to show.

## Packet
RF payload (240 bytes), sent through the same `0x10` USB framing as effects:

| RF bytes | Value |
|---|---|
| 0–1 | `0x12 0x21` |
| 2–7 | pump MAC |
| 8–13 | master MAC |
| 14 | target rx_type |
| 15 | target channel |
| 18–49 | `aio_param[0..31]` |

## `aio_param` layout (`RFController.SetAioParams`)
| Byte | Meaning |
|---|---|
| 0 | CPU temp (L-Connect caps at 99) |
| 1 | CPU load % (cap 99) |
| 2 | GPU temp (cap 99) |
| 3 | GPU load % (cap 99) |
| 4–5 | fan speed, big-endian |
| 6 | loop interval: seconds per page |
| 7 | show pump temp (display toggle) |
| 8–12 | show CPU temp, CPU load, GPU temp, GPU load, fan speed |
| 13–16 | label colour ARGB |
| 17–20 | value colour ARGB |
| 21–24 | unit colour ARGB |
| 25 | LCD brightness (default 80) |
| 26 | 1 (0 after `SetAioThemeIndex`) |
| 27 | design index 0–12 |
| 28–29 | **pump speed code**, big-endian: lower = faster |
| 30 | rotation |
| 31 | 0 |

## Pump speed safety
Bytes 28–29 set the pump speed, so every LCD update also sets the pump speed.
L-Connect has two tables:
- `SetAioPumpSpeed`: 1600–2500 rpm → code 1500…10.
- `SetH2SAioPumpSpeed`: 1600–3200 rpm → code 1590…0.

It is not confirmed which one the HS II uses.
The pump was measured at 3129 rpm, which only the second table covers.
In both tables a lower code means a faster pump.
Our code only allows codes ≤ 330, which is ≥ 2800 rpm in the H2S table and ≥ about 2340 rpm in the other.
That can only make the pump run fast, never slow.
The default is code 90 (3000 rpm in the H2S table).
The guard is `podle.wireless.aio.MAX_SAFE_PUMP_CODE`, and the transport rejects anything above it.

## Current user settings (from the L-Connect profile)
Design 0, brightness 100, rotation 0, page interval 2 s.
Showing CPU temp, CPU load, GPU temp, GPU load and pump temp; fan speed hidden.
All text white.

## Custom pictures
`RFController.SendAioPic(mac, jpeg ≤ 20480 bytes)` → `0x12 0x22` chunks of 220 bytes, each acknowledged through `cmd_seq`.
Nothing in L-Connect 3 v2.1.29 calls it, so firmware support is unknown.
It also needs the acknowledgements, which are read from the RX dongle.
Not attempted yet.
