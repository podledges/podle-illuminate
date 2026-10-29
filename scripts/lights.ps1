# Take the lights over from L-Connect, run the control site, and hand them back when you stop.
#
#   .\scripts\lights.ps1                 # Cyberpunk on the real PC
#   .\scripts\lights.ps1 sakura-music    # any profile
#   .\scripts\lights.ps1 -DryRun         # site + wireless dry run, L-Connect untouched
#
# Asks for admin once (stopping L-Connect's services needs it). Ctrl+C stops; L-Connect then comes back
# on its own, so fan and pump curves resume. While this runs, the curves are paused at their last speed.
param(
    [string]$Name = "cyberpunk",
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$illuminate = Join-Path $root ".venv\Scripts\illuminate.exe"
$lconnect = "C:\Program Files\Lian-Li\L-Connect 3\L-Connect 3.exe"

if ($DryRun) {
    & $illuminate serve $Name --wireless --open
    exit $LASTEXITCODE
}

# Re-launch as admin in a new window that stays open, so you can read the output.
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Start-Process powershell -Verb RunAs -ArgumentList @(
        "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-Name", $Name)
    exit
}

Set-Location $root
try {
    Write-Host "Closing L-Connect..." -ForegroundColor Cyan
    Stop-Service LConnectServiceWatcher   # watcher first, or it restarts the service
    Stop-Service LConnectService
    Get-Process "L-Connect*" -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Seconds 1

    Write-Host "Starting $Name. Ctrl+C to stop and give the lights back to L-Connect." -ForegroundColor Magenta
    & $illuminate serve $Name --wireless --send --open
}
finally {
    Write-Host "Restoring L-Connect..." -ForegroundColor Cyan
    Start-Service LConnectService
    Start-Service LConnectServiceWatcher
    Start-Process $lconnect
    Write-Host "Done. L-Connect is back in charge." -ForegroundColor Green
}
