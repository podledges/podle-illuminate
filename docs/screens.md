# TL fan screens

The three TL Wireless fan LCDs are their own USB devices (WinUSB `1cbe:0006`), separate from the RF dongle that carries lighting, fan speed and the pump.
PodleIlluminate drives them over USB only: no RF, and no fan, pump or lighting command is involved.
L-Connect can keep running and keep cooling the PC; it does not need to be stopped for the screens.
Code: `src/podle/outputs/tl_lcd.py` (transport and workers) and `src/podle/screens/` (framing, cards, readings).

## Setup

```bash
pip install -e ".[screens]"     # Pillow draws the cards, psutil reads CPU load
```

Each screen is listed by USB serial in `devices.toml` under `[[screen]]`, with a label saying which fan it sits on.
The three serials are what Windows reports; the labels are a hypothesis until each screen has been seen showing its own identify card.
The picture Photo shows is chosen on the PC and never committed: `--image <file>` on `screens photo` or `serve --screens`, else `image` in the git-ignored `state/screens.toml`:

```toml
image = 'C:\Users\you\Pictures\my-photo.jpg'   # a relative path is relative to state/
```

The file is only ever read where it is, never copied, moved or changed; `devices.toml` refuses an `image` key, so no personal picture ends up in Git.
With neither set, Photo refuses and names both ways to set one.

## Commands

```bash
illuminate screens list                                      # attached screens and their labels; writes nothing
illuminate screens photo --image <file>                      # dry run: builds and checks every frame, sends nothing
illuminate screens photo --image <file> --send --serial E6920940141F0866   # that picture on one screen, for real
illuminate screens identify                                  # dry run
illuminate screens identify --send --serial E6920940141F0866 # one screen, for real
illuminate screens stats --send --serial E6920940141F0866 --duration 30
illuminate serve --screens --image <file>                    # control site with Off / Photo / Identify / Stats
```

`--send` takes exactly one `--serial`, so a first write reaches one known screen.
The site holds to the same rule: when it really sends, Photo, Identify and Stats name the one screen picked in its screen list (the API refuses a live write with no serial or with several), and Off reaches every screen.
`illuminate serve --screens` sends to the screens exactly when it sends to the lights: never with `--dry-run` or `--preview-only`.
In the site the screens start **Off** (nothing sent; each keeps whatever it last showed) until **Photo**, **Identify** or **Stats** is clicked.

## What they show

- **Photo**: the chosen picture, centre-cropped to a square and scaled to 400x400 (never stretched), with its EXIF rotation applied.
  It is decoded once and shared by every screen showing it; a missing or unreadable file changes no screen and says why.
- **Identify**: a big number (its place in `devices.toml`), its label, and the last eight characters of its serial.
- **Stats**: CPU and GPU temperature and load, refreshed at most once a second.
  A reading that is missing, stale (older than 3 s) or impossible shows `n/a`, never a zero or a cached value.
  GPU readings come from NVIDIA's `nvml.dll` and CPU load from psutil.
  CPU temperature stays `n/a`: there is no standard-user source for the real Tctl/Tdie on this PC yet, and thermal-zone or ACPI values are not substituted for it.

## The protocol

Each frame is one `PushJpg` (command 101) bulk transfer on endpoint `0x01`, as L-Connect's `slv3.WinUsb.Send` builds it:

| Bytes | Content |
|---|---|
| 0..511 | a 504-byte header, DES-CBC encrypted (key = IV = `slv3tuzx`, PKCS#7 pads it to 512) |
| 512.. | a 400x400 JPEG, at most 101888 bytes |
| ..102399 | zeros |

Header: command at 0, magic `1a 6d` at 2..3, low 32 bits of a millisecond clock (little-endian) at 4..7, JPEG length (big-endian) at 8..11, zeros after.
`tests/fixtures/screens/cyan-400.frame.gz` is a reference transfer built independently with pycryptodome, and the tests compare our frame with it byte for byte.
The screen's reply is read and discarded, as L-Connect does; a successful write is not proof the screen showed the picture.
The transport decrypts the header and refuses anything that is not a whole 102400-byte frame with command 101, the magic, a JPEG length matching the JPEG at byte 512, and zeros after it, so no other command (firmware, boot image, files, reset, frame rate) can be sent through it.

## Failure isolation

Each screen has its own worker thread and a latest-only slot: a newer card replaces one not yet sent, so a slow or unplugged screen holds at most one waiting frame.
A failed open or write is shown on that screen's line in the site, closes its USB handle, and is retried after 5 s (a photo or identify frame is held for that retry, unless a newer card replaces it or Off drops it); the other screens, the lights and the engine are not involved.
Rendering and framing reuse one canvas, one JPEG buffer and one 100 KB transfer buffer per screen.
