"""Intensity: brightness follows a signal, colours stay exactly as the theme drew them.

    [[reaction]]
    type = "intensity"
    source = "app.discord"   # e.g. voice chat -> calm swells
    floor = 0.25             # brightness at silence (0..1)
    ceiling = 1.0            # brightness at full signal
    curve = 1.5              # >1 = calmer (only loud moments push it up), <1 = jumpier
    smooth = 0.15            # seconds; softens flicker
"""

from __future__ import annotations

import numpy as np

from podle.reactions.base import Reaction


class Intensity(Reaction):
    DEFAULTS = {"floor": 0.25, "ceiling": 1.0, "curve": 1.0}

    def __init__(self, cfg, devices):
        super().__init__(cfg, devices)
        if min(self.opts["floor"], self.opts["ceiling"]) < 0 or self.opts["curve"] <= 0:
            raise ValueError("intensity: floor/ceiling must be >= 0 and curve > 0")

    def apply(self, t, signals, frames):
        o = self.opts
        x = min(max(self.value(t, signals), 0.0), 1.0) ** o["curve"]
        gain = o["floor"] + (o["ceiling"] - o["floor"]) * x
        for d in self.devices:
            buf = frames.get(d.name)
            if buf is None:  # not in this frame set: a wireless loop leaves out what it can't drive
                continue
            f = self._scratch[d.name]
            np.multiply(buf, gain, out=f)
            np.minimum(f, 255.0, out=f)  # gain >= 0, so only the top needs clamping
            np.copyto(buf, f, casting="unsafe")


REACTION = Intensity
