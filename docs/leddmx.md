# LED DMX Bluetooth output

`illuminate-leddmx` controls Bluetooth LE lights advertised as `LED DMX`, `LEDDMX`, or `LED-DMX` and normally configured with the LED LAMP phone app.

The output reduces each rendered PodleIlluminate frame to one average solid colour because this controller family exposes whole-light colour commands rather than the Lian Li per-LED loop upload protocol.

## Discover the controller

Run a read-only scan before trying to connect.

```bash
illuminate-leddmx scan
```

Many LED DMX controllers allow only one Bluetooth client at a time.

If the phone app already holds the connection, PodleIlluminate reports that the controller is unavailable and does not try to disconnect the phone.

Fully close LED LAMP only when you want PodleIlluminate to take control.

## Run a profile

Dry-run validates profile rendering without opening Bluetooth.

```bash
illuminate-leddmx run sakura-music --duration 10
```

Add `--send` to connect and send at up to five colour updates per second.

```bash
illuminate-leddmx run sakura-music --send
```

Use `--address` when more than one matching controller advertises.

Use `--name` for a different advertised prefix.

The default `auto` channel order uses `rbg` for an advertised LEDDMX-03 model and `gbr` otherwise.

Use `--color-order` to override detection if a pure colour maps to the wrong channels.

Stopping the command disconnects only PodleIlluminate's own Bluetooth client and leaves the light on its last colour.

## Protocol references

The command framing and FFE0/FFE1 UUIDs are corroborated by the MIT-licensed [XTimt/LEDDMX](https://github.com/XTimt/LEDDMX) project and the Apache-2.0-licensed [Rishi-Goyal/led-hue-cycle](https://github.com/Rishi-Goyal/led-hue-cycle) project.

Bluetooth access uses the MIT-licensed [Bleak](https://github.com/hbldh/bleak) library.
