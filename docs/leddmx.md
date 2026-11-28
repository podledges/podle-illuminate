# LED DMX Bluetooth output

`illuminate-leddmx` controls Bluetooth LE lights whose advertised name starts with `LEDDMX` once spaces and hyphens are stripped, normally configured with the LED LAMP phone app.

This output is reachable only through `illuminate-leddmx`; `illuminate run --output` does not offer it.

The output reduces each rendered PodleIlluminate frame to one average solid colour because this controller family exposes whole-light colour commands rather than the Lian Li per-LED loop upload protocol.

## Discover the controller

Run a read-only scan before trying to connect.

```bash
illuminate-leddmx scan
```

Many LED DMX controllers allow only one Bluetooth client at a time.

The controller keeps advertising while the phone app holds it, so `scan` still lists it and the refusal only appears when `--send` tries to connect.

PodleIlluminate reports that refusal and never disconnects the phone.

An empty scan means something else: this PC's Bluetooth is off or absent, the controller has no power, or it is out of range.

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

The default `auto` channel order uses `rbg` for an advertised LEDDMX-03 model and `gbr` otherwise.

Use `--color-order gbr` or `--color-order rbg` to override detection if a pure colour maps to the wrong channels.

## Leave unplugged hardware out of the colour

The averaged colour covers every device in `devices.toml` by default.

Repeat `--exclude` with a device name, role, or kind to drop hardware that is unplugged, so it cannot wash out the average.

```bash
illuminate-leddmx run sakura-music --exclude "<fan group>" --send
```

Replace `<fan group>` with the group you actually unplugged.

`devices.toml` declares two three-fan groups: `TL W_G4` has no LCD screens and `TL W_LCDG6` has them, so tell them apart by whether the fans you removed had screens.

Naming the wrong group is not caught, because both still exist in `devices.toml`: the theme renders a colour for the unplugged group whether or not it is powered, so that colour keeps steering the average while the lit group you excluded stops contributing.

The colour therefore looks plausible either way.

The ready banner lists the groups left in the average, so check it against the fans you can actually see lit.

An `--exclude` value that matches no device is an error rather than a silent no-op.

Stopping the command disconnects only PodleIlluminate's own Bluetooth client and leaves the light on its last colour.

## Protocol references

The frames PodleIlluminate emits, the per-model channel-order evidence, and the live discovery result are recorded in `data/leddmx-protocol/report.md`.

The command framing and FFE0/FFE1 UUIDs are corroborated by the MIT-licensed [XTimt/LEDDMX](https://github.com/XTimt/LEDDMX) project and the Apache-2.0-licensed [Rishi-Goyal/led-hue-cycle](https://github.com/Rishi-Goyal/led-hue-cycle) project.

Bluetooth access uses the MIT-licensed [Bleak](https://github.com/hbldh/bleak) library.
