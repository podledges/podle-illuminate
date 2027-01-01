# Take the lights over from L-Connect, run the control site, and hand them back when you stop.
#
#   .\scripts\lights.ps1                                             # last confirmed profile on this PC
#   .\scripts\lights.ps1 sakura                                      # any profile
#   .\scripts\lights.ps1 -Name pink-nebula -Host 0.0.0.0 -NoBrowser  # also reachable from the LAN
#   .\scripts\lights.ps1 -DryRun -NoBrowser                          # dry run, L-Connect left alone
#   .\scripts\lights.ps1 -Registry snapshot                          # bindings from our own snapshot
#   .\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser -Screens           # the screens too (Home Assistant)
#
# Admin is asked for once, and only a small helper gets it. That helper stops L-Connect, waits for
# the server to finish, and starts back exactly what it stopped - it never runs the server itself.
# The control site and its HTTP API always run unelevated, in this window, whatever -Host you pass.
# Ctrl+C stops the run and L-Connect comes straight back, so fan and pump curves resume before the
# prompt returns; killing the server or the window outright still brings it back. Nothing is
# started back until the server is really gone, and anything that failed to come back is named
# rather than reported as success.
param(
    [ValidatePattern('^[^"\/:*?<>|\x00-\x1f-][^"\/:*?<>|\x00-\x1f]*$')]
    [string]$Name,
    [Alias("Host")]
    [ValidatePattern('^[A-Za-z0-9:.%-]+$')]
    [string]$BindAddress = "127.0.0.1",
    [switch]$DryRun,
    [switch]$NoBrowser,
    # Also drive the screens, with the phone page the Home Assistant card's Edit / crop opens.
    [switch]$Screens,
    # Used only by startup.ps1 for its local diagnostics and stop channel.
    [switch]$Scheduled,
    # Private per-run channel from the Windows app. Its runtime ships next to these scripts.
    [string]$DesktopChannel,
    [int]$DesktopPid,
    [ValidateRange(1, 65535)][int]$Port = 8877,
    # Where the bindings come from: L-Connect's live file, or our snapshot (`illuminate inventory
    # import`), which keeps working when L-Connect deletes its file (docs/inventory.md).
    [ValidateSet("lconnect", "snapshot")]
    [string]$Registry = "lconnect"
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$illuminate = Join-Path $root ".venv\Scripts\illuminate.exe"
if ($DesktopChannel) {
    $desktop = Get-Process -Id $DesktopPid
    $null = $desktop.Handle
    $illuminate = Join-Path $root 'runtime\illuminate.exe'
    $NoBrowser = $true
    $stopRequest = Join-Path $DesktopChannel 'stop'
    if (-not $Name -and -not (Test-Path -LiteralPath (Join-Path $env:PODLE_HOME 'state\launch.json'))) {
        $Name = 'sakura'
    }
}
$handoffTimeoutS = 120
$restoreTimeoutS = 60
$serveExitTimeoutS = 30

function Write-Lifecycle([string]$Message, [string]$State) {
    if ($Scheduled) { Write-StartupLog $Message }
    if ($DesktopChannel) {
        Write-Host $Message
        # Never let a failed diagnostic interrupt handback.
        if ($State) {
            try { [IO.File]::WriteAllText((Join-Path $DesktopChannel $State), $Message) }
            catch { Write-Warning 'Could not report desktop status.' }
        }
    }
}

function Test-DesktopStopping {
    return $DesktopChannel -and ($desktop.HasExited -or (Test-Path -LiteralPath $stopRequest))
}

# The desktop runtime is pythonw with no console and no intermediary launcher process.
function Start-DesktopProcess([string[]]$Arguments) {
    $entry = Join-Path $root 'runtime\desktop.py'
    $process = Start-Process -FilePath $illuminate -ArgumentList (@("`"$entry`"", "`"$DesktopChannel`"") + $Arguments) `
        -NoNewWindow -PassThru
    $null = $process.Handle
    return $process
}

function Write-Failure([string]$Message) {
    Write-Host $Message -ForegroundColor Red
}

# The helper holds `helper-alive` open for as long as it may still touch L-Connect. Windows drops
# that hold when the process ends for any reason, a shutdown included.
function Test-HelperRunning([string]$Handoff) {
    $alive = Join-Path $Handoff "helper-alive"
    if (-not (Test-Path -LiteralPath $alive)) { return $false }
    try {
        [IO.File]::Open($alive, "Open", "Read", "Read").Dispose()
        return $false
    } catch [IO.IOException] {
        return $true
    }
}

# Every run owns `podle-handoff-<pid>` under the temp directory, and a run whose restore was
# never confirmed leaves its own behind on purpose, so its helper still has somewhere to report.
# Clearing those is this run's job. A directory is only safe to take once its owner is gone and
# its helper has either written `restored`, which is the last thing a helper ever does, or ended
# without doing so: either of them still alive could still be writing there. An empty one was left
# before consent, and taking it stops a late helper, which needs the directory to start.
# This is unprivileged housekeeping of our own leftovers, so it happens whatever this window goes
# on to do - a run that stops at one of the refusals below still tidies them.
function Clear-StaleHandoffs {
    $temp = [System.IO.Path]::GetTempPath()
    foreach ($dir in @(Get-ChildItem -LiteralPath $temp -Directory -Filter "podle-handoff-*" `
                       -ErrorAction SilentlyContinue)) {
        $ownerPid = 0
        $suffix = $dir.Name.Substring("podle-handoff-".Length)
        if (-not [int]::TryParse($suffix, [ref]$ownerPid)) { continue }
        if (Get-Process -Id $ownerPid -ErrorAction SilentlyContinue) { continue }
        if (-not (Test-Path -LiteralPath (Join-Path $dir.FullName "restored")) -and
            ((Test-HelperRunning $dir.FullName) -or
             (-not (Test-Path -LiteralPath (Join-Path $dir.FullName "helper-alive")) -and
              (Get-ChildItem -LiteralPath $dir.FullName)))) { continue }
        Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }
}
if (-not ($DesktopChannel -and $DryRun)) { Clear-StaleHandoffs }

# The control site has no authentication, so it must never be served by an elevated process.
# This reads our own process token rather than inferring privilege from how we were started.
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (([Security.Principal.WindowsPrincipal]$identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Failure ("This window is elevated, and the control site must not be served by an " +
                   "administrator process. Start .\scripts\lights.ps1 from a normal PowerShell " +
                   "instead - it elevates only its L-Connect helper.")
    exit 1
}

# One launch site, so the server is started the same unelevated way in both modes and its real
# process id is always the one the helper watches.
function Start-Serve {
    $serveArgs = @("serve")
    if ($Name) { $serveArgs += "`"$Name`"" }
    $serveArgs += @("--host", "`"$BindAddress`"", "--registry", $Registry)
    if ($DryRun) { $serveArgs += "--dry-run" }
    if (-not $NoBrowser) { $serveArgs += "--open" }
    if ($Screens) { $serveArgs += @("--screens", "--phone") }
    if ($Port -ne 8877) { $serveArgs += @('--port', $Port) }
    if ($DesktopChannel) {
        $siteReady = Join-Path $DesktopChannel 'running'
        $serveArgs += @('--ready-file', "`"$siteReady`"", '--stop-file', "`"$stopRequest`"")
        return Start-DesktopProcess $serveArgs
    }
    if ($Scheduled) { $serveArgs += @("--stop-file", "`"$stopRequest`"") }
    $process = Start-Process -FilePath $illuminate -ArgumentList $serveArgs -NoNewWindow -PassThru
    $null = $process.Handle
    return $process
}

$helper = Join-Path $PSScriptRoot "lconnect-handoff.ps1"
$helperHost = if ($DesktopChannel) { "$PSHOME\powershell.exe" } else { 'powershell' }

if (-not (Test-Path -LiteralPath $illuminate)) {
    Write-Lifecycle "Illuminate launcher is missing; nothing started."
    Write-Failure ("Can't find $illuminate - install the project first: " +
                   '.\.venv\Scripts\python.exe -m pip install -e ".[dev]"')
    exit 1
}
if (-not $DryRun -and -not (Test-Path -LiteralPath $helper)) {
    Write-Lifecycle "L-Connect helper is missing; nothing started."
    Write-Failure "Can't find $helper - it ships beside this script and does the L-Connect handoff."
    exit 1
}

Set-Location $root
if (-not $DesktopChannel) { $env:PODLE_HOME = $root }

# A dry run validates packets without opening the dongle, so it needs no handoff and no admin.
if ($DryRun) {
    $serve = Start-Serve
    $serve.WaitForExit()
    exit $serve.ExitCode
}

# One manual or scheduled live takeover per Windows session. Holding the guard through handback
# also keeps a second launch from prompting for UAC while the first is still waiting for it.
$gate = New-Object System.Threading.Mutex($false, 'Local\PodleIlluminate.Live')
$owned = $false
try {
    try { $owned = $gate.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] {
        $owned = $true
        Write-Lifecycle "Previous live launcher stopped unexpectedly; check L-Connect before restarting." 'unconfirmed'
        Write-Failure "Previous live launcher stopped unexpectedly. Check L-Connect before restarting."
        exit 1
    }
    if (-not $owned) {
        Write-Lifecycle "Another live launcher owns the session; skipped." 'owned'
        Write-Failure "Another live PodleIlluminate launch is already running or restoring L-Connect."
        exit 1
    }
    # A killed owner releases its mutex before its helper can confirm handback. Do not start over it.
    $pendingHandoff = Get-ChildItem -LiteralPath ([IO.Path]::GetTempPath()) -Directory -Filter 'podle-handoff-*' |
        Where-Object { $_.Name -match '^podle-handoff-\d+$' -and (Test-HelperRunning $_.FullName) } |
        Select-Object -First 1
    if ($pendingHandoff) {
        Write-Lifecycle "An earlier handoff has not confirmed restoration; skipped." 'unconfirmed'
        Write-Failure "An earlier handoff has not confirmed restoration. Check L-Connect before restarting."
        exit 1
    }

    # Nothing is taken from L-Connect for a run that could never drive anything. Counting senders
    # does not claim them, so this answers now, while L-Connect still owns the dongle - before any
    # consent prompt, any stopped service, and any paused fan or pump curve.
    if ($DesktopChannel) {
        $probe = Start-DesktopProcess @('check-dongle')
        $probe.WaitForExit()
        $result = $probe.ExitCode
    } else {
        & $illuminate check-dongle
        $result = $LASTEXITCODE
    }
    if ($result -ne 0) {
        Write-Lifecycle "Dongle preflight failed; L-Connect untouched." 'dongle'
        Write-Failure "Not starting: there is no dongle to drive. L-Connect is untouched."
        exit 1
    }

    # Check exactly the launcher that will own the outputs, without taking the dongle or changing state.
    $check = @("check-launch", "--root", $root, "--host", $BindAddress, "--registry", $Registry)
    if ($Name) { $check += $Name }
    if ($Port -ne 8877) { $check += @('--port', $Port) }
    if ($DesktopChannel) {
        $check[2] = "`"$root`""
        $check += @('--data-root', "`"$env:PODLE_HOME`"")
        $probe = Start-DesktopProcess $check
        $probe.WaitForExit()
        $result = $probe.ExitCode
    } else {
        & $illuminate @check
        $result = $LASTEXITCODE
    }
    if ($result -ne 0) {
        $state = if ($result -eq 2) { 'port' } else { 'preflight' }
        Write-Lifecycle "Launch preflight failed (checkout, saved profile, registry or occupied port); L-Connect untouched." $state
        Write-Failure "Launch preflight failed. Fix the reason above before taking over L-Connect."
        exit 1
    }

    if (Test-DesktopStopping) { exit 0 }

    # A fresh directory every run: a leftover ready/error/done from a window that was killed must
    # never be mistaken for this run's handoff.
    $handoff = Join-Path ([System.IO.Path]::GetTempPath()) "podle-handoff-$PID"
    Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path $handoff | Out-Null
    $helperStarted = $false
    $confirmed = $false
    $code = 1
    try {
        $ready = Join-Path $handoff "ready"
        $failure = Join-Path $handoff "error.txt"
        $servePidFile = Join-Path $handoff "serve-pid"
        $done = Join-Path $handoff "done"
        $restored = Join-Path $handoff "restored"
        if ($Scheduled) { $stopRequest = Join-Path $handoff "stop-request" }
        Write-Lifecycle 'Waiting for Windows permission to pause L-Connect.' 'consent'
        Write-Host "Closing L-Connect..." -ForegroundColor Cyan
        try {
            Start-Process $helperHost -Verb RunAs -WindowStyle Hidden -ArgumentList @(
                "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "`"$helper`"",
                "-ReadyPath", "`"$ready`"", "-FailurePath", "`"$failure`"",
                "-ServePidPath", "`"$servePidFile`"", "-DonePath", "`"$done`"",
                "-RestoredPath", "`"$restored`"", "-ParentPid", $PID)
            $helperStarted = $true
        } catch {
            Write-Lifecycle "Elevation was declined or failed; L-Connect untouched." 'declined'
            Write-Failure "Couldn't stop L-Connect: $_"
            exit 1
        }

        Write-Lifecycle 'Waiting for L-Connect to release the lights.' 'handoff'
        # Fail closed: drive nothing until the helper says it owns L-Connect.
        $deadline = (Get-Date).AddSeconds($handoffTimeoutS)
        while (-not (Test-Path -LiteralPath $ready)) {
            if (Test-Path -LiteralPath $failure) {
                $reason = Get-Content -LiteralPath $failure -Raw -ErrorAction SilentlyContinue
                Write-Lifecycle "L-Connect helper reported a handoff error."
                Write-Failure "Couldn't stop L-Connect: $reason"
                exit 1
            }
            if ((Get-Date) -gt $deadline) {
                Write-Lifecycle "L-Connect helper did not confirm takeover in time."
                Write-Failure "Couldn't stop L-Connect: no answer within $handoffTimeoutS s."
                exit 1
            }
            Start-Sleep -Milliseconds 100
        }

        if (Test-DesktopStopping) {
            $code = 0
        } else {
            Write-Lifecycle 'Starting the control site.' 'starting'
            Write-Host "Starting the control site. Stop it to give the lights back to L-Connect." -ForegroundColor Magenta
            if ($Scheduled) { Set-StartupOwner }
            $serve = Start-Serve
            Set-Content -LiteralPath $servePidFile -Value $serve.Id
            $serve.WaitForExit()
            $code = $serve.ExitCode
            Write-Lifecycle "Control site exited (code $code)."
        }
    } catch {
        Write-Lifecycle "Control site could not start or its handoff could not be tracked."
        throw
    }
    finally {
        if ($helperStarted) {
            # L-Connect must never come back while we can still be holding the dongle, so the server
            # has to be gone before the helper is told the run is over. If it will not go, say
            # nothing: the helper's watch on its process id is then the only thing that may restore.
            if ($serve -and -not $serve.HasExited) {
                [void]$serve.WaitForExit($serveExitTimeoutS * 1000)
            }
            if (-not $serve -or $serve.HasExited) {
                New-Item -ItemType File -Path $done -Force -ErrorAction SilentlyContinue | Out-Null
            }
            Write-Lifecycle 'Restoring L-Connect.' 'restoring'
            Write-Host "Restoring L-Connect..." -ForegroundColor Cyan
            $until = (Get-Date).AddSeconds($restoreTimeoutS)
            while (-not (Test-Path -LiteralPath $restored) -and (Get-Date) -lt $until) {
                Start-Sleep -Milliseconds 100
            }
            $confirmed = Test-Path -LiteralPath $restored
            $problems = $null
            if ($confirmed) {
                try { $problems = Get-Content -LiteralPath $restored -Raw }
                catch { $confirmed = $false }
            }
            if (-not $confirmed) {
                $code = 1
                Write-Lifecycle "L-Connect restoration was not confirmed; check its services." 'unconfirmed'
                Write-Failure ("L-Connect did not confirm it came back within $restoreTimeoutS s; " +
                               "check its services before relying on the fan and pump curves.")
            } elseif ($problems -and $problems.Trim()) {
                $code = 1
                Write-Lifecycle "L-Connect reported restoration failures; check its services." 'unconfirmed'
                Write-Failure ("L-Connect did not come back cleanly - the fan and pump curves may " +
                               "still be paused:" + [Environment]::NewLine + $problems.Trim())
            } else {
                Write-Lifecycle "L-Connect restoration confirmed." 'restored'
                Write-Host "Done. L-Connect is back in charge." -ForegroundColor Green
            }
        }
        # A helper that has not reported yet is still using these files to say what happened, so the
        # directory only goes once it has. One left behind this way is cleared by a later run, once
        # this process is gone and the helper has reported.
        if ($Scheduled) { Clear-StartupOwner }
        if (-not $helperStarted -or $confirmed) {
            Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
} finally {
    if ($owned) { $gate.ReleaseMutex() }
    $gate.Dispose()
}
exit $code
