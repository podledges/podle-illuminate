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
# ours is running, because an orphaned server still owns the dongle.
#
# With -HeartbeatPath, a server that is alive but no longer proves it is cooling is ended too. Its
# cooling loop moves that file once a second; when the file stops moving, the server is killed and
# L-Connect takes the fans and pump back. This helper never writes to the dongle itself: WinUSB
# gives it to one process at a time, so while a hung server holds it nobody else can, and once the
# server is gone L-Connect is the better owner.
param(
    [Parameter(Mandatory = $true)][string]$ReadyPath,
    [Parameter(Mandatory = $true)][string]$FailurePath,
    [Parameter(Mandatory = $true)][string]$ServePidPath,
    [Parameter(Mandatory = $true)][string]$DonePath,
    [Parameter(Mandatory = $true)][string]$RestoredPath,
    [Parameter(Mandatory = $true)][int]$ParentPid,
    [string]$HeartbeatPath = ""
)
$ErrorActionPreference = "Stop"

# This run's server is always started after this script, so an `illuminate` that was already
# running when we began - a preview-only site, a monitor - is somebody else's and holds no
# dongle of ours. Anything older than this boundary is therefore not ours to wait for.
$HelperStart = Get-Date

function Test-OurServeRunning {
    foreach ($candidate in @(Get-Process -Name "illuminate" -ErrorAction SilentlyContinue)) {
        try {
            if ($candidate.StartTime -gt $HelperStart) { return $true }
        } catch { }
    }
    return $false
}

# Counted in polls (200 ms each) rather than by the clock, so time asleep is not silence.
$HeartbeatQuietPolls = 50

# The server and every Python under it: `illuminate.exe` starts the venv's python.exe, which starts the
# real one. That last one holds the dongle, and could outlive the others if it is stuck in a USB call.
function Get-ServeFamily([int]$Id) {
    $Id
    foreach ($child in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue `
                         -Filter "ParentProcessId = $Id AND Name LIKE 'python%'")) {
        Get-ServeFamily ([int]$child.ProcessId)
    }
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
$alive = $null
try {
    try {
        $alive = [IO.File]::Open((Join-Path (Split-Path $ReadyPath -Parent) "helper-alive"),
                                 "Create", "Write", "None")
        # Consent can arrive after the launcher gave up or is gone, when a later launch may own L-Connect.
        if ((Test-Path -LiteralPath $DonePath) -or
            -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) { exit 1 }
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
    $beat = $null
    $quiet = 0
    while ($true) {
        if ($HeartbeatPath -and $servePid -ne 0) {  # no file yet is silence too: it hung on the way up
            $latest = Get-Content -LiteralPath $HeartbeatPath -Raw -ErrorAction SilentlyContinue
            if ($latest -ne $beat) { $beat = $latest; $quiet = 0 } else { $quiet++ }
            if ($quiet -ge $HeartbeatQuietPolls) {
                # No time limit: L-Connect must not start while any of them may hold the dongle.
                $family = @(Get-ServeFamily $servePid)
                while ($family = @($family | Where-Object {
                            Get-Process -Id $_ -ErrorAction SilentlyContinue })) {
                    foreach ($member in $family) {
                        Stop-Process -Id $member -Force -ErrorAction SilentlyContinue
                    }
                    Start-Sleep -Milliseconds 200
                }
                break
            }
        }
        if ($servePid -eq 0 -and (Test-Path -LiteralPath $ServePidPath)) {
            $raw = Get-Content -LiteralPath $ServePidPath -Raw -ErrorAction SilentlyContinue
            if ($raw) { [void][int]::TryParse($raw.Trim(), [ref]$servePid) }
        }
        if ($servePid -ne 0) {
            if (-not (Get-Process -Id $servePid -ErrorAction SilentlyContinue)) { break }
        } elseif (Test-Path -LiteralPath $DonePath) {
            break
        } elseif (-not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) {
            if (-not (Test-OurServeRunning)) { break }
        }
        Start-Sleep -Milliseconds 200
    }
} finally {
    $problems = @(& $restore)
    if ($alive) { $alive.Dispose() }
    $pending = "$RestoredPath.writing"
    Set-Content -LiteralPath $pending -Value ($problems -join [Environment]::NewLine) `
        -ErrorAction SilentlyContinue
    Move-Item -LiteralPath $pending -Destination $RestoredPath -Force -ErrorAction SilentlyContinue
}
