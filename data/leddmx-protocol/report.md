# LED DMX protocol notes

## 2026-11-26: LED LAMP controller family identified

The phone app reports the controller family as `LED DMX`.

Public implementations describe advertisements such as `LED DMX`, `LEDDMX`, and `LED-DMX`.

The BLE service UUID is `0000ffe0-0000-1000-8000-00805f9b34fb`.

Commands are written without response to characteristic `0000ffe1-0000-1000-8000-00805f9b34fb`.

Power, solid colour, brightness, and built-in patterns use nine-byte frames beginning with `0x7B 0xFF` and ending with `0xBF`.

The MIT-licensed [XTimt/LEDDMX](https://github.com/XTimt/LEDDMX) implementation reports `gbr` channel order for its tested LEDDMX-00 controller.

The Apache-2.0-licensed [Rishi-Goyal/led-hue-cycle](https://github.com/Rishi-Goyal/led-hue-cycle) implementation reports `rbg` channel order for its tested LEDDMX-03 controller.

PodleIlluminate therefore makes channel order configurable and automatically selects `rbg` for LEDDMX-03 advertisements and `gbr` otherwise.

Many controllers in this family accept only one Bluetooth client, so a phone-held LED LAMP connection is reported without attempting to evict or disconnect it.

Bleak is MIT-licensed and provides the Windows Bluetooth LE transport.

No GPL implementation was used or copied.

## 2026-11-26: live discovery

A Windows Bleak scan found `LEDDMX-03-2DC9` at `41:42:10:B3:2D:C9`.

A read-only connection attempt was rejected with Windows error `-2147024838`, which is consistent with the LED LAMP phone app holding the controller's single BLE connection.

PodleIlluminate did not try to disconnect the phone and did not send a colour command.
