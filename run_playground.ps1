# Opens Microsoft 365 Agents Playground against the local VIRA.
# VIRA must be running in Playground mode (PLAYGROUND=true in its environment, never in the server's .env):
# it then uses anonymous auth, so the Playground connects without credentials (a signed token would fail).
Set-Location -Path $PSScriptRoot

$port = "3978"
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*PORT\s*=\s*(\d+)') { $port = $Matches[1] }
}
$endpoint = "http://localhost:$port/api/messages"

Write-Host "Starting Microsoft 365 Agents Playground for VIRA at $endpoint ..." -ForegroundColor Cyan
npx agentsplayground -e $endpoint -c emulator
