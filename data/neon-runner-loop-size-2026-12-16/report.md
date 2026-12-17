# Neon Runner would not start: the loop cap, measured

Neon Runner could not be driven on this PC at all, and the failure took half the case with it.
Everything below was measured on the PC with `--dry-run`: no packet was sent and no device was opened.

## What happened

`illuminate serve neon-runner --dry-run` exits 1 before the site opens:

```
error: wireless switch did NOT complete; devices that received the new profile: rear fans, side fans;
devices that did not: GPU strimer, bottom fans, 24-pin strimer, HS II S1; the reported active profile
does not advance and is known to be wrong for: rear fans, side fans; re-apply a profile
```

The two 52-LED fan groups had already been uploaded when the GPU Strimer's loop turned out not to fit.
Against real hardware that leaves the rear and side fans on Neon Runner and everything else on the
previous profile, with nothing on screen to say which half is which.

## Why

`podle.wireless.packets.MAX_COMPRESSED_LEN` is 12288 bytes per device per loop
(`MasterDevice.LzoMaxRgbDataLen`), and `yuz.dll` only packs repeats.
Neon Runner writes a different value to nearly every LED, so its loop barely compresses: the GPU
Strimer's 48 x 174 x 3 loop is 25056 raw bytes and 12350 compressed at 6-bit colour, 62 bytes over.

The tempo loop is much worse than that. Once audio reports a confident beat the output re-renders the
loop with a synthetic beat at that tempo, so every frame sits at a different point in the bar.
Worst compressed size at 6-bit over the whole tempo range the audio signal can report
(`signals.analysis.BPM_MIN..BPM_MAX` = 70..180, sampled every 2 bpm):

| Profile | Device | Worst 6-bit size | At | Over by |
|---|---|---|---|---|
| neon-runner | GPU strimer | 18408 B | 86 bpm | +6120 |
| neon-runner | 24-pin strimer | 14325 B | 114 bpm | +2037 |
| cyberpunk | GPU strimer | 13356 B | 72 bpm | +1068 |

Cyberpunk is the default of `scripts/lights.ps1`, and its free-running loop fits (10847 B), which is
why this was never seen: the existing cap test only ever rendered the free-running loop.
Every other shipped profile fits at every tempo; pink-nebula only exceeds at 60 bpm, which the
tempo estimator cannot report.

## What fits, and at what price

Fewer frames does not rescue the GPU Strimer: 32 frames instead of 48 still peaks at 12513 B, and
32 frames over an 8-beat loop is visibly choppy. Colour depth does, and costs only depth:

| Colour depth | neon-runner, GPU strimer, worst over 70..180 bpm |
|---|---|
| 6-bit | 18408 B |
| 5-bit | 12806 B |
| 4-bit | 8160 B |

So `effect.fit_loop` drops 6 -> 5 -> 4 for the one device that needs it and reports the depth used;
below 4-bit the whole switch is refused before anything is sent. The floor has real headroom: at
4-bit the worst measured is neon-runner's GPU Strimer at 8160 B, 4128 B under the cap.

## What Neon Runner costs now

Free-running, against the live registry, all six groups driven, 46336 B in 724 packets:

| Device | Frames x LEDs | Compressed | Depth | Peak | Dimmest frame peak |
|---|---|---|---|---|---|
| rear fans | 48 x 52 | 4011 B | 6-bit | 124 | 116 |
| side fans | 48 x 52 | 4072 B | 6-bit | 124 | 112 |
| GPU strimer | 48 x 174 | 8071 B | 5-bit | 120 | 112 |
| bottom fans | 48 x 78 | 5795 B | 6-bit | 124 | 116 |
| 24-pin strimer | 48 x 132 | 9995 B | 6-bit | 124 | 116 |
| HS II S1 | 48 x 24 | 1854 B | 6-bit | 124 | 108 |

At 120 bpm with music the loop is busier: 54528 B in 852 packets, the GPU Strimer at 4-bit and the
24-pin Strimer at 5-bit, peaks 212-240. No device plays a dark frame in either case.

Giving the profile `frames_per_beat = 5` under `[wireless]` would buy the GPU Strimer a bit back
(15450 B at 6-bit, so 5-bit rather than 4-bit) for 40 frames instead of 48. That is a look decision,
not a correctness one, and the profile is left as written.
