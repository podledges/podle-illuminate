# Fan inventory, 2026-12-14

Why: `devices.toml` was captured from L-Connect on 2026-10-29 and no longer matched the case.
`illuminate serve` refused to start at all because of it, which is what "the lights are quite cooked" looks like from here.

## What the hardware says now

Sources, all read-only: `C:\ProgramData\Lian-Li\L-Connect 3\slv3\config\savedDevices.config`
(written 2026-12-13 06:28), `BindingSet.Config`, and `logs\Slv3.log` for 2026-12-14.
L-Connect's service was running throughout; nothing was sent.

Three devices are bound to master `d6:13:7e:72:ab:3c` on channel 8, and the log shows the service driving exactly those three today:

| MAC | Fans | LEDs | LCD per fan | Reversed | rx_type |
|---|---|---|---|---|---|
| c5:94:53:62:32:e1 | 2 | 52 | yes, no | no, no | 5 |
| 32:d6:ee:72:ab:3c | 2 | 52 | yes, yes | yes, yes | 7 |
| 4c:48:ef:72:ab:e1 | - (GPU Strimer) | 174 | - | - | 4 |

Windows also enumerates three `SLV3TX_V1.6` sender dongles, three `SLV3RX_V1.6` receivers, and three
`TL-LCD Wireless-1.2` devices (`VID_1CBE&PID_0006`) - the fan LCD screens, newly cabled to the PC.

## What changed since 2026-10-29

| MAC | 2026-10-29 | 2026-12-14 |
|---|---|---|
| c5:94:53:62:32:e1 | 2 fans, 1 LCD | unchanged |
| 4c:48:ef:72:ab:e1 | GPU Strimer, 174 | unchanged |
| 32:d6:ee:72:ab:3c | 3 fans, 78 LEDs, 1 LCD | **2 fans, 52 LEDs, 2 LCDs** |
| c2:a7:d8:e5:66:e1 | 3 fans, 78 LEDs | **gone from the registry** (no log line since 2026-12-11) |
| 81:fc:13:50:6c:e1 | 24-pin Strimer, 132 | **gone from the registry** |
| 12:0e:e4:e5:66:e1 | HydroShift pump, 24 | **gone from the registry** |
| b1:10:dc:62:32:e1 | 2 fans, 52 LEDs | **gone**, last driven 2026-12-12 13:40 |

So four of the seven recorded devices are no longer bound, and one fan group changed shape, which is
consistent with fans being moved between hubs while the LCD cables were connected.

## How that maps to the seven fans in the case

The case holds 3 bottom, 2 rear (one with an LCD, one without) and 2 side fans.
The two bound fan groups account for four of them, and the bottom three are the group that is not bound:

- `c5:94:53:62:32:e1` = **rear**: two fans, and L-Connect has an LCD bound on the first of them only,
  which is the one physical pairing that is unique in the case.
- `32:d6:ee:72:ab:3c` = **side**: two fans, both with an LCD bound.
- the bottom three = `c2:a7:d8:e5:66:e1` by elimination, last seen as the only 3-fan group.
  Its identity is a deduction, not a reading: it cannot be confirmed while it is unbound.

**Unproven and still to confirm by eye**: that rear is rear rather than side, and which fan inside each
group each label names. Pick one fan in the control site, give it a colour, and see which fan answers.
The LED order within a group is still assumed segment-major (fan 0's 26 LEDs, then fan 1's).

## What was done about it

- `devices.toml` now lists what is really there, by position, with one label per fan.
  `b1:10:dc:62:32:e1` is deliberately not listed: the seven fans are already accounted for without it.
- The wireless output no longer refuses to run when a device is unbound. It drives what is bound,
  and reports the rest as unavailable, which the control site shows on the fans themselves.
- Getting the bottom fans, the 24-pin Strimer and the pump back needs them bound again in L-Connect.
  Nothing here can do that: binding commands (`0x12 0x10`) are ones we never send.
  Once they are bound, **Refresh devices** in the control site re-reads the registry and drives them,
  with no restart and no edit here: `devices.toml` already names them.
  The same refresh reports a device that has gone, and a group whose identity moved - which is what a
  plain fan swapped for one with a screen looks like, since the fan count does not change.
