# Open the control site with Cyberpunk or another named profile.
# `illuminate serve` handles administrator access and the L-Connect handoff for real hardware.
#
#   .\scripts\lights.ps1                 # Cyberpunk on the real PC
#   .\scripts\lights.ps1 sakura-music    # any profile
#   .\scripts\lights.ps1 -DryRun         # site + wireless dry run, L-Connect untouched
param(
    [string]$Name = "cyberpunk",
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$illuminate = Join-Path $root ".venv\Scripts\illuminate.exe"

Set-Location $root
if ($DryRun) {
    & $illuminate serve $Name --dry-run --open
} else {
    & $illuminate serve $Name --open
}
exit $LASTEXITCODE
