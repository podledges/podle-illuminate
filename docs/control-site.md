# Control site spec

A local website for switching and tweaking lighting profiles across every L-Connect device in the case.
Decided in a grilling session on 2026-10-29.
Status: the web scaffold, `illuminate serve`, profile switching (#3–#5), palette editing (#6), per-fan holds, and the LAN bind with its `Origin`/`Host` checks (part of #10, see `docs/home-assistant.md`) are built; the PIN half of #10 and later issues remain planned.

## Goal
- One place to switch profiles, adjust their colours, and see the case light up.
- Each profile sets every L-Connect wireless device at once (the table in `CLAUDE.md`).
- New themes and behaviours are written by Claude Code as code in the repo, and the site picks them up automatically.

## Scope

### v1
- **Profile switcher**: lists `profiles/*.toml` and swaps the running profile with no restart; a real run saves the confirmed choice for the next launch.
  Brightness, speed, power, per-light controls, fan holds and unsaved swatches stay session-only.
- **Colour tweaks**: the active profile's `[palette]` entries show as clickable swatches; a colour
  picker edits one live.
  Nothing is saved until **Save**, which overwrites only the `[palette]` section of that profile's file.
  No Save as, new-profile creation, snapshots, versioning, or undo; no editing of params, signals,
  fps, or anything beyond palette colours.
  The TOML rewriter only understands a simple `key = "#RRGGBB"` line per colour, where `key` is a
  TOML bare key (letters, digits, `_`, `-`) and the value is quoted with either `"` or `'`, whichever
  the line already uses; a quoted key, or a value in any other form (an array,
  inline table, dotted key, …), makes Save refuse with a clear error instead of widening what the
  rewriter understands.
  Deliberate consequence: a spelling that TOML resolves to the same string but writes differently -
  `"""#RRGGBB"""`, `'''#RRGGBB'''`, or an escaped `"#RRGGBB"` - loads and renders fine, and only
  Save refuses, naming the colour to rewrite as a plain `key = "#RRGGBB"` line.
  The loader sees parsed values, not source lines, so matching the two exactly would mean re-reading
  the raw file at load time; the refusal is actionable, so that machinery is not worth it.
  A profile with no `[palette]` of its own (it renders from its theme's defaults, like `voice-calm`)
  has nothing to edit: the swatches are hidden and Save is disabled, rather than the site offering to
  write a `[palette]` section that isn't there.
- **Case preview**: a small drawing of the case with each fan group, the pump, and both Strimers in their real positions, lit by live frames.
  Replaces the full LED grid in `src/podle/outputs/preview.html` as the site's centrepiece.
- **Per-fan holds**: the fans in the case drawing are the picker.
  Click one fan, click several, or click a position's name to take that whole group, then give the
  picked fans a colour and a brightness; **Release** gives them back to the running profile.
  A hold is a flat colour painted over whatever the theme drew on those LEDs, applied before the
  masters, so a held fan still dims with the master brightness and still goes out with the power switch.
  A hold on a fan the profile's wireless `targets` leave out still plays: while held, that fan's group joins the loop, and releasing it returns the loop to the profile's own targets.
  Holds are live state, like the masters: nothing is written to a profile, and nothing about a
  profile can be edited here.
  Which fans exist, where they sit and what each is called all come from `devices.toml`, so the
  drawing follows the hardware rather than the other way round.
  A fan group there must name every one of its fans and sit at `rear`, `side` or `bottom` - the three
  places this drawing has - and `illuminate` refuses to start on anything else rather than draw a
  case it cannot place.
  A group L-Connect no longer has bound is drawn dashed and cannot be picked, with the reason on the
  fan itself, because there is nothing we could send it.
- **Refresh devices**: devices are bound in L-Connect, so **Refresh** re-reads the run's registry source
  (`docs/inventory.md`) while the server runs, drives whatever is bound now, and says what changed: what came back, what has gone,
  what changed identity, and any bound device `devices.toml` does not name.
  A fan swapped for one with a screen keeps its label and its place; the screen marker in the drawing
  is read from the registry, so it moves to the fan that really has the screen.
  Refresh reconciles availability and identity only: it never writes to `devices.toml`, which is
  where the names and positions live.
- **Behaviour controls**: **React to** (off, music, voice; built, `docs/reactivity.md`), plus live sliders for how the lights move.
  - Master **Brightness** and **Speed** for the whole case, applied by the engine on top of any profile (themes name their own brightness/speed params differently, so the masters must not depend on them).
  - Per-group brightness and an on/off switch: fans, Strimers, pump ring.
  - Each light on its own: one row per device in `devices.toml`, with its own switch and brightness, and the reason when it is not driven.
    These are the same switches Home Assistant flips (`POST /api/lights`, `docs/home-assistant.md`), so a change from either side shows in the other.
  - Reaction `smooth` (seconds; 0 = instant, for snappy response to fast changes).
  - Reaction intensity.
  - Theme speeds such as `fan_speed` and `pulse_speed`.
  - `fps`.
  To be saved the same way as colours; not built yet, so these stay live-only while Save writes palette colours alone.
  The site states how late the real lights follow, and, on the PC itself only, which sound device or voice agent is being heard.
- **Output mode**: real wireless hardware by default, with explicit CLI options for preview-only and packet-validating dry-run operation.
  Wireless sending refuses to start while L-Connect is running, naming the processes it found; `scripts/lights.ps1` is what takes it down and puts it back around the server.
  **Output toggle** (planned, not built): an in-UI switch between preview and real hardware.
  Under the real-hardware default it still takes a confirm click before the site drives real hardware, and it refuses the same way while L-Connect is running.
  Today the header shows the mode as a read-only badge, so nothing in the page changes the output.
- **Look**: Blade Runner / cyberpunk, high-contrast neon, animated, mouse-reactive (glow that follows the cursor, tilt, magnetic buttons).

### v2
- A prompt box in the site that asks Claude to create a profile (choosing an existing theme, palette and params, never writing code).
  Needs an Anthropic API key in `.env`.
- A live signal monitor (audio, beats, focus, temperatures).
- Cooling controls: fans up to 100%, pump between 1600 and 3200 rpm, never below the floor.
  Facts and limits: `data/lcd-pictures-cooling/report.md`.
  Built so far: a read-only Cooling panel that shows a replay or a dry run of the policy (`docs/cooling.md`); it controls nothing.
- Pump LCD controls: built-in design, colours, and page toggles (the labels can't be renamed).
- Other RGB devices (keyboard, mouse, RAM, monitor).
  The profile format must leave room for them.
- A colour skin for the site itself.

### Out of scope
- Custom pump pictures over wireless; the supported route is USB (see `data/lcd-pictures-cooling/report.md`).
- Firmware changes of any kind.

## Architecture
- `illuminate serve` is one long-running process that owns the engine, serves the site, and swaps profiles live.
- Grows out of the stdlib `ThreadingHTTPServer` in `src/podle/outputs/preview.py`, adding no new Python dependencies.
- Profile swaps reuse preallocated buffers; the `tracemalloc` no-growth test must cover a swap loop.
- Small JSON API, roughly:
  - `GET /api/profiles`: the profiles.
  - `POST /api/profile`: switch profile.
  - `POST /api/react`: what the lights react to: off, music or voice.
  - `POST /api/fans`: hold the named fans at a colour and brightness, or release them.
  - `POST /api/refresh`: re-read the registry source the run started from (`docs/inventory.md`), with a report of what changed.
  - `POST /api/screens`: what the screens show (`off`, `photo`, `identify`, `stats`; the CPU cooler takes `off` and `photo` only), with `illuminate serve --screens` (`docs/screens.md`).
    With `image` and `placement` it picks what one screen shows in Photo; `GET /api/screens/library`, `GET /api/screens/picture/<id>`, `GET /api/screens/preview`, `POST /api/screens/upload` and `POST /api/screens/library` (remove) serve the picture library and the screen preview.
    All of them answer loopback clients only (`docs/screens.md`). A phone uses the phone page instead (`docs/screens.md`, "From a phone").
  - `/api/ha/screens`: Home Assistant's own list, play, stop and upload, by name and only with its key (`docs/screens.md`).
  - `POST /api/palette`: live colour tweak (preview only, writes nothing).
  - `POST /api/save`: write the active profile's live palette to its file.
  - `POST /api/output`: preview or wireless.
  - the existing frame stream: live colours for the case preview.
- The device layout for the case preview lives in a data file (for example `case.toml`), not hard-coded in the page.

## Access and security
- The site is reachable from the home network (phone as a remote), not only this PC.
- Every request that changes something needs a PIN set on first run and stored locally, never committed.
- Changes from other origins are rejected (`Origin` / `Host` checks).
- Switching to real hardware still needs the confirm click, even with the PIN.

## Frontend
- Source in `web/`, built with Tailwind v4 + DaisyUI through npm, plus a custom neon theme layer.
- The built CSS is committed and shipped as package data, so running the site never needs Node.
- Motion budget "go heavy": a WebGL rain / particle background is allowed on top of the CSS effects.
  - Cap it at 30 fps and pause it when the tab is hidden.
  - Turn it off when Windows "reduce motion" is on.
  - The page must never slow the engine loop; measure engine frame time with the page open.

## Case layout
Reference photo: `media/case-2026-10-29.jpg`, taken through the main side glass, so the left of the photo is the rear of the case and the right is the front.
Case: white Lian Li O11 Vision family, "Vision-M Digital" as the user entered it.
Seven fans sit at three positions, which are the names the lights are asked for by.
The inventory below was re-derived from L-Connect on 2026-12-14 and re-checked on 2026-12-16 after the devices were re-bound; the evidence is in `data/fan-inventory-2026-12-14/report.md` and `data/lights-takeover-2026-12-16/report.md`.

| Device | Position | Bound in L-Connect |
|---|---|---|
| rear fans (2: one with an LCD, one without) | Rear, stacked vertically | Yes |
| side fans (2, both with an LCD) | Side, front end, stacked vertically | Yes |
| bottom fans (3) | Bottom, under the GPU | Yes |
| GPU strimer | From the bottom right up to the horizontal MSI RTX card | Yes |
| 24-pin strimer | Motherboard 24-pin, right of the RAM | Yes |
| HS II S1 (pump) | CPU block, square LCD | Yes |

- Which group is rear and which is side, and which fan inside a group each label names, is a deduction
  from L-Connect's per-fan LCD flags, not something anyone has watched happen.
  Confirm it by picking one fan in the site, colouring it, and seeing which fan in the case answers;
  correct the labels in `devices.toml` when it is not the one named.
- The earlier guess of a 3-fan top radiator is dropped: the case has seven fans, and rear, side and
  bottom account for all of them.
- The form put `4c:48:ef:72:ab:e1` on the 24-pin and `81:fc:13:50:6c:e1` on the GPU, the reverse of `CLAUDE.md`, and the photo can't show which MAC is which.
  Test with no packets from us: in L-Connect, set the 174-LED Strimer to solid red and see which cable turns red.
- Lit things in the photo that are **not** L-Connect wireless devices, so they are out of v1 scope:
  - The wide LCD strip along the top (cyberpunk art).
  - The rainbow accent strips on the case edges.
  - The GPU's own RGB bar.
  - The RAM / motherboard RGB.
  These are candidates for the v2 "other RGB" item.

## Planned automated checks (GitHub Actions)
- On every push and pull request: Windows, Python 3.12, `pytest` including the no-growth test, with hardware tests skipped.
- A second step rebuilds the CSS in `web/` and fails if it differs from the committed file.

## Issue layout
- One epic issue, "Control site", with linked sub-issues.
- Milestones `v1` and `v2`.
- Labels: `site`, `design`, `ci`, `hardware`.
- Filed as epic podledges/podle-illuminate#1 with sub-issues #2–#17.
