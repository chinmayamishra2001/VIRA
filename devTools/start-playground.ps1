# Opens Microsoft 365 Agents Playground connected to the VIRA running on this computer.
# Starts VIRA first (start-web.ps1) if it isn't running. Close this window or press Ctrl+C to stop the Playground;
# VIRA keeps running. In the Playground you are TEST_USER_EMAIL from .env.

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$port = 3978
$line = Get-Content "$root\.env" | Where-Object { $_ -match '^\s*PORT\s*=\s*(\d+)' } | Select-Object -Last 1
if ($line -match '(\d+)') { $port = [int]$Matches[1] }

function Test-Listening($p) { [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) }

if (-not (Get-Command agentsplayground -ErrorAction SilentlyContinue)) {
    throw "Agents Playground is not installed. Run: npm install -g @microsoft/m365agentsplayground"
}
if (-not (Test-Listening $port)) {
    Write-Host "Starting VIRA..."
    Start-Process powershell -ArgumentList '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSScriptRoot\start-web.ps1`""
    for ($i = 0; $i -lt 90 -and -not (Test-Listening $port); $i++) { Start-Sleep 1 }
    if (-not (Test-Listening $port)) { throw "VIRA did not start on port $port. Check the VIRA window." }
}

# No credentials: with PLAYGROUND=true VIRA uses anonymous sign-in for the Playground.
Set-Location $env:TEMP     # the Playground writes its log to the current folder; keep it out of the repo
agentsplayground -e "http://127.0.0.1:$port/api/messages" -c emulator
