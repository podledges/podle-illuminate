"""Fixed-rate loop: read signals -> theme render -> send to outputs.

One uint8 buffer per device ([led_count, 3]) is allocated here and reused every tick.
"""

from __future__ import annotations

import time
from collections import deque
from contextlib import ExitStack
from typing import Callable, Iterable

import numpy as np

from podle.config import Device
from podle.outputs.base import Output
from podle.signals.base import Signal

RenderFn = Callable[[float, dict, dict, dict], None]


class Engine:
    def __init__(
        self,
        devices: list[Device],
        render: RenderFn,
        params: dict,
        signals: Iterable[Signal] = (),
        outputs: Iterable[Output] = (),
        fps: float = 30.0,
    ):
        if fps <= 0:
            raise ValueError("fps must be positive")
        self.render = render
        self.params = params
        self.signals = list(signals)
        self.outputs = list(outputs)
        self.fps = float(fps)
        self.frames: dict[str, np.ndarray] = {
            d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices
        }
        # One dict reused every tick. Seed it now so its keys never grow in the hot loop.
        self.signal_values: dict[str, float] = {}
        for s in self.signals:
            self.signal_values.update(s.read())
        self.ticks = 0
        self._running = False
        self._calls: deque[Callable[[], None]] = deque()

    def call_soon(self, fn: Callable[[], None]) -> None:
        """Run `fn` on the engine thread before the next tick (thread-safe). Used for live changes."""
        self._calls.append(fn)

    def tick(self, t: float) -> None:
        """One frame. Allocation-free as long as signals, theme and outputs are."""
        while self._calls:
            self._calls.popleft()()
        values = self.signal_values
        for s in self.signals:
            values.update(s.read())
        self.render(t, values, self.params, self.frames)
        for o in self.outputs:
            o.send(self.frames)
        self.ticks += 1

    def stop(self) -> None:
        self._running = False

    def run(self, duration: float | None = None, on_ready: Callable[[], None] | None = None) -> None:
        """Run until stop(), Ctrl+C, or `duration` seconds. Signals and outputs are always closed."""
        period = 1.0 / self.fps
        # ExitStack is our try/finally: each close/stop is registered before its open/start,
        # so a half-opened output is still closed (close() must be idempotent).
        with ExitStack() as stack:
            for s in self.signals:
                stack.callback(s.stop)
                s.start()
            for o in self.outputs:
                stack.callback(o.close)
                o.open()
            self._running = True
            try:
                if on_ready:
                    on_ready()
                start = next_at = time.perf_counter()
                end = None if duration is None else start + duration
                while self._running:
                    now = time.perf_counter()
                    if end is not None and now >= end:
                        break
                    self.tick(now - start)
                    next_at += period
                    delay = next_at - time.perf_counter()
                    if delay > 0:
                        time.sleep(delay)
                    else:
                        next_at = time.perf_counter()  # fell behind: drop frames, don't spiral
            except KeyboardInterrupt:
                pass
            finally:
                self._running = False
