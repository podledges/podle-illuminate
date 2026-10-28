"""Glacier Aurora: deep blue and ice blue drifting slowly, with soft green aurora bands rolling
across every device."""

from __future__ import annotations

import numpy as np

from podle.themes._lib import blend, emit, lerp, scratch, wave

PALETTE = {"deep": "#0B2A7A", "ice": "#4FC3F7", "aurora": "#2EF2B0"}
DEFAULTS = {
    "brightness": 0.55,
    "drift": 0.025,  # base colour turns per second
    "aurora_drift": 0.04,  # aurora band turns per second (runs the other way)
    "aurora_amount": 0.75,  # how far the bands pull toward the aurora colour
    "aurora_sharpness": 3,  # higher = thinner bands
    "device_offset": 0.37,  # phase shift between devices
}

# Params in cycles per second; rounded to whole cycles per loop when rendering uploadable loops.
LOOP_SPEEDS = ("drift", "aurora_drift")


def render(t, signals, params, out):
    pal = params["palette"]
    devices = params["devices"]
    for name, buf in out.items():
        dev = devices[name]
        n = len(buf)
        m = scratch("m", n)
        a = scratch("a", n)
        f = scratch("f", n, 3)
        offset = dev.order * params["device_offset"]

        # Base: deep ↔ ice, one slow wave around each ring / along each strip.
        np.multiply(dev.seg, 0.21, out=m)
        m += dev.pos
        m += offset + t * params["drift"]
        lerp(f, pal["deep"], pal["ice"], wave(m, m))

        # Aurora: two thin bands per segment, drifting the other way.
        np.multiply(dev.seg, 0.13, out=a)
        a += dev.pos
        a += dev.pos
        a += offset * 0.5 - t * params["aurora_drift"]
        wave(a, a)
        np.power(a, params["aurora_sharpness"], out=a)
        a *= params["aurora_amount"]
        blend(f, pal["aurora"], a)

        emit(buf, f, params["brightness"])
