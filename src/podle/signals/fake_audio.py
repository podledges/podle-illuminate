"""Synthetic music: a 4/4 beat plus bass/mid/treble bands, all in [0, 1].

Stands in for the real WASAPI loopback signal (Phase 2), which will publish the same keys.
Values are a pure function of time, so `at(t)` is deterministic for tests.
"""

from __future__ import annotations

import math
import time

from podle.signals.base import Signal

TAU = 2.0 * math.pi


class FakeAudio(Signal):
    name = "fake_audio"

    def __init__(self, bpm: float = 120.0) -> None:
        super().__init__()
        self.bpm = bpm
        self._t0 = time.perf_counter()
        self.at(0.0)

    def start(self) -> None:
        self._t0 = time.perf_counter()

    def read(self) -> dict[str, float]:
        return self.at(time.perf_counter() - self._t0)

    def at(self, t: float) -> dict[str, float]:
        beats = t * self.bpm / 60.0
        phase = beats % 1.0
        downbeat = 1.0 if int(beats) % 4 == 0 else 0.7  # accent the first beat of each bar
        beat = downbeat * math.exp(-7.0 * phase)
        bass = 0.25 + 0.6 * beat + 0.15 * math.sin(TAU * t / 8.0)
        mid = 0.5 + 0.3 * math.sin(TAU * t * 0.7) + 0.15 * math.sin(TAU * t * 1.9)
        treble = 0.5 + 0.4 * math.sin(TAU * t * 3.1) * math.sin(TAU * t * 0.23)
        v = self.values
        v["beat"] = beat
        v["bass"] = min(max(bass, 0.0), 1.0)
        v["mid"] = min(max(mid, 0.0), 1.0)
        v["treble"] = min(max(treble, 0.0), 1.0)
        v["level"] = (v["bass"] + v["mid"] + v["treble"]) / 3.0
        return v
