"""Neon Runner: a violet night with a cyan plasma breathing through it, and neon comets that run
around every fan ring and down both Strimers, each dragging a long trail behind a hot core.

Nothing here flashes. The music moves things instead: loud passages push the comets forward, stretch
their trails and lift the glow, while bass, mid and treble light up different parts of each device so
the whole case reads as a moving landscape rather than a lamp being switched on and off.
"""

from __future__ import annotations

import numpy as np

from podle.themes._lib import blend, bump, emit, lerp, scratch, wave, wrap_dist

PALETTE = {
    "deep": "#1A0B4E",  # violet night
    "ice": "#00E5FF",  # neon cyan
    "glow": "#FF2BD6",  # neon magenta
    "head": "#FFE8B0",  # hot amber comet core
}
DEFAULTS = {
    "brightness": 0.6,
    # Plasma: two waves crossing at different speeds and scales, so the base never sits still.
    "drift": 0.03,  # slow wave, turns per second
    "counter_drift": 0.047,  # fine wave, runs the other way
    "plasma_detail": 2,  # whole cycles of the fine wave per segment (must be a whole number)
    # Comets.
    "comets": 2,  # heads per segment; even ones run cyan, odd ones magenta
    "comet_speed": 0.22,  # turns per second
    "comet_trail": 0.45,  # trail length in turns
    "comet_amount": 0.85,  # how far a trail pulls toward its neon colour
    "head_amount": 0.75,  # how far the core pulls toward the hot colour
    "head_width": 0.05,  # core size in turns
    "seg_stagger": 0.27,  # phase shift between fans / strimer rows
    "device_offset": 0.37,  # phase shift between devices
    # Audio, all of it smooth.
    "surge": 0.10,  # turns the comets jump forward at full level
    "trail_stretch": 0.5,  # how much louder music lengthens the trails
    "swell": 0.45,  # how much louder music lifts the brightness
    "shimmer": 0.35,  # depth of the bass / mid / treble landscape
}

REST = {}  # listens to the music itself, and looks right without any

# Params in cycles per second; rounded to whole cycles per loop when rendering uploadable loops.
LOOP_SPEEDS = ("drift", "counter_drift", "comet_speed")


def render(t, signals, params, out):
    pal = params["palette"]
    devices = params["devices"]

    level = signals.get("level", 0.0)
    bass = signals.get("bass", 0.0)
    mid = signals.get("mid", 0.0)
    treble = signals.get("treble", 0.0)

    n_comets = int(params["comets"])
    detail = float(int(params["plasma_detail"]))
    trail = params["comet_trail"] * (1.0 + params["trail_stretch"] * level)
    head_w = params["head_width"]
    stagger = params["seg_stagger"]
    # A constant phase push: lively while the music changes, still seamless inside an uploaded loop.
    run = t * params["comet_speed"] + params["surge"] * level

    for name, buf in out.items():
        dev = devices[name]
        n = len(buf)
        m = scratch("m", n)
        a = scratch("a", n)
        d = scratch("d", n)
        s = scratch("s", n)
        h = scratch("h", n)
        ta = scratch("ta", n)
        tb = scratch("tb", n)
        th = scratch("th", n)
        g = scratch("g", n)
        f = scratch("f", n, 3)
        offset = dev.order * params["device_offset"]

        # Base: two waves crossing. One slow and wide, one finer running the other way.
        np.multiply(dev.seg, 0.21, out=m)
        m += dev.pos
        m += offset + t * params["drift"]
        wave(m, m)

        np.multiply(dev.pos, detail, out=a)
        a -= t * params["counter_drift"]
        a += offset * 0.5
        wave(a, a)

        m += a
        m *= 0.5
        lerp(f, pal["deep"], pal["ice"], m)

        # Comets: heads chase around each segment, trails fade out behind them.
        ta.fill(0.0)
        tb.fill(0.0)
        th.fill(0.0)
        for k in range(n_comets):
            # Distance *behind* this head, measured the way it travels, in [0, 1).
            np.multiply(dev.seg, stagger, out=d)
            np.subtract(d, dev.pos, out=d)
            d += run + offset + k / n_comets
            np.mod(d, 1.0, out=d)

            bump(d, trail, s)
            bump(d, head_w, h)
            acc = ta if k % 2 == 0 else tb
            np.maximum(acc, s, out=acc)
            np.maximum(th, h, out=th)

        np.multiply(ta, params["comet_amount"], out=ta)
        blend(f, pal["ice"], ta)
        np.multiply(tb, params["comet_amount"], out=tb)
        blend(f, pal["glow"], tb)
        np.multiply(th, params["head_amount"], out=th)
        blend(f, pal["head"], th)

        # Spectrum landscape: bass, mid and treble each own a third of every ring / row.
        shimmer = params["shimmer"]
        wrap_dist(dev.pos, 0.0, d)
        bump(d, 0.5, g)
        g *= bass
        wrap_dist(dev.pos, 1.0 / 3.0, d)
        bump(d, 0.5, s)
        s *= mid
        g += s
        wrap_dist(dev.pos, 2.0 / 3.0, d)
        bump(d, 0.5, s)
        s *= treble
        g += s

        np.multiply(g, shimmer, out=g)
        g += 1.0 - shimmer * 0.5
        g *= params["brightness"] * (1.0 + params["swell"] * level)
        emit(buf, f, g)
