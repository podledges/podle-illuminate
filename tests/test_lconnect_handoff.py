"""`scripts/lconnect-handoff.ps1`, driven for real against stand-in services and servers.

This is the privileged half of the L-Connect handoff, and it is what enforces CLAUDE.md's
"Don't run our wireless output and L-Connect at the same time". PowerShell resolves functions
ahead of cmdlets, so the harness defines stand-ins and then invokes the shipped script: its real
control flow runs, and no service, no L-Connect process and no USB device is touched.

Windows only - there is no PowerShell to run the contract against anywhere else.
"""

import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="the handoff script only runs on Windows"
)

HELPER = Path(__file__).resolve().parent.parent / "scripts" / "lconnect-handoff.ps1"

STUB_CMDLETS = r"""
function Get-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    if ($PodleServices.ContainsKey($Name)) {
        [pscustomobject]@{ Name = $Name; Status = $PodleServices[$Name] }
    }
}
function Stop-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    if ($PodleStopFails -contains $Name) { throw "service '$Name' is stuck in StopPending" }
    Add-Content -LiteralPath $PodleLog -Value "stop-service:$Name"
}
function Start-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    if ($PodleStartFails -contains $Name) {
        Write-Error "service '$Name' did not start in time"
        return
    }
    Add-Content -LiteralPath $PodleLog -Value "start-service:$Name"
}
function Get-Process {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name, [int]$Id)
    if ($PSBoundParameters.ContainsKey('Id')) {
        return Microsoft.PowerShell.Management\Get-Process -Id $Id -ErrorAction SilentlyContinue
    }
    return $PodleProcesses | Where-Object { $_.ProcessName -like $Name }
}
function Stop-Process {
    [CmdletBinding()] param([int]$Id, [switch]$Force)
    Add-Content -LiteralPath $PodleLog -Value "stop-process:$Id"
}
function Start-Process {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$FilePath)
    Add-Content -LiteralPath $PodleLog -Value "start-process:$FilePath"
}
"""


def launch(home, parent_pid, services=(), processes=(), stop_fails=(), start_fails=(),
           foreign=()):
    """Run the shipped helper against a chosen machine state. Returns the Popen and the paths."""
    home.mkdir(parents=True, exist_ok=True)
    log = home / "actions.txt"
    log.write_text("")
    paths = {name: home / name for name in ("ready", "error.txt", "serve-pid", "done", "restored")}
    harness = home / "harness.ps1"
    harness.write_text(
        f"$PodleLog = '{log}'\n"
        + "$PodleServices = @{ "
        + "; ".join(f'"{n}" = "{s}"' for n, s in dict(services).items())
        + " }\n$PodleProcesses = @("
        + ", ".join(
            [f'[pscustomobject]@{{ Id = {i}; ProcessName = "{n}" }}' for i, n in processes]
            + [
                f'[pscustomobject]@{{ Id = {i}; ProcessName = "{n}";'
                f' StartTime = (Get-Date).AddSeconds({age}) }}'
                for i, n, age in foreign
            ]
        )
        + ")\n$PodleStopFails = @("
        + ", ".join(f'"{n}"' for n in stop_fails)
        + ")\n$PodleStartFails = @("
        + ", ".join(f'"{n}"' for n in start_fails)
        + ")\n"
        + STUB_CMDLETS
        + f"\n& '{HELPER}' -ReadyPath '{paths['ready']}' -FailurePath '{paths['error.txt']}'"
        f" -ServePidPath '{paths['serve-pid']}' -DonePath '{paths['done']}'"
        f" -RestoredPath '{paths['restored']}' -ParentPid {parent_pid}\n"
        # The process exit code is this harness's own, and a script invoked with `&` leaves its
        # `exit` code only in $LASTEXITCODE, so pass it on - otherwise a helper that refused
        # (exit 1) is indistinguishable here from one that finished cleanly.
        "$code = $LASTEXITCODE\n"
        "if ($null -eq $code) { $code = 0 }\n"
        "exit $code\n"
    )
    proc = subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(harness)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return proc, log, paths


def actions(log):
    return log.read_text().split()


def sleeper(seconds):
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])


def test_a_half_done_stop_starts_back_nothing_it_never_stopped(tmp_path):
    """docs/setup.md: only what this run stopped comes back.

    The watcher stops, `Stop-Service LConnectService` then throws, so the force-kill is never
    reached and L-Connect's window is still up. Restoring the service or the window here would
    start something this run never took down - a second window over the user's live one.
    """
    proc, log, paths = launch(
        tmp_path / "run", parent_pid=99999999,
        services={"LConnectServiceWatcher": "Running", "LConnectService": "Running"},
        processes=[(101, "L-Connect 3"), (102, "L-Connect-Service")],
        stop_fails=["LConnectService"],
    )
    assert proc.wait(timeout=120) == 1
    assert actions(log) == [
        "stop-service:LConnectServiceWatcher",
        "start-service:LConnectServiceWatcher",
    ]
    assert paths["error.txt"].exists()


def test_a_restore_failure_is_reported_instead_of_silently_passing(tmp_path):
    """The parent says "L-Connect is back in charge" only on an empty result, so a failed
    start must leave the component named in the `restored` channel rather than an empty file."""
    home = tmp_path / "run"
    home.mkdir()
    (home / "done").write_text("")
    proc, log, paths = launch(
        home, parent_pid=99999999,
        services={"LConnectServiceWatcher": "Running", "LConnectService": "Running"},
        start_fails=["LConnectService"],
    )
    assert proc.wait(timeout=120) == 0
    assert paths["restored"].read_text().strip().startswith("LConnectService:")
    assert "start-service:LConnectServiceWatcher" in actions(log)


def test_the_helper_follows_the_server_not_the_window(tmp_path):
    """Round 7's fix: the backstop is the server's process id, never the console host's.

    The parent is already gone, so a helper watching it would restore at once - while the
    server is still live and still owning the dongle.
    """
    home = tmp_path / "run"
    home.mkdir()
    dead = sleeper(0)
    dead.wait()
    serve = sleeper(4)
    try:
        (home / "serve-pid").write_text(str(serve.pid))
        proc, _, paths = launch(home, parent_pid=dead.pid)
        time.sleep(2.5)
        assert not paths["restored"].exists(), "restored while the server was still running"
        serve.wait(timeout=30)
        assert proc.wait(timeout=120) == 0
        assert paths["restored"].exists()
    finally:
        if serve.poll() is None:
            serve.kill()


def test_done_does_not_authorise_a_restore_while_the_server_lives(tmp_path):
    """CLAUDE.md forbids our wireless output and L-Connect running at once, so a completion
    signal that arrives early must not start L-Connect while the server can still be sending."""
    home = tmp_path / "run"
    home.mkdir()
    serve = sleeper(4)
    try:
        (home / "serve-pid").write_text(str(serve.pid))
        (home / "done").write_text("")
        proc, _, paths = launch(home, parent_pid=99999999)
        time.sleep(2.5)
        assert not paths["restored"].exists(), "done was honoured while the server was alive"
        serve.wait(timeout=30)
        assert proc.wait(timeout=120) == 0
        assert paths["restored"].exists()
    finally:
        if serve.poll() is None:
            serve.kill()


def test_an_orphaned_server_of_ours_keeps_lconnect_down(tmp_path):
    """CLAUDE.md forbids our wireless output and L-Connect running at once.

    The parent died before it could publish a server id, so the start-time filter is the only
    thing standing between L-Connect and a server of ours that is still uploading: an
    `illuminate` started after this helper is this run's, and it still owns the dongle. No
    elapsed time makes starting L-Connect over it safe, so the helper keeps waiting.
    """
    dead = sleeper(0)
    dead.wait()
    proc, log, paths = launch(
        tmp_path / "run", parent_pid=dead.pid,
        services={"LConnectServiceWatcher": "Running", "LConnectService": "Running"},
        foreign=[(4242, "illuminate", 30)],
    )
    try:
        time.sleep(5)
        assert proc.poll() is None, "the helper stopped waiting for a server that still runs"
        assert not paths["restored"].exists()
        assert actions(log) == ["stop-service:LConnectServiceWatcher", "stop-service:LConnectService"]
    finally:
        proc.kill()


def test_an_unrelated_illuminate_does_not_hold_the_restore_hostage(tmp_path):
    """docs/setup.md invites `--preview-only` beside a real-lights session, and promises that
    killing the window still brings L-Connect back.

    The parent dies before it can publish a server id, and an `illuminate` that was already
    running belongs to that other session - it holds no dongle of ours. Treating it as ours
    would leave both services stopped and the fan and pump curves paused until a reboot.
    """
    dead = sleeper(0)
    dead.wait()
    proc, log, paths = launch(
        tmp_path / "run", parent_pid=dead.pid,
        services={"LConnectServiceWatcher": "Running"},
        foreign=[(4242, "illuminate", -600)],
    )
    assert proc.wait(timeout=120) == 0
    assert paths["restored"].exists()
    assert actions(log) == [
        "stop-service:LConnectServiceWatcher",
        "start-service:LConnectServiceWatcher",
    ]
