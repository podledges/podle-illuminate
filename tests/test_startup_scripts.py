"""Exercise the Windows launch scripts with stand-in scheduler and process cmdlets."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS = shutil.which("powershell.exe" if sys.platform == "win32" else "pwsh")
pytestmark = pytest.mark.skipif(not PS, reason="requires PowerShell")


@pytest.fixture
def startup(tmp_path):
    root = tmp_path / "stable checkout"
    shutil.copytree(ROOT / "scripts", root / "scripts")
    (root / "profiles").mkdir()
    (root / ".venv/Scripts").mkdir(parents=True)
    (root / ".venv/Scripts/illuminate.exe").touch()
    if sys.platform != "win32":
        (root / "windows/System32/WindowsPowerShell/v1.0").mkdir(parents=True)
        (root / "windows/System32/WindowsPowerShell/v1.0/powershell.exe").touch()
    temp = tmp_path / "temp"
    temp.mkdir()
    # Replace only the OS token lookup and native exe entry in the scratch copies.
    # All scheduler, elevation and serve commands resolve to the stand-ins below.
    edits = {
        "install-startup.ps1": {
            "[Security.Principal.WindowsIdentity]::GetCurrent()": "(Fake-Identity)",
            "& $illuminate check-launch": "Invoke-Illuminate check-launch",
            "([Security.Principal.NTAccount]$owner).Translate([Security.Principal.SecurityIdentifier]).Value":
                "(Resolve-Sid $owner)",
        },
        "lights.ps1": {
            # Share a guard across this test's launches, never with a real run on the same desktop.
            r"Local\PodleIlluminate.Live": rf"Local\PodleIlluminate.Test.{uuid.uuid4().hex}",
            "[Security.Principal.WindowsIdentity]::GetCurrent()": "$null",
            "([Security.Principal.WindowsPrincipal]$identity).IsInRole(\n"
            "        [Security.Principal.WindowsBuiltInRole]::Administrator)": "$false",
            "& $illuminate check-dongle": "Invoke-Illuminate check-dongle",
            "& $illuminate @check": "Invoke-Illuminate @check",
        },
    }
    for name, pairs in edits.items():
        path = root / "scripts" / name
        text = path.read_text()
        for old, new in pairs.items():
            assert text.count(old) == 1
            text = text.replace(old, new)
        path.write_text(text)
    env = dict(os.environ, PODLE_TEST_ROOT=str(root), LOCALAPPDATA=str(tmp_path / "local"),
               TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), COMPUTERNAME="desktop")
    if sys.platform != "win32":
        env["SystemRoot"] = str(root / "windows")
    return root, env


def invoke(startup, code, *, asynchronous=False):
    root, env = startup
    command = [PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "-"]
    script = "$ErrorActionPreference='Stop'\n" + STUBS + "\n& {\n" + code + "\n}\n\n"
    # A script file avoids host-specific stdin command parsing and terminal control bytes.
    with (root / f"harness-{time.monotonic_ns()}.ps1").open("w") as handle:
        handle.write(script)
    command[-2:] = ["-File", handle.name]
    if asynchronous:
        return subprocess.Popen(command, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Windows PowerShell can take several seconds just to start on a busy desktop.
    return subprocess.run(command, env=env, text=True, capture_output=True, timeout=45)


STUBS = r"""
$root = $env:PODLE_TEST_ROOT
$scripts = Join-Path $root 'scripts'
$events = Join-Path $root 'test-events'
# The log records what ran, including under -WhatIf. Tests poll it while it grows, and Windows PowerShell's
# Add-Content locks readers out. AppendAllText lets them in.
function Event([string]$entry) { [IO.File]::AppendAllText($events, "$entry`n") }
function Fake-Identity { @{Name='desktop\ayden'; User=@{Value='S-1-fake'}} }
function Resolve-Sid($name) { if ($name -eq 'desktop\ayden') { 'S-1-fake' } else { 'S-1-other' } }
function Invoke-Illuminate {
    Event ('check: ' + ($args -join ' '))
    $global:LASTEXITCODE = 0
    if ($env:PODLE_TEST_FAIL -eq $args[0]) { $global:LASTEXITCODE = 1 }
}
# Task Scheduler reports a local account without its computer name.
function Get-ScheduledTask { [CmdletBinding()]param($TaskName,$TaskPath)
    if ($global:PodleTestTask) {
        $task = $global:PodleTestTask.Clone()
        $task.Principal = @{UserId=($task.Principal.UserId -replace '^.*\\', '')}
        $task
    }
}
function New-ScheduledTaskAction { param($Execute,$Argument,$WorkingDirectory)
    @{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}
}
function New-ScheduledTaskTrigger { param([switch]$AtLogOn,$User) @{Logon=[bool]$AtLogOn; User=$User; Delay=''} }
function New-ScheduledTaskPrincipal { param($UserId,$LogonType,$RunLevel)
    @{UserId=$UserId; LogonType=$LogonType; RunLevel=$RunLevel}
}
function New-ScheduledTaskSettingsSet { param($MultipleInstances,$ExecutionTimeLimit,
    [switch]$AllowStartIfOnBatteries,[switch]$DontStopIfGoingOnBatteries)
    @{MultipleInstances=$MultipleInstances; ExecutionTimeLimit=$ExecutionTimeLimit.TotalSeconds}
}
function Register-ScheduledTask { param($TaskName,$TaskPath,$Description,$Action,$Trigger,$Principal,$Settings,[switch]$Force)
    $global:PodleTestTask = @{Name=$TaskName; Description=$Description; Actions=@($Action); Trigger=$Trigger;
                              Principal=$Principal; Settings=$Settings}
    Event ('task: ' + ($global:PodleTestTask | ConvertTo-Json -Compress -Depth 6))
}
function Unregister-ScheduledTask { param($TaskName,$TaskPath,[switch]$Confirm) $global:PodleTestTask=$null; Event 'removed' }
function Start-Process {
    [CmdletBinding()]param([Parameter(Position=0)]$FilePath,$ArgumentList,$Verb,$WindowStyle,[switch]$NoNewWindow,[switch]$PassThru)
    if ($Verb -eq 'RunAs') {
        Event 'request consent'
        if ($env:PODLE_TEST_FAIL -eq 'pending') {
            while (-not (Test-Path (Join-Path $root 'consent'))) { Start-Sleep -Milliseconds 30 }
        }
        if ($env:PODLE_TEST_FAIL -in @('decline','pending')) { throw [InvalidOperationException]::new('The operation was canceled by the user.') }
        $ready = $ArgumentList[[Array]::IndexOf($ArgumentList,'-ReadyPath')+1].Trim('"')
        New-Item -ItemType File -Path $ready | Out-Null
    } elseif ($NoNewWindow -and $PassThru -and $FilePath -like '*illuminate.exe') {
        Event ('serve: ' + ($ArgumentList -join ' '))
        if ($env:PODLE_TEST_FAIL -eq 'serve') { throw 'fake server could not start' }
        $stopFile = if ($ArgumentList -contains '--stop-file') { $ArgumentList[-1].Trim('"') } else { $null }
        # Windows PowerShell 5.1 loses ExitCode unless Handle was read while the process was alive.
        $process = [pscustomobject]@{Id=123; HasExited=$true; Cached=$false; StopFile=$stopFile}
        $process | Add-Member -MemberType ScriptProperty -Name Handle -Value { $this.Cached = $true; 1 }
        $process | Add-Member -MemberType ScriptProperty -Name ExitCode -Value {
            if ($this.Cached) { [int]($env:PODLE_TEST_FAIL -eq 'exit') }
        }
        $process | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value {
            if ($env:PODLE_TEST_FAIL -eq 'await-stop') {
                while (-not (Test-Path -LiteralPath $this.StopFile)) { Start-Sleep -Milliseconds 30 }
                Event 'server stopped cleanly'
            }
        }
        $process
    } else { throw 'Unexpected process launch' }
}
function Start-Sleep { [CmdletBinding()]param($Milliseconds)
    # The stand-in helper confirms only after the launcher publishes done.
    foreach ($dir in @(Get-ChildItem ([IO.Path]::GetTempPath()) -Filter 'podle-handoff-*')) {
        if ((Test-Path (Join-Path $dir.FullName 'done')) -and -not (Test-Path (Join-Path $dir.FullName 'restored'))) {
            Event 'restored'
            New-Item -ItemType File -Path (Join-Path $dir.FullName 'restored') | Out-Null
        }
    }
    Microsoft.PowerShell.Utility\Start-Sleep -Milliseconds $Milliseconds
}
"""


def events(startup):
    path = startup[0] / "test-events"
    return path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []


def test_install_twice_remove_twice_with_limited_delayed_action(startup):
    result = invoke(startup, """
& (Join-Path $scripts 'install-startup.ps1') -WhatIf
& (Join-Path $scripts 'install-startup.ps1')
& (Join-Path $scripts 'install-startup.ps1') -BindAddress 0.0.0.0 -Registry snapshot -Screens
& (Join-Path $scripts 'install-startup.ps1') -Remove
& (Join-Path $scripts 'install-startup.ps1') -Remove
""")
    assert result.returncode == 0, result.stderr
    first, updated = [json.loads(event[6:]) for event in events(startup) if event.startswith("task: ")]
    assert events(startup).count("removed") == 1
    checked = [event.rsplit("--registry ", 1)[-1] for event in events(startup) if event.startswith("check: ")]
    assert checked == ["lconnect", "lconnect", "snapshot"]
    assert first["Name"] == updated["Name"] == "PodleIlluminate Startup"
    assert first["Trigger"] == {"Logon": True, "User": "desktop\\ayden", "Delay": "PT60S"}
    assert first["Principal"] == {"UserId": "desktop\\ayden", "RunLevel": "Limited", "LogonType": "Interactive"}
    assert first["Settings"] == {"MultipleInstances": "IgnoreNew", "ExecutionTimeLimit": 0}
    [action] = first["Actions"]
    assert Path(action["WorkingDirectory"]) == startup[0]
    assert Path(action["Execute"]).is_absolute()
    assert action["Arguments"] == ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass '
                                   f'-File "{startup[0] / "scripts" / "startup.ps1"}"')
    assert updated["Actions"][0]["Arguments"].endswith(" -BindAddress 0.0.0.0 -Registry snapshot -Screens")


def test_manual_launch_can_override_theme(startup):
    result = invoke(startup, "& (Join-Path $scripts 'lights.ps1') -Name neon-runner -NoBrowser; exit $LASTEXITCODE")
    assert result.returncode == 0, result.stderr
    assert 'serve: serve "neon-runner" --host "127.0.0.1" --registry lconnect' in events(startup)


@pytest.mark.parametrize("artifact", ["active helper", "dead helper", "reused pid", "before consent"])
def test_only_a_running_helper_blocks_the_next_launch(startup, artifact):
    """An unclean end leaves the handoff without `restored`; only a live helper may still be restoring."""
    owner = os.getpid() if artifact == "reused pid" else 999999999
    old = Path(startup[1]["TEMP"]) / f"podle-handoff-{owner}"
    old.mkdir()
    if artifact != "before consent":
        (old / "helper-alive").touch()
    hold = ""
    if artifact == "active helper":
        hold = f"$held = [IO.File]::Open('{old / 'helper-alive'}', 'Open', 'Write', 'None')\n"
    result = invoke(startup, hold + "& (Join-Path $scripts 'lights.ps1') -Name neon-runner -NoBrowser; exit $LASTEXITCODE")
    blocked = artifact == "active helper"
    assert result.returncode == blocked, (result.stdout, result.stderr)
    assert ("request consent" in events(startup)) != blocked
    assert old.exists() == (artifact in ("active helper", "reused pid"))


def test_an_unrelated_task_with_the_same_name_is_not_changed(startup):
    result = invoke(startup, """
$global:PodleTestTask = @{Description='unrelated'; Principal=@{UserId='desktop\ayden'}; Actions=@()}
& (Join-Path $scripts 'install-startup.ps1') -Remove
""")
    assert result.returncode == 1 and "different task" in result.stderr
    assert events(startup) == []


@pytest.mark.parametrize("failure", ["", "check-launch", "check-dongle", "decline", "serve", "exit"])
def test_hidden_launch_never_opens_browser_and_waits_for_handback(startup, failure):
    result = invoke(startup, f"$env:PODLE_TEST_FAIL='{failure}'; & (Join-Path $scripts 'startup.ps1'); exit $LASTEXITCODE")
    assert result.returncode == bool(failure), (result.stdout, result.stderr, events(startup))
    log = (Path(startup[1]["LOCALAPPDATA"]) / "PodleIlluminate/startup.log").read_text(encoding="utf-8-sig")
    history = events(startup)
    if failure in {"check-launch", "check-dongle"}:
        assert "request consent" not in history
    elif failure == "decline":
        assert history.count("request consent") == 1
        assert "Elevation was declined or failed; L-Connect untouched" in log
        assert not any(line.startswith("serve:") for line in history)
    else:
        [serve] = [line for line in history if line.startswith("serve:")]
        assert serve.startswith('serve: serve --host "127.0.0.1" --registry lconnect --stop-file "')
        assert "--open" not in serve and "--phone" not in serve and "--screens" not in serve
        assert history[-1] == "restored"
        assert "L-Connect restoration confirmed" in log
        if failure != "serve":
            assert f"Control site exited (code {int(failure == 'exit')})" in log


def test_pending_consent_does_not_block_other_work_or_allow_a_manual_takeover(startup):
    proc = invoke(startup, "$env:PODLE_TEST_FAIL='pending'; & (Join-Path $scripts 'startup.ps1')", asynchronous=True)
    try:
        deadline = time.monotonic() + 8
        while "request consent" not in events(startup) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "request consent" in events(startup)
        second = invoke(startup, "& (Join-Path $scripts 'lights.ps1') -Name neon-runner; Event 'unrelated work finished'")
        assert "unrelated work finished" in events(startup)
        assert "already running or restoring" in second.stdout
        assert events(startup).count("request consent") == 1
    finally:
        (startup[0] / "consent").touch()
        proc.communicate(timeout=8)


def test_stop_requests_a_clean_scheduled_exit_and_waits_for_restore(startup):
    proc = invoke(startup, "$env:PODLE_TEST_FAIL='await-stop'; & (Join-Path $scripts 'startup.ps1')", asynchronous=True)
    try:
        deadline = time.monotonic() + 8
        while not any(row.startswith("serve:") for row in events(startup)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert proc.poll() is None
        assert any(row.startswith("serve:") for row in events(startup))
        stop = invoke(startup, "& (Join-Path $scripts 'startup.ps1') -Stop", asynchronous=True)
        try:
            proc.communicate(timeout=8)  # reap the child before the unrelated stop host waits for it
            assert proc.returncode == 0
            _, error = stop.communicate(timeout=8)
            assert stop.returncode == 0, error
        finally:
            if stop.poll() is None:
                stop.kill()
                stop.communicate(timeout=8)
        assert events(startup)[-2:] == ["server stopped cleanly", "restored"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=8)


# Stand-ins for every cmdlet through which the elevated helper could reach L-Connect.
HELPER_STUBS = r"""
function Get-Service { [CmdletBinding()]param($Name) @{Status='Running'} }
function Stop-Service { param($Name) Event "stop $Name" }
function Start-Service { [CmdletBinding()]param($Name) Event "start $Name" }
function Stop-Process { [CmdletBinding()]param($Id,[switch]$Force) throw 'Unexpected process stop' }
function Start-Sleep { [CmdletBinding()]param($Milliseconds,$Seconds)
    if ($Seconds) { $Milliseconds = 1000 * $Seconds }
    Microsoft.PowerShell.Utility\Start-Sleep -Milliseconds $Milliseconds
}
function Get-Process { [CmdletBinding()]param([Parameter(Position=0)]$Name,$Id)
    if ($Id) { Microsoft.PowerShell.Management\Get-Process -Id $Id -ErrorAction SilentlyContinue }
}
"""


def helper(startup, handoff, parent, *, asynchronous=False):
    paths = " ".join(f"-{name}Path '{handoff / file}'" for name, file in (
        ("Ready", "ready"), ("Failure", "error.txt"), ("ServePid", "serve-pid"),
        ("Done", "done"), ("Restored", "restored")))
    return invoke(startup, HELPER_STUBS + f"& (Join-Path $scripts 'lconnect-handoff.ps1') {paths} -ParentPid {parent}",
                  asynchronous=asynchronous)


def test_a_working_helper_refuses_a_new_launch_until_it_has_restored(startup):
    handoff = Path(startup[1]["TEMP"]) / "podle-handoff-999999999"
    handoff.mkdir()
    launch = "& (Join-Path $scripts 'lights.ps1') -Name neon-runner -NoBrowser; exit $LASTEXITCODE"
    proc = helper(startup, handoff, "$PID", asynchronous=True)
    try:
        deadline = time.monotonic() + 8
        while not (handoff / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        refused = invoke(startup, launch)
        assert refused.returncode == 1 and "has not confirmed restoration" in refused.stdout
        assert "request consent" not in events(startup)
    finally:
        (handoff / "done").touch()
        proc.communicate(timeout=8)
    assert [e for e in events(startup) if e.startswith("start ")] == [
        "start LConnectService", "start LConnectServiceWatcher"]
    accepted = invoke(startup, launch)
    assert accepted.returncode == 0, (accepted.stdout, accepted.stderr)


def test_late_consent_after_a_later_launch_leaves_lconnect_alone(startup):
    """A launcher killed during the consent prompt must not have its helper act after a newer launch."""
    handoff = Path(startup[1]["TEMP"]) / "podle-handoff-999999999"
    handoff.mkdir()
    launched = invoke(startup, "& (Join-Path $scripts 'lights.ps1') -Name neon-runner -NoBrowser; exit $LASTEXITCODE")
    assert launched.returncode == 0, (launched.stdout, launched.stderr)
    helper(startup, handoff, "999999999")
    assert not any(e.startswith(("stop ", "start ")) for e in events(startup))
