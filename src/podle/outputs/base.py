"""Output interface: somewhere frames go (browser preview, L-Connect, the wireless dongle)."""

from __future__ import annotations

import numpy as np


class Output:
    """Lifecycle: open() once, send() every tick, close() once.

    - send(frames) gets the engine's buffers ({device name: uint8 [led_count, 3]}). Copy what you
      need into your own preallocated storage; don't keep references or allocate per call.
    - close() must be idempotent and safe to call even if open() failed part-way.
    """

    name = "base"

    def open(self) -> None:
        pass

    def send(self, frames: dict[str, np.ndarray]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass
