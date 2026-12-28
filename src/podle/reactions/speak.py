"""Speak: calm and dimmer while nobody talks, brighter and swelling while a voice agent speaks.

    [[voice]]
    type = "speak"
    idle = 0.55              # brightness while nobody speaks (1 = as the theme drew it)
    low = 0.95               # while speaking, at the quietest syllable
    high = 1.6               # while speaking, at the loudest
    smooth = 0.25            # seconds to ease between the two looks
"""

from __future__ import annotations

import numpy as np

from podle.reactions.base import Reaction


class Speak(Reaction):
    DEFAULTS = {"idle": 0.55, "low": 0.95, "high": 1.6}

    def __init__(self, cfg, devices):
        super().__init__({"source": "voice.speaking", "smooth": 0.25, **cfg}, devices)
        if not 0 <= self.opts["idle"] <= self.opts["low"] <= self.opts["high"]:
            raise ValueError("speak: needs 0 <= idle <= low <= high")

    def apply(self, t, signals, frames):
        o = self.opts
        speaking = min(max(self.value(t, signals), 0.0), 1.0)
        voice = min(max(signals.get("voice", 0.0), 0.0), 1.0)
        gain = o["idle"] + (o["low"] + (o["high"] - o["low"]) * voice - o["idle"]) * speaking
        for d in self.devices:
            buf = frames.get(d.name)
            if buf is None:  # not in this frame set: a wireless loop leaves out what it can't drive
                continue
            f = self._scratch[d.name]
            np.multiply(buf, gain, out=f)
            np.minimum(f, 255.0, out=f)
            np.copyto(buf, f, casting="unsafe")


REACTION = Speak
