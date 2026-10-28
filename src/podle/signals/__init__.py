"""Signal registry. Add a new source here once its module exists."""

from __future__ import annotations

from podle.signals.base import Signal
from podle.signals.clock import Clock
from podle.signals.fake_audio import FakeAudio

SIGNALS: dict[str, type[Signal]] = {
    Clock.name: Clock,
    FakeAudio.name: FakeAudio,
}


def make_signal(name: str) -> Signal:
    try:
        return SIGNALS[name]()
    except KeyError:
        raise ValueError(f"unknown signal {name!r}; known: {', '.join(SIGNALS)}") from None
