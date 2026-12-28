# Writing a theme

A theme is one Python file in `src/podle/themes/`. Drop in a file and it shows up in `illuminate list`.

## The contract

```python
def render(t, signals, params, out):
    ...
```

| Argument | What it is |
|---|---|
| `t` | Seconds since the engine started (float). |
| `signals` | `dict[str, float]`, the merged values of the profile's signals: `t`, `dt` from `clock`; `beat`, `bass`, `mid`, `treble`, `level` (all 0–1) from `audio` or `fake_audio`. That is music mode; in off and voice mode you get only your `REST` (see Rules, and `docs/reactivity.md`). Use `signals.get(key, 0.0)` so the theme still runs without that signal. |
| `params` | Your `DEFAULTS` overridden by the profile's `[params]`, plus `params["palette"]` (`{name: float32 RGB array, 0–255}`) and `params["devices"]` (`{name: Device}`). |
| `out` | `{device name: uint8 array [led_count, 3]}`. Write RGB into these **in place**. |

Each `Device` tells you where its LEDs are, so you don't need to know the hardware geometry:

- `kind`: `"pump"`, `"fans"` or `"strimer"`. `role`: a free tag such as `"gpu"` or `"atx"`.
- `pos[i]`: LED *i*'s place in its segment, in [0, 1). That's the angle around a ring (pump, each fan) or the distance along a strimer row.
- `seg[i]`: which fan or strimer row LED *i* belongs to. `segments`, `per_segment`: counts.
- `order`: the device's index in `devices.toml`, handy for offsetting devices from each other.

The LED counts in `devices.toml` are real, but the LED ordering and the strimer row counts are still guesses.
Use `pos` and `seg` rather than hard-coded indices, and your theme will keep working when those get fixed.

## Rules

1. **Don't allocate per frame.** `render` runs 30 times a second forever. Use `out=` arguments and
   the helpers in `podle.themes._lib`. `scratch(key, n)` / `scratch(key, n, 3)` hands you a reusable
   float32 buffer. Avoid `a * b` on arrays (it creates a new array); write `np.multiply(a, b, out=buf)`.
   `tests/test_engine.py` runs every profile for 10k ticks under `tracemalloc` and fails on growth.
2. **Be deterministic.** The same `t` and `signals` must give the same output. No `random` (if you
   want sparkle, derive it from `t`), and no state carried between frames.
3. **Stay in range.** Finish with `emit()`, `mix()` or `fill()`, which clip to 0–255 and write uint8.
4. **Say if you listen.** A theme that reads sound itself defines `REST`, the signals it is drawn with while music is off (`{}` for none).
5. **Declare your speeds.** List every "cycles per second" param in `LOOP_SPEEDS`, for example
   `LOOP_SPEEDS = ("fan_speed",)`. See below.

## Loops (for the wireless devices)

The wireless fans, strimers and pump don't take a live stream. They play an uploaded loop of
`[frames, leds, 3]` frames, up to about 400 frames at about 54 ms each. The preview stays live, but the
wireless output will render a whole loop with `podle.loop`:

```python
from podle.loop import LoopBuffer, fit_to_loop, tempo_loop

frames, interval = tempo_loop(bpm=120, beats=4)        # or LoopBuffer(devices, 400, 0.054)
loop = LoopBuffer(devices, frames, interval)           # preallocated, reusable
params = fit_to_loop(theme, params, loop.period)       # round LOOP_SPEEDS to whole cycles = seamless
data = loop.render(theme, params, signals_snapshot)    # or signals_at=FakeAudio(bpm=120).at
# data: {device name: uint8 [frames, leds, 3]}
```

`render` is called once per frame with `t = i * interval`. If your theme is periodic in `t` and every
speed is in `LOOP_SPEEDS`, the last frame flows into the first. For special cases, a theme can define
`render_loop(params, signals, out_loop, interval)` and fill the loop arrays itself.

### The size cap, and what a busy theme pays for it

A device accepts at most 12288 compressed bytes per loop, and L-Connect's codec only packs repeats:
a ring-wide gradient repeats nothing. The 174-LED GPU Strimer therefore holds about half a byte per
LED per frame, and a detailed theme can overflow there while the same loop fits every smaller device
with room to spare. The tempo loop is the tight one - every frame sits at a different point in the
bar, so it compresses worse than the free-running loop a silent room gets.

`effect.fit_loop` pays for the fit in colour depth, one device at a time: 6-bit, then 5, then 4. The
frames, their order, the frame rate and the seam are never touched, and `illuminate run`/`serve`
print which devices went out below 6-bit when they stop. Below 4-bit nothing is sent at all - the
whole switch is refused before the first byte, so the case can never end up split between two
profiles. `tests/test_wireless_transport.py` renders every profile free-running and across the
tempo range and fails if any device cannot be fitted.

So a theme is not required to fit at full depth, but it is worth knowing what yours costs. Broad
shapes, long gradients and few simultaneous moving parts keep the depth; per-LED detail spends it.

## Helpers (`podle.themes._lib`)

| Helper | Does |
|---|---|
| `wave(x, out)` | `0.5 + 0.5·cos(2π·x)`. `x` is in turns. |
| `wrap_dist(pos, c, out)` | Distance from `c` around a loop of length 1. |
| `bump(d, width, out)` | Smooth falloff from 1 at `d=0` to 0 at `d=width`. |
| `lerp(f, a, b, m)` | Float colours `f = a + (b−a)·m`. |
| `blend(f, c, m)` | Pull `f` toward colour `c` by `m`. |
| `emit(out, f, gain)` | `out = clip(f·gain)` as uint8. `gain` is a scalar or per-LED array. |
| `mix(out, a, b, m, gain)` / `fill(out, c, gain)` | One-liners for the above. |

## Example

```python
"""Ember: a slow orange breathing glow, faster on the beat."""
import numpy as np
from podle.themes._lib import mix, scratch, wave

PALETTE = {"low": "#401000", "high": "#FF7A1A"}
DEFAULTS = {"brightness": 0.6, "speed": 0.1}
REST = {}  # reads the beat itself, and looks right without it

def render(t, signals, params, out):
    pal, devices = params["palette"], params["devices"]
    speed = params["speed"] * (1.0 + signals.get("beat", 0.0))
    for name, buf in out.items():
        dev = devices[name]
        m = scratch("m", len(buf))
        np.add(dev.pos, dev.order * 0.2 - t * speed, out=m)
        mix(buf, pal["low"], pal["high"], wave(m, m), params["brightness"])
```

Then add a profile, `profiles/ember.toml`:

```toml
name = "Ember"
theme = "ember"
signals = ["clock", "fake_audio"]

[palette]
high = "#FF9A3A"   # override a theme colour

[params]
brightness = 0.5
```

Run it with `illuminate run ember --output preview --open`. Edit the theme, press Ctrl+C, and run it again.
Before you commit, run `pytest`. It renders every theme and checks every profile.
