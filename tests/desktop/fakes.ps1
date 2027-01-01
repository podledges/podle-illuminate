# Injected only into a temporary test package. No real handoff command can run.
function Start-Process {
    [CmdletBinding()]param($FilePath,$ArgumentList,$Verb,$WindowStyle,[switch]$PassThru,[switch]$NoNewWindow)
    if ($FilePath -eq $illuminate -and !$Verb) {
        return Microsoft.PowerShell.Management\Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -NoNewWindow -PassThru
    }
    if ($Verb -ne 'RunAs') { throw 'Unexpected process launch' }
    [IO.File]::WriteAllText((Join-Path $env:PODLE_HOME 'consent'), 'requested')
    if ($env:FAKE_CASE -eq 'declined') { throw 'Cancelled by user' }
    # The helper copy has stand-ins for every service and process cmdlet. No elevation.
    Microsoft.PowerShell.Management\Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -NoNewWindow
}
