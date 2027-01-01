# Screens: TL fans and the CPU cooler

The three TL Wireless fan LCDs are their own USB devices (WinUSB `1cbe:0006`), separate from the RF dongle that carries lighting, fan speed and the pump.
The screen commands and Off / Photo / Identify / Stats drive them over USB only: no RF, and no fan, pump or lighting command is involved.
L-Connect can keep running and keep cooling the PC; it does not need to be stopped for those.
The exception is the cooler screen's [live readings](#the-cooler-screens-live-readings-wireless), which go over RF with the lights and set the pump speed too.
Code: `src/podle/outputs/tl_lcd.py` (transport and workers) and `src/podle/screens/` (framing, cards, readings).

## Setup

```bash
pip install -e ".[screens]"     # Pillow draws the cards, PyAV decodes MP4 and MOV
```

Each screen is listed by USB serial in `devices.toml` under `[[screen]]`, with a label saying which fan it sits on.
The three serials are what Windows reports; the labels are a hypothesis until each screen has been seen showing its own identify card.
The picture Photo shows is chosen on the PC and never committed.
The usual way is the control site (`illuminate serve --screens`): add pictures to its library, pick one per screen, and frame it (below).
Each screen's pick is saved in the git-ignored `state/screen-images/`, so it survives a restart, and `screens photo` shows it too.
Two older ways still work: `--image <file>` on `screens photo` or `serve --screens`, and `image` in the git-ignored `state/screens.toml`:

```toml
image = 'C:\Users\you\Pictures\my-photo.jpg'   # a relative path is relative to state/
```

Which picture a screen shows: `--image` when given (on every screen, at the default fit, and the saved picks are left alone), else that screen's pick in the site, else `state/screens.toml`.
A file named by `--image` or `state/screens.toml` is only ever read where it is, never copied, moved or changed; `devices.toml` refuses an `image` key, so no personal picture ends up in Git.
With none of them set, Photo refuses and names the ways to set one.

## Picture library and placement

In the site, under **screens**, the preview is the screen picked in the list (round for a fan screen, square for the CPU cooler), showing exactly the JPEG Photo would send it: the server draws it with the same `Card.photo` as the frame (`GET /api/screens/preview`).
- **+** adds pictures from this PC (JPEG, PNG or WebP stills, at most 25 MB, 64x64 to 64 megapixels; GIF, MP4 or iPhone MOV clips, at most 100 MB, 64x64 up to 4096x2160 and 4096 px per side).
  An upload is streamed to a temporary file, not held whole in memory.
  Each still is turned upright by its EXIF rotation, stripped of all other metadata, scaled so its shorter side is at most 1600 px, and stored as `state/screen-images/<id>.jpg`, where `<id>` is 16 hex digits of the upload's SHA-256; a 400 px `<id>.thumb.jpg` feeds the gallery.
  A GIF, MP4 or MOV is sampled into a bounded JPEG loop (`<id>.zip`) at 8 fps; whatever is longer than 10 s, past the first 600 source frames, or past 32 MB of sampled JPEGs is dropped; Photo then streams those frames as ordinary `PushJpg` transfers.
  A clip of several frames that would sample to only one keeps a second, different frame so it still loops, and is refused when there is none within those limits.
  The CPU cooler has its own limit on clips (below).
  The upload's file name is kept only as a label in `index.json`, never as a path, and the site serves library pictures by id alone, never a filesystem path.
- A thumbnail picks that picture for the screen, at the default fit; **×** on a thumbnail removes it, unless a screen shows it.
- Drag the preview to move the picture, use the wheel to zoom about the pointer, or focus it and use the arrow keys (Shift for bigger steps), `+` and `-`, and `0` to reset.
  The **Zoom** slider, **Rotate** (a quarter turn clockwise) and **Reset** (fill the screen, centred) do the same.

Personal pictures stay on this PC: every picture endpoint on `illuminate serve` (library list, a picture by id, the preview, upload, removing a picture, and saving a pick or placement) answers only requests from a loopback client address, whatever `--host` the site is bound to.
A client on the LAN gets `403` saying pictures stay on this PC, and state responses report `screens.library` as `false` so the page hides the editor instead of polling it; the lighting endpoints and the Off / Photo / Identify / Stats buttons keep working on a LAN bind.
Nothing below changes that rule: Home Assistant and a phone each have a path of their own.

### Who can do what

| Who | How they prove it | What they can do |
|---|---|---|
| This PC | a loopback client address | everything: pictures, previews, placement, upload, removal |
| Home Assistant | the key from `illuminate screens home-assistant`, on every request | list screens and pictures by name, play one picture on one screen, stop, add a file |
| A phone on Tailscale | the secret in the phone page's URL | the phone page: upload, preview, place, show (below) |
| Anyone else on the LAN | nothing | Off / Photo / Identify / Stats, as before; no picture names, pictures or uploads |

Home Assistant's four endpoints are under `/api/ha/screens` (`src/podle/screens/home_assistant.py`), on the control site's own port.
- Without a key file they refuse everyone, so nothing opens until you make one.
- With one they check only the key, not the address: a VM behind NAT can look like this PC, so an address proves nothing here.
- The key opens nothing else: `/api/screens/*` still refuses it from the LAN.
- They answer with names only, never a picture, a USB serial, a whole library id or a path, and they cannot remove or place a picture.
  The names are the uploads' file names, so Home Assistant does learn those, each followed by the first eight characters of its library id.
  An error that could hold private detail is replaced by a general one, and the detail stays on the PC.
- The key is `state/podle_illuminate_screens.header` (git-ignored), 256 random bits; `illuminate screens home-assistant --new` replaces it, and the old one stops working when `illuminate serve` restarts.
- It travels as plain HTTP, like the rest of the API, so someone able to read the traffic between Home Assistant and the PC could copy it and do what that row says.

Playing the picture a screen already has keeps its placement; another one starts at the default fit.

A placement (`src/podle/screens/placement.py`) is relative to the default fit, which fills the screen with the picture's centre square, never stretched:
`x` and `y` move the picture's centre by a share of the screen's width (-1 to 1), `zoom` multiplies the fit (0.25 to 4; under 1 leaves a border of the card background), and `rotate` turns it clockwise (0, 90, 180, 270).
Picks, placements and screen modes are saved in `state/screen-images/picks.json`, by screen serial.
Preview and dry-run read these saved choices and never write them, so what they pick lasts only until they stop.

A pick changes what that one screen shows in Photo, and it always names exactly one screen.
A screen already showing Photo keeps the old clip playing until a new crop or replacement is ready.
A screen not in Photo keeps its current mode while you edit the pick.
In a dry run nothing reaches a screen, but the preview is still drawn.

## Commands

```bash
illuminate screens list                                      # attached screens and their labels; writes nothing
illuminate screens photo --image <file>                      # dry run: builds and checks every frame, sends nothing
illuminate screens photo --image <file> --send --serial E6920940141F0866   # that picture on one screen, for real
illuminate screens identify                                  # dry run
illuminate screens identify --send --serial E6920940141F0866 # one screen, for real
illuminate screens stats --send --serial E6920940141F0866 --duration 30
illuminate screens phone                                     # phone page: print a secret URL, dry run unless --send
illuminate screens phone --send                              # the same, writing to the one screen the phone picks
illuminate serve --screens                                   # control site: Off / Photo / Identify / Stats, and each screen's picture
illuminate serve --screens --phone                           # the same, plus the phone page for Home Assistant's Edit / crop
illuminate screens home-assistant                            # make the key Home Assistant needs (docs/home-assistant.md)
illuminate serve --screens --image <file>                    # the same, with this picture on every screen for this run
```

`--send` takes exactly one `--serial`, so a first write reaches one known screen.
The site holds to the same rule: when it really sends, Photo, Identify and Stats name the one screen picked in its screen list (the API refuses a live write with no serial or with several), and Off reaches every screen.
With screen control on (below), `illuminate serve` sends to the screens exactly when it sends to the lights: never with `--dry-run` or `--preview-only`.
The CPU cooler has a further gate (below).
Without `--screens` the site enables screen control if the home contains a library or picks.
Each screen restores its last mode; a first launch can restore validated legacy TL picks in Photo, while new screens and screens explicitly placed in Off stay stopped.
A temporary `--image` overrides the media for already-saved Photo modes without arming new screens or replacing saved picks.
Off sends nothing, so a panel can retain the last frame even while stopped.
Saved GIF and video clips start from the beginning and loop independently of the browser or lighting theme while the host is running and the screen is connected.
Missing or damaged clip data is reported instead of falling back to a still; re-upload or choose another picture.
If `picks.json` is damaged, back it up and repair it locally before saving more screen choices; the lights can still run.
Off, Identify and Stats still apply when the choice cannot be saved, and report that it was not.

## From a phone

`illuminate screens phone` is the link bridge for a phone on the same Tailscale tailnet (home Wi-Fi alone cannot reach it).
It is a separate process from `illuminate serve`: no lighting, no L-Connect handoff, USB screens only.
It binds only this PC's Tailscale IPv4 address (only what `tailscale ip -4` reports) on port 8878 (`--port`), never `0.0.0.0`, then prints a URL that already contains a per-launch secret (`/p/<secret>/`).
With no Tailscale CLI, or Tailscale stopped or logged out, it refuses to start and says to turn Tailscale on.
Without that secret the page 404s; restarting prints a new URL.
The control site's picture library stays loopback-only, so a phone on the LAN still gets `403` there.

`illuminate serve --screens --phone` runs the same page inside the control site's process, on the same address and port, over the same screens.
Use that one while the site runs: two processes cannot both hold a screen's USB handle.
There it sends whenever the site does, and with no Tailscale address the page stays off, with a message, while everything else runs.

`http://<Tailscale address>:8878/edit` is a fixed address for a button, and it holds no secret.
It asks Tailscale who is calling (`tailscale whois`) and redirects only the other devices of this PC's own Tailscale user to the secret page.
Another user's device, a tagged device, an unknown one, or no answer from Tailscale gets `403`.
So does this PC itself, because Home Assistant's server on this PC would look the same; use the control site here.
After the redirect the secret is in that browser's address bar and history, as when the printed URL is opened by hand.

The preview on the phone is `GET …/preview`, drawn by the same `Card.photo` as the frame Photo would send, with the same `x` / `y` / `zoom` / `rotate` placement: round (400x400) for fan screens and square 1:1 (480x480) for the CPU cooler.
`/edit?target=h2s` passes the allowlisted `h2s` hint across the owner-checked redirect so Home Assistant's **Edit / crop** button opens straight onto the square CPU cooler target.
With `--send`, the pale bar at the bottom, **show on** and the picked screen's name, saves that pick and writes it to exactly one named serial.
Until a picture is chosen the same bar says **add a file** and opens the phone's file picker.
Each screen is a row that says what it is doing (`playing`, `stopped`, `no picture`, `identify`, `stats`, `unavailable`; `would play` in a dry run), and the page asks again whenever it comes back into view.
When a request gets no answer from the PC, the page says `not connected` and every row reads `unknown` until the PC answers again.
A row says `not answering` when opening or writing to the screen failed, and `picture problem` when the screen is fine but its picture or card could not be shown.
The page then waits a few seconds and says the screen is showing it, shows the screen's error, or says there is no confirmation yet.
A GIF, MP4 or MOV is sampled on upload (8 fps, at most 10 s) and then streamed as ordinary JPEGs (the old picture stays until the complete loop is ready); the screens have no on-device animation command on this USB path.
`--send` is still required for a live write.

## What they show

- **Photo**: the chosen picture placed as picked (by default centre-cropped to a square and scaled to 400x400, or 480x480 on the CPU cooler, never stretched), with its EXIF rotation applied.
  A still is decoded once and shared by every screen showing it (the last few pictures stay decoded); a GIF, MP4 or MOV is the sampled JPEG loop, held to 8 fps so a slow write never bursts catch-up frames.
  A missing or unreadable file changes no screen and says why.
- **Identify**: a big number (its place in `devices.toml`), its label, and the last eight characters of its serial.
- **Stats**: CPU and GPU temperature and load, refreshed at most once a second.
  A reading that is missing, stale (older than 3 s) or impossible shows `n/a`, never a zero or a cached value.
  GPU readings come from NVIDIA's `nvml.dll` and CPU load from psutil.
  CPU temperature stays `n/a`: there is no standard-user source for the real Tctl/Tdie on this PC yet, and thermal-zone, ACPI or integrated-GPU values are not substituted for it.

## The fan screen protocol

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
A failed open or write is shown on that screen's line in the site and closes its USB handle.
On a fan screen it is retried after 5 s (a photo or identify frame is held for that retry, unless a newer card replaces it or Off drops it); the cooler is never retried (below).
The other screens, the lights and the engine are not involved.
Rendering and framing reuse one canvas, one JPEG buffer and one transfer buffer per screen (about 100 KB for a fan screen, 500 KB for the cooler).

## The cooler screen's live readings (wireless)

While a real run drives the pump, the CPU cooler's screen shows its built-in design with live readings, one page every 2 seconds: CPU load, GPU load, GPU temperature, and the water temperature the pump measures itself.
It goes over the RF dongle with the lights, so it needs no USB cable and no `--screens`.
Code: `src/podle/wireless/cooler.py`.
Neither this display nor the 3000 rpm pump hold that comes with it has been verified on the real cooler yet.
A USB Photo (below) and these live readings on the cooler at the same time are untested, and which one shows is unknown.

- The label, number and unit take their colours from the running profile's palette, and follow a profile switch or a live colour change.
  The number gets the brightest colour; a colour too dark to read on black is brightened in its own hue.
- The readings are the ones the fan screens' Stats use (above).
  One that is missing or stale leaves its page out, so CPU temperature has no page for now and nothing ever shows a made-up 0.
- Fan speed is hidden.
- **Each update also sets the pump speed**, to about 3000 rpm by default (`docs/cooling.md`).
  `--no-lcd` sends none, which leaves both the screen and the pump alone.
- The LED power switch does not turn this screen off.

A profile's own `[lcd]` table replaces all of this: `design`, `brightness`, `rotation`, `page_seconds`, `label_color`, `value_color`, `unit_color`, `show_*`, `pump_code` (fast speeds only), and the four numbers `cpu_temp`, `cpu_load`, `gpu_temp` and `gpu_load`, each driven by a signal such as `"level*99"`.
A number such a table names no signal for shows 0, so switch its page off with `show_* = false`.
`tests/fixtures/profiles/pump-and-strimers.toml` is a full example.

## HydroShift II LCD-S cooler screen (USB 1cbe:a034)

The CPU cooler (`HS II S1` in `devices.toml`, marked with `screen_kind = "h2s"`) appears as a fourth screen target labelled **CPU cooler** with a square 1:1 (480x480) preview and crop.
It shares the same picture library as the three fan screens (`state/screen-images/`) and supports **Photo** and **Off** only (no fan Identify or Stats cards).
Its USB LCD path (`src/podle/screens/h2s_frame.py` and `src/podle/outputs/h2s_lcd.py`) is separate from the TL fan transport and from the RF dongle.

### Prerequisites and live send gate

Custom media on the HydroShift II LCD-S requires Lian Li's USB 2.0 cable connected from the radiator (behind the decorative cover) to a free motherboard USB 2.0 header (USB 9P) so Windows enumerates `USB\VID_1CBE&PID_A034`.
Without that cable and the serial pin, upload, square framing and dry-run preview still work, while live writes to **CPU cooler** stay gated off and the UI states why.
Pinning the measured USB serial in the git-ignored `state/screens.toml` is the opt-in for live writes:

```toml
[h2s]
serial = "<measured-usb-serial>"
```

With screen control on, `illuminate serve` (and so `scripts/lights.ps1`) then writes to the cooler whenever it writes to the fan screens, except with `--no-lcd`.

`illuminate screens list` reports any attached `1cbe:a034` devices in a separate read-only section without claiming them or sending initialization commands.
Standalone `illuminate screens phone` previews the cooler but never writes to it, even with `--send`.
Live cooler media is stills-only: animated clips render at 480x480 in dry run and will be enabled for live sends after the first supervised still test.

### Protocol, stop semantics and cooling safety

Each still is framed as a 500-byte plaintext header (command 101 for JPEG, magic `1a 6d`, 32-bit little-endian ms clock, 32-bit big-endian payload length, zeros after), DES-CBC encrypted with `slv3tuzx` to 504 bytes, followed by six zero bytes, trailer `a1 1a`, and the raw 480x480 JPEG (`512 + n` bytes total).
The transport validates every frame before writing, refuses non-media commands (including pump speed 97, params 250, fan sync 251, RGB 252, video 121 and desktop switch 150) and cross-protocol TL frames, performs one bounded write plus one bounded 512-byte reply read, and fails closed without automatic retry.
**Stop** cancels queued work and releases the cooler's USB handle; as with the fan screens, the last frame may remain visible on the display.
Custom cooler media never calls `AioComposer`, never touches RF commands (`0x12 0x21`, `0x12 0x19`, `0x12 0x22`), and never changes pump speed; lighting profiles and cooling keep their existing RF owner (`docs/cooling.md`).
