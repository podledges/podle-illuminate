import pytest

import podle.cli
from podle.config import load_devices


_REAL_ELEVATED_HANDOFF = podle.cli._start_elevated_handoff


@pytest.fixture
def devices():
    return load_devices()


@pytest.fixture
def real_elevated_handoff():
    """The launcher as shipped, for tests that neutralise `_POWERSHELL` instead of the function."""
    return _REAL_ELEVATED_HANDOFF


@pytest.fixture(autouse=True)
def elevated_handoffs(monkeypatch):
    """The one privileged boundary, stubbed for every test: no UAC prompt, no L-Connect stopped.

    `illuminate serve` drives real hardware by default, so on Windows its handoff would otherwise
    run for real. The stub stands in for the helper by reporting that it owns L-Connect, which
    leaves the real handshake in `_await_handoff` under test. Yields the PIDs it was asked to
    outlive, one per handoff.
    """
    watched = []

    def start(ready, failure, pid):
        watched.append(pid)
        ready.touch()

    monkeypatch.setattr(podle.cli, "_start_elevated_handoff", start)
    return watched
