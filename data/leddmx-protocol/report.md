# LED DMX protocol notes

## 2026-11-26: LED LAMP controller family identified

The phone app reports the controller family as `LED DMX`.

Public implementations describe advertisements such as `LED DMX`, `LEDDMX`, and `LED-DMX`.

The BLE service UUID is `0000ffe0-0000-1000-8000-00805f9b34fb`.

Commands are written without response to characteristic `0000ffe1-0000-1000-8000-00805f9b34fb`.

Power, solid colour, brightness, and built-in patterns use nine-byte frames beginning with `0x7B 0xFF` and ending with `0xBF`.

Byte 2 is the opcode, bytes 3 to 7 are its payload, and unused payload bytes are `0xFF`.

The MIT-licensed [XTimt/LEDDMX](https://github.com/XTimt/LEDDMX) implementation reports `gbr` channel order for its tested LEDDMX-00 controller.

The Apache-2.0-licensed [Rishi-Goyal/led-hue-cycle](https://github.com/Rishi-Goyal/led-hue-cycle) implementation reports `rbg` channel order for its tested LEDDMX-03 controller.

PodleIlluminate therefore makes channel order configurable and automatically selects `rbg` for LEDDMX-03 advertisements and `gbr` otherwise.

Many controllers in this family accept only one Bluetooth client, so a phone-held LED LAMP connection is reported without attempting to evict or disconnect it.

Bleak is MIT-licensed and provides the Windows Bluetooth LE transport.

No GPL implementation was used or copied.

## 2026-11-26: frames PodleIlluminate emits

These are the only two frames the shipped colour-control path writes, and they are the byte contract `tests/test_leddmx_output.py` asserts against.

Both opcodes come from the nine-byte command set shared by the two cited implementations above; neither has been confirmed against the physical controller yet, because the live connection attempt below was rejected.

Power on, opcode `0x04`, subcommand `0x03`, remaining payload unused:

```
7b ff 04 03 ff ff ff ff bf
```

Solid colour, opcode `0x07`, three channel bytes in the controller's own order, then `0x00` and one unused byte:

```
7b ff 07 <c0> <c1> <c2> 00 ff bf
```

The channel order is the per-model split recorded above: `<c0> <c1> <c2>` is green, blue, red for LEDDMX-00 (XTimt/LEDDMX) and red, blue, green for LEDDMX-03 (Rishi-Goyal/led-hue-cycle).

So pure red `(255, 0, 0)` is `7b ff 07 00 00 ff 00 ff bf` on a `gbr` controller and `7b ff 07 ff 00 00 00 ff bf` on an `rbg` one.

## 2026-11-26: live discovery

A Windows Bleak scan found `LEDDMX-03-2DC9` at `41:42:10:B3:2D:C9`.

A read-only connection attempt was rejected with Windows error `-2147024838`, which is consistent with the LED LAMP phone app holding the controller's single BLE connection.

PodleIlluminate did not try to disconnect the phone and did not send a colour command.
