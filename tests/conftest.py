import pytest

import podle.cli
from podle.config import load_devices


@pytest.fixture
def devices():
    return load_devices()


@pytest.fixture(autouse=True)
def elevated_scripts(monkeypatch):
    """The one privileged boundary, stubbed for every test: no UAC prompt, no L-Connect stopped.

    `illuminate serve` drives real hardware by default, so on Windows its handoff would otherwise
    run for real. Yields the list of actions the run asked for, in order.
    """
    actions = []
    monkeypatch.setattr(podle.cli, "_run_elevated_powershell", lambda script, action: actions.append(action))
    return actions
