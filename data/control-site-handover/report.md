# Handover: control site + pump findings (2026-10-29)

Pick up from here in a fresh session.
Read `CLAUDE.md` first, then `docs/control-site.md` (the agreed spec).

## Where things stand
- **Spec agreed**: `docs/control-site.md`, from two grilling rounds.
  The raw round 2 form is `.lavish/grill-round-2.html` (git-ignored).
- **Pump investigation done** (static, no packets sent): `data/lcd-pictures-cooling/report.md`.
  A pointer was appended to `data/wireless-protocol/report.md`.
- **Not done**:
  - No GitHub issues filed.
  - No CI workflow.
  - No `web/` folder or design tools installed.
  - No code written.
- **Uncommitted** at handover:
  - `.gitignore` (adds `.lavish/`).
  - `docs/control-site.md`.
  - `data/lcd-pictures-cooling/`.
  - `data/control-site-handover/`.
  - `data/wireless-protocol/report.md`.

## Open questions (ask the user)
1. Which Strimer MAC is which cable.
   The photo (`media/case-2026-10-29.jpg`) can't tell.
   Test with no packets from us: in L-Connect, set StrimerW_2 to red and look.
2. Which group sits on the top radiator, G4 or LCDG6.
   Both were entered as bottom, but the photo shows room for only 3 fans there.
   Confirm the exact case model too.
3. The PIN for home-network access: where to store it (suggested: a git-ignored `.env` or a file under `%APPDATA%`).
4. Whether to run any of the 4 hardware tests proposed in `data/lcd-pictures-cooling/report.md`.
   Each needs the user's explicit OK.

## Next steps, in order
1. File the GitHub issues on `podledges/podle-illuminate`.
   The user asked for this, but confirm the list below before creating them.
2. Install the design tools in `web/` (Tailwind v4 + DaisyUI via npm, built CSS committed).
   Suits a subagent.
3. Add `.github/workflows/ci.yml` according to the spec.
4. Build v1 in issue order.
   The user checks the hardware with their own eyes, one change at a time.

## Proposed issues
Epic: **Control site** (milestones `v1`, `v2`; labels `site`, `design`, `ci`, `hardware`).

### v1
1. `ci`: GitHub Actions: Windows, Python 3.12, `pytest` with hardware tests skipped, plus a built-CSS freshness check.
2. `design`: set up `web/` with Tailwind v4 + DaisyUI, a neon theme layer, and the build script; ship the built CSS as package data.
3. `site`: `illuminate serve`: one engine, live profile swap with no restart, JSON API, no-growth test covering swaps.
4. `site`: profile switcher UI.
5. `site`: palette editor with live feedback, then Save / Save as….
6. `site` `design`: case preview: a layout data file (for example `case.toml`) plus an SVG of the case lit by the frame stream.
   Blocked on the photo.
7. `site` `hardware`: output toggle: preview by default; wireless needs a confirm and refuses while L-Connect runs.
8. `site`: home-network access with a PIN and `Origin`/`Host` checks.
9. `design`: motion: cursor glow, tilt, magnetic buttons, and a WebGL rain background.
   Capped at 30 fps, paused when the tab is hidden, off when "reduce motion" is on, with engine frame time measured.

### v2
10. `site`: Claude prompt box that creates a profile through the Anthropic API (params only, never code).
11. `site`: live signal monitor.
12. `hardware`: cooling controls: fans up to 100%; pump 1600–3200 rpm (codes 1590…0, keep `MAX_SAFE_PUMP_CODE` in `src/podle/wireless/aio.py`).
13. `hardware`: pump LCD controls: design, colours, page toggles.
14. `site`: other RGB devices (keyboard, mouse, RAM, monitor) in the profile format.
15. `design`: site colour skins.

## Gotchas
- `lavish-axi` failed to start its server here ("server did not start"), so its form's Send button only copied answers to the clipboard.
  For the next form, either fix it (`lavish-axi server --port 4387`) or ask questions in chat.
- A subagent couldn't write report files: the harness blocked it.
  Have subagents return their text and save it yourself.
- Never send `0x12 0x22`, PWM 6, or a pump code above 1590.
  See the pump report.
