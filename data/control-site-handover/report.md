# Handover: control site + pump findings (2026-10-29)

Pick up from here in a fresh session.
Read `CLAUDE.md` first, then `docs/control-site.md` (the agreed spec).

## Where things stand
- **Spec agreed**: `docs/control-site.md`, from two grilling rounds.
  The raw round 2 form is `.lavish/grill-round-2.html` (git-ignored).
- **Pump investigation done** (static, no packets sent): `data/lcd-pictures-cooling/report.md`.
  A pointer was appended to `data/wireless-protocol/report.md`.
- **GitHub issues filed**: epic podledges/podle-illuminate#1 with sub-issues #2–#17, milestones `v1` and `v2`, labels `site`, `design`, `ci`, `hardware`.
- **Not done**:
  - No CI workflow.
  - No `web/` folder or design tools installed.
  - No code written.
- **Reference photo**: `media/case-2026-10-29.jpg`; the case layout analysis is in `docs/control-site.md`.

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
1. Install the design tools in `web/` (#3).
   Suits a subagent.
2. Add `.github/workflows/ci.yml` (#2).
3. Build the rest of v1 in issue order (#4–#11).
   #8 (case preview) is blocked on open questions 1 and 2.
   The user checks the hardware with their own eyes, one change at a time.

## Issues
v1: #2 checks, #3 web/ setup, #4 `illuminate serve`, #5 profile switcher, #6 palette editor, #7 behaviour controls (audio toggle, `smooth` down to 0, intensity, speeds, fps), #8 case preview, #9 output toggle, #10 LAN + PIN, #11 motion.
v2: #12 Claude prompt box, #13 signal monitor, #14 cooling, #15 pump LCD, #16 other RGB, #17 site skins.

## Gotchas
- `lavish-axi` failed to start its server here ("server did not start"), so its form's Send button only copied answers to the clipboard.
  For the next form, either fix it (`lavish-axi server --port 4387`) or ask questions in chat.
- A subagent couldn't write report files: the harness blocked it.
  Have subagents return their text and save it yourself.
- Never send `0x12 0x22`, PWM 6, or a pump code above 1590.
  See the pump report.
