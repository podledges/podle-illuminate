# User test: pick and frame the fan screen pictures in the control site

Goal: choose each fan screen's picture in the site, move and zoom it inside the round screen, and see the rear LCD show exactly the preview.
Steps 1 to 4 send nothing to any device; step 5 writes to the rear LCD alone.
Lights, fans, pump and L-Connect are not part of this test.
How it works: `docs/screens.md` (section "Picture library and placement").
What the new controls look like, with generated test pictures: `pr-framed.png`, `pr-zoomed-out.png` and `pr-phone.png` beside this file.

## Before you start
- The staged install `C:\Users\ayden\Documents\projects\PodleIlluminate-Neon` has been fast-forwarded to this change.
- Have one or two of your own pictures on the PC (JPEG, PNG or WebP).
  They are copied into the git-ignored `state\screen-images\` folder of that install and never leave the PC.

## 1. Start the site (nothing is sent)
Normal Git Bash, not as administrator.
L-Connect stays running: `--preview-only` drives no lights, and the screens send only when the lights do, so nothing reaches any device.

```bash
cd /c/Users/ayden/Documents/projects/PodleIlluminate-Neon
source .venv/Scripts/activate
pip install -e ".[screens]"
illuminate serve --preview-only --screens --open
```

Expected: the browser opens the site, and the terminal says `screens -> 3 fan screen(s), off until picked in the site   dry run`.

## 2. Add pictures
In the **Controls** card, under **fan screens**, pick **3. rear LCD** in the screen list.
Click the dashed **+** tile and choose one or two pictures.

Expected: each picture appears as a square thumbnail, and the round view shows the first one filling the circle, centred.
A file that is not a picture is refused with a red line saying why, and nothing else changes.

## 3. Frame it
- Drag inside the round view: the picture follows.
- Scroll the wheel over it: it zooms about the pointer.
- Click the round view, then use the arrow keys (Shift for bigger steps), `+`, `-` and `0`.
- Try the **Zoom** slider, **Rotate** and **Reset**.

Expected: the round view keeps up while you drag, zooming out below 100% leaves a dark border, and **Reset** brings back the plain centred fill.

## 4. It is remembered
Stop the server with Ctrl+C and start it again with the same command.
Pick **3. rear LCD** again.

Expected: the same picture, in the same place, at the same zoom.

## 5. Send your framing to the rear LCD
Stop the server (Ctrl+C), then send the saved pick to the rear LCD alone:

```bash
illuminate screens photo --send --serial E6920940141F0866
```

Expected: the terminal says `1 frame(s)` with no ERROR, and the rear LCD shows exactly the round view from step 3 - same part of the picture, same zoom, same turn.
`--image <file>` still overrides it for that one run, at the plain centred fill, and does not change what the site saved.

Live sending from the site (each move reaching the screen as you drag) happens only in a run that also drives the real lights; `scripts/lights.ps1` does not pass `--screens` yet, so that is not part of this test.

## What to report back
- Did steps 2 to 4 look and behave as described? Anything that jumped, lagged or looked off (a screenshot helps, but please crop out your photo if it is private).
- Step 5: did the rear LCD match the round view - same part of the picture, same zoom, same turn?
- Any error line in the site or the terminal, copied exactly.
