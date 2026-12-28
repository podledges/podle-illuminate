"""Signal registry. Add a new source here once its module exists."""

from __future__ import annotations

from podle.signals.app_audio import AppAudio
from podle.signals.audio import SystemAudio
from podle.signals.base import Signal
from podle.signals.clock import Clock
from podle.signals.fake_audio import FakeAudio
from podle.signals.focus import Focus
from podle.signals.voice import VoiceFeed

SIGNALS: dict[str, type[Signal]] = {
    Clock.name: Clock,
    FakeAudio.name: FakeAudio,
    SystemAudio.name: SystemAudio,
    AppAudio.name: AppAudio,
    Focus.name: Focus,
    VoiceFeed.name: VoiceFeed,
}


def make_signal(name: str) -> Signal:
    try:
        return SIGNALS[name]()
    except KeyError:
        raise ValueError(f"unknown signal {name!r}; known: {', '.join(SIGNALS)}") from None
