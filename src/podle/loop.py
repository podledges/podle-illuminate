"""Render whole loops for devices that play uploaded animations instead of taking per-frame streams.

The Lian Li wireless devices loop an uploaded [frames, leds, 3] animation on their own (L-Connect uses
300–400 frames at ~54 ms, with a compressed-size cap of 12288 bytes). A wireless output will render a loop
here, upload it, and re-render/re-upload when the profile or tempo changes. The preview stays per-frame.

To make a loop seamless, a theme lists its speed params (cycles per second) in `LOOP_SPEEDS`;
`fit_to_loop` rounds each to a whole number of cycles per loop. A theme can also take over completely by
defining `render_loop(params, signals, out_loop, interval)`, where `out_loop` maps device names to
[frames, leds, 3] arrays.
"""

from __future__ import annotations

import math
from types import ModuleType
from typing import Callable

import numpy as np

from podle.config import Device
from podle.wireless.effect import QUANTIZE_BITS, quantize_

SignalsAt = Callable[[float], dict]


def fit_to_loop(theme: ModuleType, params: dict, period: float) -> dict:
    """Copy of params with each LOOP_SPEEDS entry rounded to whole cycles per `period` (min 1, sign kept)."""
    fitted = dict(params)
    for key in getattr(theme, "LOOP_SPEEDS", ()):
        v = params[key]
        if v:
            cycles = max(1, round(abs(v) * period))
            fitted[key] = math.copysign(cycles / period, v)
    return fitted


def tempo_loop(bpm: float, beats: int = 4, max_frames: int = 400, min_interval: float = 0.054) -> tuple[int, float]:
    """(frames, interval) for a loop exactly `beats` long at `bpm`, with frames ≥ min_interval apart.

    The device stores interval in whole ms (TODO(phase0): confirm), so long runs will drift slightly
    from the music. Re-sync by re-uploading.
    """
    period = beats * 60.0 / bpm
    frames = max(1, min(max_frames, int(period / min_interval)))
    return frames, period / frames


class LoopBuffer:
    """One preallocated uint8 [frames, led_count, 3] array per device, reused across renders."""

    def __init__(
        self, devices: list[Device], frames: int, interval: float, quantize_bits: int | None = QUANTIZE_BITS
    ):
        """`quantize_bits` drops low colour bits after each render so loops stay under the devices'
        12288-byte compressed cap (a smooth 300-frame loop shrinks ~7x at 6 bits). None disables it.

        A busy loop on a big device can still overflow at this depth; `effect.fit_loop` drops further
        at upload time, for that device alone."""
        if frames < 1 or interval <= 0:
            raise ValueError("frames must be ≥ 1 and interval > 0")
        self.frames = frames
        self.interval = interval
        self.quantize_bits = quantize_bits
        self.data: dict[str, np.ndarray] = {
            d.name: np.zeros((frames, d.led_count, 3), np.uint8) for d in devices
        }
        # Per-frame {device: [leds, 3] view} dicts, so plain render() can write into each frame.
        self._frame_views = [{name: arr[i] for name, arr in self.data.items()} for i in range(frames)]

    @property
    def period(self) -> float:
        return self.frames * self.interval

    def render(
        self,
        theme: ModuleType,
        params: dict,
        signals: dict | None = None,
        signals_at: SignalsAt | None = None,
        start: float = 0.0,
    ) -> dict[str, np.ndarray]:
        """Fill every frame. `signals` is a fixed snapshot; `signals_at(t)` instead gives per-frame
        values (e.g. `FakeAudio(bpm).at` for a tempo-synced beat). Pass params already fitted with
        `fit_to_loop` for a seamless loop. `start` is the time of the first frame, so a loop can go
        on from where the previous one is."""
        snapshot = signals if signals is not None else {}
        custom = getattr(theme, "render_loop", None)
        if custom is not None and signals_at is None:
            custom(params, snapshot, self.data, self.interval)
        else:
            for i, frame in enumerate(self._frame_views):
                t = start + i * self.interval
                theme.render(t, signals_at(t) if signals_at else snapshot, params, frame)
        if self.quantize_bits is not None:
            for arr in self.data.values():
                quantize_(arr, self.quantize_bits)
        return self.data
