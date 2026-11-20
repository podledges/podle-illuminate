# Open the control site with Cyberpunk or another named profile.
# `illuminate serve` drives the real lights and does the L-Connect handoff; it elevates only the
# handoff helper, so this window stays unelevated and keeps every message it prints.
# L-Connect comes back on its own when this window closes, with no second prompt.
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
