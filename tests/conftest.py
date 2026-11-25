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
def isolated_serve_lock(monkeypatch, tmp_path):
    """Serve locks machine-wide in production; here it must not meet a live serve or another test."""
    monkeypatch.setattr(podle.cli, "_SERVE_LOCK", tmp_path / "podle-serve.lock")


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


@pytest.fixture
def lconnect_running(monkeypatch):
    """L-Connect in its ordinary running state, for the tests that simulate the Windows handoff.

    Opt-in rather than blanket, so the `tasklist` probe keeps reporting the truth everywhere else
    and `UsbTransport.open`'s no-L-Connect case stays observable.
    """
    names = ["L-Connect 3", "L-Connect-Service", "L-Connect-Service-Watcher"]
    monkeypatch.setattr(
        podle.wireless.transport, "running_lconnect_processes", lambda: list(names)
    )
    return names


@pytest.fixture
def sender_dongle(monkeypatch):
    """One RF sender attached, for the tests that let the handoff run. Enumerates no real USB."""
    monkeypatch.setattr(
        podle.wireless.transport.UsbTransport, "list_senders",
        classmethod(lambda cls, *a, **k: [object()]),
    )
