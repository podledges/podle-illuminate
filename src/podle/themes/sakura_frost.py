"""Sakura Frost: fans flow warm white ↔ blush pink, strimers carry a pink pulse over warm white
(GPU and 24-pin in opposite directions), pump ring is static ice cyan."""

from __future__ import annotations

import numpy as np

from podle.themes._lib import bump, fill, mix, scratch, wave, wrap_dist

PALETTE = {"white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#5CE1E6"}
DEFAULTS = {
    "fan_brightness": 0.6,
    "fan_speed": 0.05,  # colour turns per second
    "fan_cycles": 1.0,  # white→pink→white cycles around each fan
    "fan_offset": 0.17,  # phase shift between neighbouring fans
    "strimer_brightness": 0.45,
    "pulse_speed": 0.12,  # strimer lengths per second
    "pulse_width": 0.22,  # fraction of the strimer length
    "pulse_strength": 0.9,
    "pump_brightness": 0.5,
}

# Params in cycles per second; rounded to whole cycles per loop when rendering uploadable loops.
LOOP_SPEEDS = ("fan_speed", "pulse_speed")


def render(t, signals, params, out):
    pal = params["palette"]
    devices = params["devices"]
    for name, buf in out.items():
        dev = devices[name]
        n = len(buf)
        m = scratch("m", n)
        if dev.kind == "fans":
            # phase = pos·cycles + (fan + device)·offset - t·speed
            tmp = scratch("tmp", n)
            m[:] = dev.seg
            m += dev.order
            m *= params["fan_offset"]
            np.multiply(dev.pos, params["fan_cycles"], out=tmp)
            m += tmp
            m -= t * params["fan_speed"]
            mix(buf, pal["white"], pal["pink"], wave(m, m), params["fan_brightness"])
        elif dev.kind == "strimer":
            direction = -1.0 if dev.role == "atx" else 1.0
            center = (t * params["pulse_speed"] * direction) % 1.0
            bump(wrap_dist(dev.pos, center, m), params["pulse_width"], m)
            m *= params["pulse_strength"]
            mix(buf, pal["white"], pal["pink"], m, params["strimer_brightness"])
        else:
            fill(buf, pal["cyan"], params["pump_brightness"])
