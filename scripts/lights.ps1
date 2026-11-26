# Take the lights over from L-Connect, run the control site, and hand them back when you stop.
#
#   .\scripts\lights.ps1                                             # Cyberpunk on this PC
#   .\scripts\lights.ps1 sakura-music                                # any profile
#   .\scripts\lights.ps1 -Name pink-nebula -Host 0.0.0.0 -NoBrowser  # also reachable from the LAN
#   .\scripts\lights.ps1 -DryRun                                     # dry run, L-Connect left alone
#
# Admin is asked for once, and only a small helper gets it. That helper stops L-Connect, waits for
# this window to finish, and starts back exactly what it stopped - it never runs the server. The
# control site and its HTTP API always run unelevated, in this window, whatever -Host you pass.
# Ctrl+C stops; L-Connect comes back on its own either way, so fan and pump curves resume.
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

function Write-Failure([string]$Message) {
    Write-Host $Message -ForegroundColor Red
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

$serveArgs = @("serve", $Name, "--host", $BindAddress)
if ($DryRun) { $serveArgs += "--dry-run" }
if (-not $NoBrowser) { $serveArgs += "--open" }

Set-Location $root

# A dry run validates packets without opening the dongle, so it needs no handoff and no admin.
if ($DryRun) {
    & $illuminate @serveArgs
    exit $LASTEXITCODE
}

function ConvertTo-PsLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

# Stop what is running, remember exactly that, and start back only those parts. Recording each
# takedown after it succeeds is what keeps a half-done stop from starting something it never
# stopped - no second L-Connect window over one that is still live.
$helperBody = @'
$podleWatcher = $false
$podleService = $false
$podleGui = $false
$restore = {
    if ($podleService) { Start-Service LConnectService -ErrorAction Continue }
    if ($podleWatcher) { Start-Service LConnectServiceWatcher -ErrorAction Continue }
    if ($podleGui) {
        Start-Process "C:\Program Files\Lian-Li\L-Connect 3\L-Connect 3.exe" -ErrorAction Continue
    }
}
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
    & $restore
    exit 1
}
try {
    New-Item -ItemType File -Path $ReadyPath -ErrorAction SilentlyContinue | Out-Null
    Wait-Process -Id $ParentPid -ErrorAction SilentlyContinue
} finally {
    & $restore
}
'@

$handoff = Join-Path ([System.IO.Path]::GetTempPath()) "podle-handoff-$PID"
New-Item -ItemType Directory -Path $handoff -Force | Out-Null
$handedOff = $false
$code = 1
try {
    $ready = Join-Path $handoff "ready"
    $failure = Join-Path $handoff "error.txt"
    $helper = Join-Path $handoff "lconnect-handoff.ps1"
    Set-Content -LiteralPath $helper -Value (
        '$ErrorActionPreference = "Stop"' + "`n" +
        '$ReadyPath = ' + (ConvertTo-PsLiteral $ready) + "`n" +
        '$FailurePath = ' + (ConvertTo-PsLiteral $failure) + "`n" +
        '$ParentPid = ' + $PID + "`n" +
        $helperBody)

    Write-Host "Closing L-Connect..." -ForegroundColor Cyan
    try {
        Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList @(
            "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "`"$helper`"")
    } catch {
        Write-Failure "Couldn't stop L-Connect: $_"
        exit 1
    }

    # Fail closed: drive nothing until the helper says it owns L-Connect.
    $deadline = (Get-Date).AddSeconds($handoffTimeoutS)
    while (-not (Test-Path -LiteralPath $ready)) {
        if (Test-Path -LiteralPath $failure) {
            $reason = (Get-Content -LiteralPath $failure -Raw -ErrorAction SilentlyContinue)
            Write-Failure "Couldn't stop L-Connect: $reason"
            exit 1
        }
        if ((Get-Date) -gt $deadline) {
            Write-Failure "Couldn't stop L-Connect: no answer within $handoffTimeoutS s."
            exit 1
        }
        Start-Sleep -Milliseconds 100
    }
    $handedOff = $true

    Write-Host "Starting $Name. Ctrl+C to stop and give the lights back to L-Connect." -ForegroundColor Magenta
    & $illuminate @serveArgs
    $code = $LASTEXITCODE
}
finally {
    Remove-Item -LiteralPath $handoff -Recurse -Force -ErrorAction SilentlyContinue
    if ($handedOff) {
        Write-Host "L-Connect comes back as this window closes." -ForegroundColor Cyan
    }
}
exit $code
