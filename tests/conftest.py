import pytest

import podle.cli
import podle.wireless.transport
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
    leaves the real handshake in `_await_handoff` under test. Yields one (pid, restore) pair per
    handoff: the process the helper was told to outlive, and whether it must put L-Connect back.

    The `tasklist` process probe is stubbed with it, to L-Connect's ordinary running state, so a
    test can simulate the Windows path anywhere.
    """
    asked = []

    def start(ready, failure, pid, restore):
        asked.append((pid, restore))
        ready.touch()

    monkeypatch.setattr(podle.cli, "_start_elevated_handoff", start)
    monkeypatch.setattr(
        podle.wireless.transport, "running_lconnect_processes",
        lambda: ["L-Connect 3", "L-Connect-Service", "L-Connect-Service-Watcher"],
    )
    return asked
