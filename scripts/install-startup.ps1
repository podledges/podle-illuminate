# Register or remove one delayed, limited Windows sign-in task for this checkout.
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Remove,
    [ValidateSet('127.0.0.1', '0.0.0.0')][string]$BindAddress = '127.0.0.1',
    [ValidateSet('lconnect', 'snapshot')][string]$Registry = 'lconnect',
    [switch]$Screens
)
$ErrorActionPreference = 'Stop'
$taskName = 'PodleIlluminate Startup'
$taskPath = '\'
$description = 'PodleIlluminate delayed interactive sign-in launch (managed by install-startup.ps1).'
$root = Split-Path $PSScriptRoot -Parent
$routine = Join-Path $PSScriptRoot 'startup.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$user = $identity.Name
$powershell = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
if ($task) {
    $actions = @($task.Actions)
    $owner = $task.Principal.UserId
    if ($task.Description -eq $description -and $owner -notmatch '^S-1-') {
        if ($owner -notmatch '\\') { $owner = "$env:COMPUTERNAME\$owner" }
        $owner = ([Security.Principal.NTAccount]$owner).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($task.Description -ne $description -or $owner -ne $identity.User.Value -or
        $actions.Count -ne 1 -or $actions[0].Execute.Trim('"') -ne $powershell -or
        $actions[0].Arguments -notmatch ' -File "[^"\r\n]+[/\\]scripts[/\\]startup\.ps1"(?: |$)') {
        throw "A different task already uses '$taskName'; inspect it locally before replacing or removing it."
    }
}

if ($Remove) {
    if (-not $task) {
        Write-Host "Scheduled task '$taskName' is already absent."
    } elseif ($PSCmdlet.ShouldProcess($taskName, 'Remove future sign-in launches')) {
        Unregister-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Confirm:$false
        Write-Host "Removed '$taskName'. Use scripts/startup.ps1 -Stop to end a current scheduled run safely."
    }
    return
}

$illuminate = Join-Path $root '.venv/Scripts/illuminate.exe'
foreach ($path in @($routine, (Join-Path $PSScriptRoot 'lights.ps1'),
        (Join-Path $PSScriptRoot 'lconnect-handoff.ps1'), $illuminate, $powershell)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Required file not found: $path" }
}
if (-not (Test-Path -LiteralPath (Join-Path $root 'profiles') -PathType Container)) {
    throw 'Profile directory missing; install from the stable PodleIlluminate checkout.'
}
$previous = $env:PODLE_HOME
try {
    $env:PODLE_HOME = $root
    & $illuminate check-launch --root $root --registry $Registry
    if ($LASTEXITCODE -ne 0) {
        throw ('Launch preflight failed. Choose a profile once with scripts/lights.ps1 -Name <slug>, ' +
               "and check that the '$Registry' registry has bindings, before installing.")
    }
} finally {
    $env:PODLE_HOME = $previous
}

$arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$routine`""
if ($BindAddress -ne '127.0.0.1') { $arguments += " -BindAddress $BindAddress" }
if ($Registry -ne 'lconnect') { $arguments += " -Registry $Registry" }
if ($Screens) { $arguments += ' -Screens' }
if ($BindAddress -eq '0.0.0.0') { Write-Warning 'The ordinary control site and API are unauthenticated on the LAN.' }
if ($PSCmdlet.ShouldProcess($taskName, "Register delayed sign-in launch for $user from $root")) {
    $action = New-ScheduledTaskAction -Execute "$powershell" -Argument $arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $trigger.Delay = 'PT60S'
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Description $description `
        -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Write-Host "Registered '$taskName' for $user from $root."
}
