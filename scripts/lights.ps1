# Take the lights over from L-Connect, run the control site, and hand them back when you stop.
#
#   .\scripts\lights.ps1                                             # Cyberpunk on this PC
#   .\scripts\lights.ps1 sakura-music                                # any profile
#   .\scripts\lights.ps1 -Name pink-nebula -Host 0.0.0.0 -NoBrowser  # also reachable from the LAN
#   .\scripts\lights.ps1 -DryRun -NoBrowser                          # dry run, L-Connect left alone
#   .\scripts\lights.ps1 -Registry snapshot                          # bindings from our own snapshot
#   .\scripts\lights.ps1 -Host 0.0.0.0 -NoBrowser -Screens           # the fan screens too (Home Assistant)
#
# Admin is asked for once, and only a small helper gets it. That helper stops L-Connect, waits for
# the server to finish, and starts back exactly what it stopped - it never runs the server itself.
# The control site and its HTTP API always run unelevated, in this window, whatever -Host you pass.
# Ctrl+C stops the run and L-Connect comes straight back, so fan and pump curves resume before the
# prompt returns; killing the server or the window outright still brings it back. Nothing is
# started back until the server is really gone, and anything that failed to come back is named
# rather than reported as success.
param(
    [string]$Name = "cyberpunk",
    [Alias("Host")]
    [string]$BindAddress = "127.0.0.1",
    [switch]$DryRun,
    [switch]$NoBrowser,
    # Also drive the fan screens, with the phone page the Home Assistant card's Edit / crop opens.
    [switch]$Screens,
    # Where the bindings come from: L-Connect's live file, or our snapshot (`illuminate inventory
    # import`), which keeps working when L-Connect deletes its file (docs/inventory.md).
    [ValidateSet("lconnect", "snapshot")]
    [string]$Registry = "lconnect"
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$illuminate = Join-Path $root ".venv\Scripts\illuminate.exe"
$handoffTimeoutS = 120
$restoreTimeoutS = 60
$serveExitTimeoutS = 30

function Write-Failure([string]$Message) {
    Write-Host $Message -ForegroundColor Red
}

# Every run owns `podle-handoff-<pid>` under the temp directory, and a run whose restore was
# never confirmed leaves its own behind on purpose, so its helper still has somewhere to report.
# Clearing those is this run's job. A directory is only safe to take once its owner is gone and
# its helper has written `restored`, which is the last thing a helper ever does: either of them
# still alive could still be writing there.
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
        if (-not (Test-Path -LiteralPath (Join-Path $dir.FullName "restored"))) { continue }
        Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Clear-StaleHandoffs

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
    $serveArgs = @("serve", "`"$Name`"", "--host", "`"$BindAddress`"", "--registry", $Registry)
    if ($DryRun) { $serveArgs += "--dry-run" }
    if (-not $NoBrowser) { $serveArgs += "--open" }
    if ($Screens) { $serveArgs += @("--screens", "--phone") }
    return Start-Process -FilePath $illuminate -ArgumentList $serveArgs -NoNewWindow -PassThru
}

$helper = Join-Path $PSScriptRoot "lconnect-handoff.ps1"

if (-not (Test-Path -LiteralPath $illuminate)) {
    Write-Failure ("Can't find $illuminate - install the project first: " +
                   '.\.venv\Scripts\python.exe -m pip install -e ".[dev]"')
    exit 1
}
if (-not $DryRun -and -not (Test-Path -LiteralPath $helper)) {
    Write-Failure "Can't find $helper - it ships beside this script and does the L-Connect handoff."
    exit 1
}

Set-Location $root

# A dry run validates packets without opening the dongle, so it needs no handoff and no admin.
if ($DryRun) {
    $serve = Start-Serve
    $serve.WaitForExit()
    exit $serve.ExitCode
}

# Nothing is taken from L-Connect for a run that could never drive anything. Counting senders
# does not claim them, so this answers now, while L-Connect still owns the dongle - before any
# consent prompt, any stopped service, and any paused fan or pump curve.
& $illuminate check-dongle
if ($LASTEXITCODE -ne 0) {
    Write-Failure "Not starting: there is no dongle to drive. L-Connect is untouched."
    exit 1
}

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
    Write-Host "Closing L-Connect..." -ForegroundColor Cyan
    try {
        Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList @(
            "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "`"$helper`"",
            "-ReadyPath", "`"$ready`"", "-FailurePath", "`"$failure`"",
            "-ServePidPath", "`"$servePidFile`"", "-DonePath", "`"$done`"",
            "-RestoredPath", "`"$restored`"", "-ParentPid", $PID)
        $helperStarted = $true
    } catch {
        Write-Failure "Couldn't stop L-Connect: $_"
        exit 1
    }

    # Fail closed: drive nothing until the helper says it owns L-Connect.
    $deadline = (Get-Date).AddSeconds($handoffTimeoutS)
    while (-not (Test-Path -LiteralPath $ready)) {
        if (Test-Path -LiteralPath $failure) {
            $reason = Get-Content -LiteralPath $failure -Raw -ErrorAction SilentlyContinue
            Write-Failure "Couldn't stop L-Connect: $reason"
            exit 1
        }
        if ((Get-Date) -gt $deadline) {
            Write-Failure "Couldn't stop L-Connect: no answer within $handoffTimeoutS s."
            exit 1
        }
        Start-Sleep -Milliseconds 100
    }

    Write-Host "Starting $Name. Ctrl+C to stop and give the lights back to L-Connect." -ForegroundColor Magenta
    $serve = Start-Serve
    Set-Content -LiteralPath $servePidFile -Value $serve.Id
    $serve.WaitForExit()
    $code = $serve.ExitCode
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
        Write-Host "Restoring L-Connect..." -ForegroundColor Cyan
        $until = (Get-Date).AddSeconds($restoreTimeoutS)
        while (-not (Test-Path -LiteralPath $restored) -and (Get-Date) -lt $until) {
            Start-Sleep -Milliseconds 100
        }
        $confirmed = Test-Path -LiteralPath $restored
        $problems = $null
        if ($confirmed) {
            $problems = Get-Content -LiteralPath $restored -Raw -ErrorAction SilentlyContinue
        }
        if (-not $confirmed) {
            Write-Failure ("L-Connect did not confirm it came back within $restoreTimeoutS s; " +
                           "check its services before relying on the fan and pump curves.")
        } elseif ($problems -and $problems.Trim()) {
            Write-Failure ("L-Connect did not come back cleanly - the fan and pump curves may " +
                           "still be paused:" + [Environment]::NewLine + $problems.Trim())
        } else {
            Write-Host "Done. L-Connect is back in charge." -ForegroundColor Green
        }
    }
    # A helper that has not reported yet is still using these files to say what happened, so the
    # directory only goes once it has. One left behind this way is cleared by a later run, once
    # this process is gone and the helper has reported.
    if (-not $helperStarted -or $confirmed) {
        Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $code
