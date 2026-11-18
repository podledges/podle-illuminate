"""Pink Nebula: a dark saturated pink cloud that drifts, breathes and sparkles without repeating.

Three layers compose the look:
- a nebula field: three drift waves at mutually irrational speeds and different spatial scales,
  so the brightness pattern across each ring and strip evolves and never comes back;
- a breath envelope: two incommensurate slow sines per device, shaped to dwell near the dark end,
  echoing the ~14 s Pink Atmosphere lamp breath without ever locking to it;
- sparkles: every LED carries its own hashed phases on two incommensurate glint waves, and a
  warm-white glint surfaces only in the rare moments both waves peak together, like stars
  condensing out of the cloud. Derived from `t`, so still deterministic and stateless.

Strimers drift against each other (the ATX side runs backwards). Everything is dim by design:
atmosphere, not illumination.

Live outputs render this straight off the clock and never repeat. The wireless devices can only
play an uploaded loop, so `profiles/pink-nebula.toml` asks for a long one: 280 frames x 0.1 s, a
seamless 28 s loop. `podle.loop.fit_to_loop` rounds every LOOP_SPEEDS param to whole cycles in it,
and 28 s is the length that spreads these speeds over four rates - 1 cycle for all three drift
waves, 2 for the breath (exactly the lamps' 14 s), 3 for the second breath and the first glint
wave, 5 for the second - instead of flattening them onto one.
"""

from __future__ import annotations

import math

import numpy as np

from podle.themes._lib import blend, emit, lerp, scratch, wave

_SQRT2 = math.sqrt(2.0)
_PHI = (math.sqrt(5.0) - 1.0) / 2.0  # golden ratio conjugate, the "most irrational" ratio
TAU = 2.0 * math.pi

PALETTE = {
    "night": "#290215",  # near-black plum, the nebula floor
    "core": "#BF0A64",  # deep saturated pink, hs(330, 95) at three-quarter value
    "flare": "#FF148C",  # hot pink, only where the field crests
    "star": "#FFD4E8",  # soft pink-white, sparkles only
}
DEFAULTS = {
    "fan_brightness": 0.32,
    "strimer_brightness": 0.24,
    "pump_brightness": 0.30,
    "breath": 0.07,  # main breath, cycles/s: ~14.3 s live, exactly 14 s in the 28 s wireless loop
    "breath_b": 0.07 * _SQRT2,  # second breath; irrational ratio, never aligns with the first
    "breath_floor": 0.35,  # how dark the dimmest point of a breath gets
    "drift_a": 0.023,  # nebula drift turns/s; the three are mutually irrational
    "drift_b": 0.023 * _PHI,
    "drift_c": 0.023 * _SQRT2 / 3.0,
    "crest": 0.72,  # field level where the flare colour starts to show
    "spark_a": 0.117,  # the two glint waves, cycles/s; irrational ratio, so glints stay sporadic
    "spark_b": 0.117 * _SQRT2,
    "spark_cut": 0.93,  # how aligned the waves must be for a glint; higher = rarer, shorter
    "spark_amount": 0.8,  # how far a glint pulls toward the star colour
}

# Params in cycles per second; rounded to whole cycles per loop when rendering uploadable loops,
# so a profile's [wireless] loop length decides what the hardware really plays.
LOOP_SPEEDS = ("breath", "breath_b", "drift_a", "drift_b", "drift_c", "spark_a", "spark_b")

_BRIGHTNESS = {"fans": "fan_brightness", "strimer": "strimer_brightness", "pump": "pump_brightness"}


def render(t, signals, params, out):
    pal = params["palette"]
    devices = params["devices"]
    for name, buf in out.items():
        dev = devices[name]
        n = len(buf)
        direction = -1.0 if dev.role == "atx" else 1.0
        phase = dev.order * 0.37

        # Breath: two incommensurate sines, squared so the lights dwell near the dark end.
        # The small per-device offsets make the breath ripple across the case, not flatten out.
        b1 = 0.5 + 0.5 * math.sin(TAU * (t * params["breath"] + dev.order * 0.035))
        b2 = 0.5 + 0.5 * math.sin(TAU * (t * params["breath_b"] + dev.order * 0.05 + 0.31))
        env = 0.62 * b1 + 0.38 * b2
        env *= env
        env = params["breath_floor"] + (1.0 - params["breath_floor"]) * env

        m = scratch("m", n)  # the nebula field
        w = scratch("w", n)
        s = scratch("s", n)
        f = scratch("f", n, 3)

        # Field wave 1: one cycle per segment, drifting forward.
        np.multiply(dev.seg, 0.31, out=s)
        s += dev.pos
        s += phase + direction * (t * params["drift_a"])
        wave(s, m)

        # Field wave 2: finer, drifting the other way.
        np.multiply(dev.pos, 2.0, out=w)
        np.multiply(dev.seg, 0.53, out=s)
        s += w
        s += 0.4 * phase - direction * (t * params["drift_b"])
        wave(s, w)
        m += w

        # Field wave 3: whole segments swelling together, slowest of all.
        np.multiply(dev.seg, 0.71, out=s)
        s += dev.order * 0.19 + t * params["drift_c"]
        wave(s, w)
        m += w
        m *= 1.0 / 3.0

        # Colour: night -> core across the field, flare only where it crests.
        lerp(f, pal["night"], pal["core"], m)
        np.subtract(m, params["crest"], out=w)
        w *= 1.0 / (1.0 - params["crest"])
        np.clip(w, 0.0, 1.0, out=w)
        np.square(w, out=w)
        blend(f, pal["flare"], w)

        # Sparkles: hash a stable phase pair per LED, ride two incommensurate glint waves with
        # them, and let a glint surface only where both waves peak at once. Each LED glints for
        # under a second every twenty-odd seconds, each on its own schedule.
        h = scratch("h", n)
        np.multiply(dev.pos, 12.9898, out=h)
        np.multiply(dev.seg, 7.233, out=s)
        h += s
        h += dev.order * 3.719
        np.sin(h, out=h)
        h *= 1021.17
        np.mod(h, 1.0, out=h)  # phase on the first glint wave

        g = scratch("g", n)
        np.multiply(h, 61.167, out=g)
        np.sin(g, out=g)
        g *= 1021.17
        np.mod(g, 1.0, out=g)  # independent phase on the second

        p = scratch("p", n)
        np.add(h, t * params["spark_a"], out=p)
        wave(p, p)
        g += t * params["spark_b"]
        wave(g, g)
        p *= g
        cut = params["spark_cut"]
        np.subtract(p, cut, out=p)
        p *= 1.0 / (1.0 - cut)
        np.clip(p, 0.0, 1.0, out=p)
        np.square(p, out=p)  # soften the rise and fall
        p *= params["spark_amount"]
        blend(f, pal["star"], p)

        emit(buf, f, params[_BRIGHTNESS[dev.kind]] * env)
