"""Base class for reactions. See `podle/reactions/__init__.py` for the profile format."""

from __future__ import annotations

import math

import numpy as np

from podle.config import Device


class Reaction:
    DEFAULTS: dict = {}

    def __init__(self, cfg: dict, devices: list[Device]):
        unknown = set(cfg) - {"type", "source", "targets", "smooth", *self.DEFAULTS}
        if unknown:
            raise ValueError(f"reaction {cfg.get('type')!r}: unknown option(s) {', '.join(sorted(unknown))}")
        self.opts = {**self.DEFAULTS, **cfg}
        self.source = cfg.get("source", "level")
        self.smooth_s = float(cfg.get("smooth", 0.0))
        targets = cfg.get("targets")
        self.devices = [d for d in devices if not targets or {d.kind, d.role, d.name} & set(targets)]
        if targets and not self.devices:
            raise ValueError(f"reaction {cfg.get('type')!r}: targets {targets} match no device")
        # One float scratch buffer per targeted device, allocated once.
        self._scratch = {d.name: np.zeros((d.led_count, 3), np.float32) for d in self.devices}
        self._value = 0.0
        self._last_t: float | None = None

    def value(self, t: float, signals: dict) -> float:
        """The source signal, optionally smoothed over `smooth` seconds."""
        x = float(signals.get(self.source, 0.0))
        if self.smooth_s <= 0 or self._last_t is None:
            self._value = x
        else:
            dt = max(t - self._last_t, 0.0)
            self._value += (x - self._value) * (1.0 - math.exp(-dt / self.smooth_s))
        self._last_t = t
        return self._value

    def apply(self, t: float, signals: dict, frames: dict[str, np.ndarray]) -> None:
        raise NotImplementedError
