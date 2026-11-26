# Take the lights over from L-Connect, run the control site, and hand them back when you stop.
#
#   .\scripts\lights.ps1                                             # Cyberpunk on this PC
#   .\scripts\lights.ps1 sakura-music                                # any profile
#   .\scripts\lights.ps1 -Name pink-nebula -Host 0.0.0.0 -NoBrowser  # also reachable from the LAN
#   .\scripts\lights.ps1 -DryRun -NoBrowser                          # dry run, L-Connect left alone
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
    [switch]$NoBrowser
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

function ConvertTo-PsLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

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
    $serveArgs = @("serve", "`"$Name`"", "--host", "`"$BindAddress`"")
    if ($DryRun) { $serveArgs += "--dry-run" }
    if (-not $NoBrowser) { $serveArgs += "--open" }
    return Start-Process -FilePath $illuminate -ArgumentList $serveArgs -NoNewWindow -PassThru
}

if (-not (Test-Path -LiteralPath $illuminate)) {
    Write-Failure ("Can't find $illuminate - install the project first: " +
                   '.\.venv\Scripts\python.exe -m pip install -e ".[dev]"')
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

# Stop what is running, remember exactly that, and start back only those parts. Recording each
# takedown after it succeeds is what keeps a half-done stop from starting something it never
# stopped - no second L-Connect window over one that is still live.
#
# The wait ends on whichever comes first: the server reporting it is done, or the server process
# dying. The parent is only watched until the server exists, so that a run abandoned before the
# server ever started cannot strand L-Connect behind an immortal helper.
$helperBody = @'
$podleWatcher = $false
$podleService = $false
$podleGui = $false
$restore = {
    $problems = @()
    if ($podleService) {
        Start-Service LConnectService -ErrorAction Continue -ErrorVariable serviceError
        if ($serviceError) { $problems += "LConnectService: $($serviceError[0].Exception.Message)" }
    }
    if ($podleWatcher) {
        Start-Service LConnectServiceWatcher -ErrorAction Continue -ErrorVariable watcherError
        if ($watcherError) {
            $problems += "LConnectServiceWatcher: $($watcherError[0].Exception.Message)"
        }
    }
    if ($podleGui) {
        Start-Process "C:\Program Files\Lian-Li\L-Connect 3\L-Connect 3.exe" `
            -ErrorAction Continue -ErrorVariable guiError
        if ($guiError) { $problems += "L-Connect 3: $($guiError[0].Exception.Message)" }
    }
    $problems
}
try {
    try {
        if ((Get-Service LConnectServiceWatcher -ErrorAction SilentlyContinue).Status -eq "Running") {
            Stop-Service LConnectServiceWatcher
            $podleWatcher = $true
        }
        if ((Get-Service LConnectService -ErrorAction SilentlyContinue).Status -eq "Running") {
            Stop-Service LConnectService
            $podleService = $true
        }
        foreach ($podleProc in @(Get-Process "L-Connect*" -ErrorAction SilentlyContinue)) {
            try {
                Stop-Process -Id $podleProc.Id -Force -ErrorAction Stop
                if ($podleProc.ProcessName -eq "L-Connect 3") { $podleGui = $true }
                if ($podleProc.ProcessName -eq "L-Connect-Service") { $podleService = $true }
                if ($podleProc.ProcessName -eq "L-Connect-Service-Watcher") { $podleWatcher = $true }
            } catch { }
        }
        Start-Sleep -Seconds 1
    } catch {
        $_ | Out-String | Set-Content -LiteralPath $FailurePath -ErrorAction SilentlyContinue
        exit 1
    }
    New-Item -ItemType File -Path $ReadyPath -ErrorAction SilentlyContinue | Out-Null
    $servePid = 0
    while ($true) {
        if ($servePid -eq 0 -and (Test-Path -LiteralPath $ServePidPath)) {
            $raw = Get-Content -LiteralPath $ServePidPath -Raw -ErrorAction SilentlyContinue
            if ($raw) { [void][int]::TryParse($raw.Trim(), [ref]$servePid) }
        }
        if ($servePid -ne 0) {
            if (-not (Get-Process -Id $servePid -ErrorAction SilentlyContinue)) { break }
        } elseif (Test-Path -LiteralPath $DonePath) {
            break
        } elseif (-not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 200
    }
} finally {
    $problems = @(& $restore)
    $pending = "$RestoredPath.writing"
    Set-Content -LiteralPath $pending -Value ($problems -join [Environment]::NewLine) `
        -ErrorAction SilentlyContinue
    Move-Item -LiteralPath $pending -Destination $RestoredPath -Force -ErrorAction SilentlyContinue
}
'@

# A fresh directory every run: a leftover ready/error/done from a window that was killed must
# never be mistaken for this run's handoff.
$handoff = Join-Path ([System.IO.Path]::GetTempPath()) "podle-handoff-$PID"
Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Path $handoff | Out-Null
$helperStarted = $false
$code = 1
try {
    $ready = Join-Path $handoff "ready"
    $failure = Join-Path $handoff "error.txt"
    $servePidFile = Join-Path $handoff "serve-pid"
    $done = Join-Path $handoff "done"
    $restored = Join-Path $handoff "restored"
    $helper = Join-Path $handoff "lconnect-handoff.ps1"
    Set-Content -LiteralPath $helper -Value (
        '$ErrorActionPreference = "Stop"' + "`n" +
        '$ReadyPath = ' + (ConvertTo-PsLiteral $ready) + "`n" +
        '$FailurePath = ' + (ConvertTo-PsLiteral $failure) + "`n" +
        '$ServePidPath = ' + (ConvertTo-PsLiteral $servePidFile) + "`n" +
        '$DonePath = ' + (ConvertTo-PsLiteral $done) + "`n" +
        '$RestoredPath = ' + (ConvertTo-PsLiteral $restored) + "`n" +
        '$ParentPid = ' + $PID + "`n" +
        $helperBody)

    Write-Host "Closing L-Connect..." -ForegroundColor Cyan
    try {
        Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList @(
            "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "`"$helper`"")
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
        $problems = $null
        if (Test-Path -LiteralPath $restored) {
            $problems = Get-Content -LiteralPath $restored -Raw -ErrorAction SilentlyContinue
        }
        if (-not (Test-Path -LiteralPath $restored)) {
            Write-Failure ("L-Connect did not confirm it came back within $restoreTimeoutS s; " +
                           "check its services before relying on the fan and pump curves.")
        } elseif ($problems -and $problems.Trim()) {
            Write-Failure ("L-Connect did not come back cleanly - the fan and pump curves may " +
                           "still be paused:" + [Environment]::NewLine + $problems.Trim())
        } else {
            Write-Host "Done. L-Connect is back in charge." -ForegroundColor Green
        }
    }
    Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
}
exit $code
