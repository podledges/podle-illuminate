"""Pulse: on each beat, the lights flash toward a colour, then fade back to the theme.

    [[reaction]]
    type = "pulse"
    source = "beat"          # anything that spikes: beat, onset, bass
    color = "#FFFFFF"        # flash colour
    amount = 0.5             # how far a full hit pulls toward the colour (0..1)
    sharpness = 2.0          # higher = shorter, punchier flashes
    targets = ["strimer"]
"""

from __future__ import annotations

import numpy as np

from podle.config import hex_to_rgb
from podle.reactions.base import Reaction


class Pulse(Reaction):
    DEFAULTS = {"color": "#FFFFFF", "amount": 0.5, "sharpness": 2.0}

    def __init__(self, cfg, devices):
        super().__init__({"source": "beat", **cfg}, devices)
        self._color = hex_to_rgb(self.opts["color"]).astype(np.float32)

    def apply(self, t, signals, frames):
        o = self.opts
        x = min(max(self.value(t, signals), 0.0), 1.0) ** o["sharpness"]
        m = o["amount"] * x
        if m <= 1e-4:
            return
        for d in self.devices:
            buf = frames.get(d.name)
            if buf is None:  # not in this frame set: a wireless loop leaves out what it can't drive
                continue
            f = self._scratch[d.name]
            # f = buf + (color - buf) * m
            np.subtract(self._color, buf, out=f)
            f *= m
            f += buf
            np.copyto(buf, f, casting="unsafe")


REACTION = Pulse
