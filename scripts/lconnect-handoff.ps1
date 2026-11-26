# The privileged half of scripts\lights.ps1: stop L-Connect, wait for the server to finish, and
# start back exactly what was stopped. It never runs the server and never serves HTTP, so the
# control site stays unelevated no matter what this script is given.
#
# Not meant to be run by hand. lights.ps1 launches it elevated and passes the paths of the files
# the two halves signal each other through.
#
# Stop what is running, remember exactly that, and start back only those parts. Recording each
# takedown after it succeeds is what keeps a half-done stop from starting something it never
# stopped - no second L-Connect window over one that is still live.
#
# The wait ends when the server process dies. Until the server's id is published, `done` stands
# in for it, and the parent's death is the last resort - and even then only once no server of
# ours is running, because an orphaned server still owns the dongle. That last wait is bounded:
# L-Connect coming back late beats L-Connect never coming back.
param(
    [Parameter(Mandatory = $true)][string]$ReadyPath,
    [Parameter(Mandatory = $true)][string]$FailurePath,
    [Parameter(Mandatory = $true)][string]$ServePidPath,
    [Parameter(Mandatory = $true)][string]$DonePath,
    [Parameter(Mandatory = $true)][string]$RestoredPath,
    [Parameter(Mandatory = $true)][int]$ParentPid
)
$ErrorActionPreference = "Stop"

# This run's server is always started after this script, so an `illuminate` that was already
# running when we began - a preview-only site, a monitor - is somebody else's and holds no
# dongle of ours. Anything older than this boundary is therefore not ours to wait for.
$HelperStart = Get-Date
$OrphanGraceS = 120
$parentGoneAt = $null

function Test-OurServeRunning {
    foreach ($candidate in @(Get-Process -Name "illuminate" -ErrorAction SilentlyContinue)) {
        try {
            if ($candidate.StartTime -gt $HelperStart) { return $true }
        } catch { }
    }
    return $false
}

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
            if ($null -eq $parentGoneAt) { $parentGoneAt = Get-Date }
            if (-not (Test-OurServeRunning)) { break }
            if (((Get-Date) - $parentGoneAt).TotalSeconds -ge $OrphanGraceS) { break }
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
