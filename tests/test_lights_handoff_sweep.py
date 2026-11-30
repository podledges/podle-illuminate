"""`scripts/lights.ps1`'s startup sweep of leftover handoff directories, driven for real.

A run whose restore never confirmed keeps its own `podle-handoff-<pid>` directory on purpose, so
its helper still has somewhere to report; a later run is what clears it. The contract the sweep
owes that one (`scripts/lights.ps1`, `docs/setup.md`): take a directory only once its owner is
gone and its helper has written `restored`, since either of them still alive could still be
writing there.

The script is copied to a scratch directory, so it stops at one of its own refusals - the
"can't find illuminate" guard, or the elevated-window guard when the shell running the suite is
an administrator one, as on CI. The sweep precedes both, so it runs for real either way, and
nothing elevates, stops L-Connect or touches the dongle.

Windows only - there is no PowerShell to run the contract against anywhere else.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="the shortcut only runs on Windows"
)

LIGHTS = Path(__file__).resolve().parent.parent / "scripts" / "lights.ps1"


def handoff(temp, owner_pid, reported=True):
    home = temp / f"podle-handoff-{owner_pid}"
    home.mkdir()
    (home / "done").write_text("")
    if reported:
        (home / "restored").write_text("")
    return home


def sweep(tmp_path, temp):
    """Run the shipped script far enough to do its sweep, and no further."""
    scripts = tmp_path / "copy" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(LIGHTS, scripts / "lights.ps1")
    env = dict(os.environ, TEMP=str(temp), TMP=str(temp))
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(scripts / "lights.ps1")],
        capture_output=True, text=True, env=env, timeout=120,
    )
    refusals = ("Can't find", "This window is elevated")
    assert done.returncode == 1 and any(r in done.stdout for r in refusals), (
        f"stopped somewhere other than its pre-handoff refusals: {done.stdout} {done.stderr}"
    )


def test_a_directory_its_owner_left_behind_is_cleared(tmp_path):
    """The reported leak: the helper was still stopping services when the parent's restore wait
    ran out, so the parent kept the directory. The helper has since reported and the parent is
    gone, so nothing can write there again and it must not outlive them both."""
    temp = tmp_path / "temp"
    temp.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    stale = handoff(temp, dead.pid)
    sweep(tmp_path, temp)
    assert not stale.exists()


def test_a_running_shortcut_keeps_its_own_directory(tmp_path):
    """A second window may start while the first run still drives the lights. Its sweep must
    leave that run's handoff files alone, or the live run loses the channel it restores through."""
    temp = tmp_path / "temp"
    temp.mkdir()
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        live = handoff(temp, owner.pid)
        sweep(tmp_path, temp)
        assert live.exists()
    finally:
        owner.kill()


def test_a_helper_that_has_not_reported_keeps_its_directory(tmp_path):
    """`restored` is the last thing a helper writes. Without it the elevated helper may still be
    restoring L-Connect, and deleting its sentinels would silence a failure it is about to name.
    """
    temp = tmp_path / "temp"
    temp.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    working = handoff(temp, dead.pid, reported=False)
    sweep(tmp_path, temp)
    assert working.exists()


def test_other_temp_directories_are_left_alone(tmp_path):
    """The sweep owns `podle-handoff-<pid>` and nothing else in a shared temp directory."""
    temp = tmp_path / "temp"
    temp.mkdir()
    for name in ("podle-handoff-not-a-pid", "podle-other", "unrelated"):
        (temp / name).mkdir()
        (temp / name / "restored").write_text("")
    sweep(tmp_path, temp)
    assert sorted(p.name for p in temp.iterdir()) == [
        "podle-handoff-not-a-pid", "podle-other", "unrelated",
    ]
