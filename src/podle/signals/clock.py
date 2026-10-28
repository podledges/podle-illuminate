"""`t` (seconds since start) and `dt` (seconds since the previous read)."""

from __future__ import annotations

import time

from podle.signals.base import Signal


class Clock(Signal):
    name = "clock"

    def __init__(self) -> None:
        super().__init__()
        self.values.update(t=0.0, dt=0.0)
        self._t0 = self._last = time.perf_counter()

    def start(self) -> None:
        self._t0 = self._last = time.perf_counter()

    def read(self) -> dict[str, float]:
        now = time.perf_counter()
        v = self.values
        v["t"] = now - self._t0
        v["dt"] = now - self._last
        self._last = now
        return v
