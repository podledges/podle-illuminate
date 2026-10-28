"""Signal interface: a source of named float values (time, audio bands, temperatures, ...)."""

from __future__ import annotations


class Signal:
    """Subclasses keep `self.values` up to date and return it from read().

    Rules:
    - read() never blocks and returns the *same* dict every call, updated in place
      (no new keys after the first read), so the engine's hot loop doesn't allocate.
    - A signal that needs a background thread (audio capture, sensors) starts it in start(),
      writes plain floats into `self.values` from that thread (dict item assignment is atomic
      under the GIL), keeps any internal queue bounded, and joins the thread in stop().
    - stop() is idempotent.
    """

    name = "base"

    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def read(self) -> dict[str, float]:
        return self.values
