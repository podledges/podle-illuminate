# Hardware test 2: Strimers, music on the HydroShift ring + Strimers, then the LCD

Goal: confirm both Strimers, then music-synced loops on ring + Strimers, then the HydroShift LCD.
Each stage changes one thing; stop at the first surprise.
Test 1 (pump ring, static colour) passed: `data/hardware-test-1/report.md`.

## Before you start
- Keep the PC idle (no game): fan and pump curves pause while L-Connect is stopped.
- Stage C sets the pump to about 3000 rpm (code 90; only fast speeds are allowed, see `data/hydroshift-lcd/report.md`).
- Normal Git Bash in the project folder for everything except stopping and starting services:

```bash
cd /c/Users/ayden/Documents/projects/PodleIlluminate
source .venv/Scripts/activate
export PYTHONPATH=src
```

## 1. Stop L-Connect
Exit L-Connect from the tray icon.
Then, in **Git Bash run as administrator**:

```bash
net stop LConnectServiceWatcher && net stop LConnectService
```

The dongle is now found by its MAC automatically, so no index is needed any more.

## Stage A: each Strimer, one static colour
Confirms the MAC-to-cable mapping in `devices.toml`.

```bash
python -m podle.wireless.test_upload --device StrimerW_2 --color FF9ED8 --brightness 0.5 --send
```

Expected: the **GPU** Strimer turns blush pink. Type `send` when asked.

```bash
python -m podle.wireless.test_upload --device StrimerW_7 --color 5CE1E6 --brightness 0.5 --send
```

Expected: the **24-pin** Strimer turns ice cyan.
If they are swapped, tell me; it is a one-line fix in `devices.toml`.

## Stage B: music on the ring and both Strimers (no LCD)
Play music with a clear beat, then:

```bash
illuminate run tests/fixtures/profiles/pump-and-strimers.toml -o wireless -o preview --send --no-lcd --open
```

Expected within a few seconds:
- Strimers pulse pink in time with the music.
- The pump ring stays ice cyan and breathes with the volume.
- The loops re-sync every 4 s, so watch for a visible hitch at each re-sync.
- The fans keep whatever L-Connect last gave them.

Watch for 30–60 s, then press Ctrl+C.
Note what it prints at the end (uploads, last upload ms, bpm, errors).

## Stage C: add the LCD
```bash
illuminate run tests/fixtures/profiles/pump-and-strimers.toml -o wireless --send
```

Expected: the pump screen switches to pink labels with warm-white values and cyan units.
The four numbers show music level, bass, mid and treble (0–99) under the built-in CPU/GPU labels.
The pump should sound steady (about 3000 rpm).
Ctrl+C after 30 s.

## 2. Restore (always)
In the administrator Git Bash:

```bash
net start LConnectService && net start LConnectServiceWatcher
```

Then open L-Connect 3.
It re-uploads its own effects and LCD settings within a few seconds.

## Abort
Ctrl+C, then restore, if anything other than the targeted device changes, if the pump sounds different from expected, or if any `! error` lines appear.

## Results
(fill in after the test)
