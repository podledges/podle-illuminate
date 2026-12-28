"""Audio Pulse: brightness follows `beat`, colour slides cool → hot with `bass`, strong beats flash
toward white. Works with `fake_audio` now and the real audio signal later (same keys)."""

from __future__ import annotations

import numpy as np

from podle.themes._lib import blend, emit, lerp, scratch, wave

PALETTE = {"cool": "#2D5BFF", "hot": "#FF2D6F", "flash": "#FFFFFF"}
DEFAULTS = {
    "floor": 0.12,  # brightness with no beat
    "max_brightness": 0.9,
    "sweep": 0.3,  # how much a slow wave around each device shifts the colour
    "sweep_speed": 0.2,
    "flash": 0.45,  # how far a full beat pulls toward the flash colour
}

# What it draws with music off: lit and still, not the near-dark floor.
REST = {"beat": 0.5, "bass": 0.35}

# Params in cycles per second; rounded to whole cycles per loop when rendering uploadable loops.
LOOP_SPEEDS = ("sweep_speed",)


def render(t, signals, params, out):
    pal = params["palette"]
    devices = params["devices"]
    beat = signals.get("beat", 0.0)
    bass = signals.get("bass", 0.0)
    gain = params["floor"] + (params["max_brightness"] - params["floor"]) * beat
    flash = params["flash"] * beat * beat * beat
    sweep = params["sweep"]
    for name, buf in out.items():
        dev = devices[name]
        n = len(buf)
        m = scratch("m", n)
        f = scratch("f", n, 3)

        # colour position = bass, nudged by a slow wave so devices aren't flat
        np.subtract(dev.pos, t * params["sweep_speed"] - dev.order * 0.25, out=m)
        wave(m, m)
        m *= sweep
        m += bass * (1.0 - sweep)
        lerp(f, pal["cool"], pal["hot"], m)

        m.fill(flash)
        blend(f, pal["flash"], m)
        emit(buf, f, gain)
