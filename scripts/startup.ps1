# Hidden, unelevated task entry point. -Stop requests a clean exit from that task's server only.
[CmdletBinding()]
param(
    [ValidateSet('127.0.0.1', '0.0.0.0')][string]$BindAddress = '127.0.0.1',
    [ValidateSet('lconnect', 'snapshot')][string]$Registry = 'lconnect',
    [switch]$Screens,
    [switch]$Stop
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$localState = Join-Path $env:LOCALAPPDATA 'PodleIlluminate'
$log = Join-Path $localState 'startup.log'
$ownerFile = Join-Path $localState 'startup-owner.json'

function Write-StartupLog([string]$Message) {
    # Only lifecycle messages and the checkout root are written, never command transcripts or site URLs.
    try {
        New-Item -ItemType Directory -Path $localState -Force | Out-Null
        if ((Test-Path -LiteralPath $log) -and (Get-Item -LiteralPath $log).Length -ge 65536) {
            Move-Item -LiteralPath $log -Destination "$log.old" -Force
        }
        $safe = $Message -replace '[\x00-\x1f\x7f]', ' '
        Add-Content -LiteralPath $log -Value ('{0:o} {1}' -f [DateTimeOffset]::Now, $safe) -Encoding UTF8
    } catch {
        Write-Warning 'Could not write the local PodleIlluminate startup log.'
    }
}

function Set-StartupOwner {
    New-Item -ItemType Directory -Path $localState -Force | Out-Null
    @{
        root = $root
        processId = $PID
        started = (Get-Process -Id $PID).StartTime.ToUniversalTime().ToString('yyyyMMddHHmmss')
    } | ConvertTo-Json -Compress | Set-Content -LiteralPath "$ownerFile.$PID" -Encoding UTF8
    Move-Item -LiteralPath "$ownerFile.$PID" -Destination $ownerFile -Force
}

function Clear-StartupOwner {
    Remove-Item -LiteralPath $ownerFile, "$ownerFile.$PID" -Force -ErrorAction SilentlyContinue
}

if ($Stop) {
    if (-not (Test-Path -LiteralPath $ownerFile)) { throw 'No scheduled live Illuminate session to stop.' }
    $owner = Get-Content -LiteralPath $ownerFile -Raw | ConvertFrom-Json
    $ownerId = [int]$owner.processId
    $process = Get-Process -Id $ownerId -ErrorAction SilentlyContinue
    if ($owner.root -ne $root -or -not $process -or
        $process.StartTime.ToUniversalTime().ToString('yyyyMMddHHmmss') -ne $owner.started) {
        throw 'No scheduled live Illuminate session from this checkout to stop.'
    }
    $channel = Join-Path ([IO.Path]::GetTempPath()) "podle-handoff-$ownerId"
    New-Item -ItemType File -Path (Join-Path $channel 'stop-request') -Force | Out-Null
    if (-not $process.WaitForExit(95000)) {
        throw 'Stop did not finish in time. Check startup.log and L-Connect before restarting.'
    }
    Write-Host 'The scheduled launcher exited. Check startup.log for confirmed L-Connect restoration.'
    return
}

$env:PODLE_HOME = $root
Write-StartupLog "Delayed sign-in action starting from $root"
try {
    & (Join-Path $PSScriptRoot 'lights.ps1') -NoBrowser -Scheduled -BindAddress $BindAddress `
        -Registry $Registry -Screens:$Screens
    $code = $LASTEXITCODE
    Write-StartupLog "Sign-in action exited (code $code)."
    exit $code
} catch {
    Write-StartupLog 'Sign-in action failed; check the checkout, installation and L-Connect locally.'
    exit 1
}
