# Starts VIRA on this computer and opens the web app at http://localhost:<PORT>/app.
# Settings come from .env (PLAYGROUND=true turns on the local "sign in as" page; HOST=127.0.0.1 keeps it on this computer).
# Stop it with Ctrl+C in this window. If VIRA is already running, this only opens the browser;
# add -Restart to stop the running copy and start again (needed after editing Python files).

param([switch]$Restart)

$ErrorActionPreference = 'Stop'
$root   = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'
Set-Location $root

if (-not (Test-Path $python))      { throw "Python environment not found at $python" }
if (-not (Test-Path "$root\.env")) { throw ".env not found in $root" }

$port = 3978
$line = Get-Content "$root\.env" | Where-Object { $_ -match '^\s*PORT\s*=\s*(\d+)' } | Select-Object -Last 1
if ($line -match '(\d+)') { $port = [int]$Matches[1] }

$busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($busy) {
    $id = $busy.OwningProcess
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$id"
    if ($proc.CommandLine -notmatch 'app\.py') { throw "Port $port is in use by another program: $($proc.Name) (process $id)." }
    if (-not $Restart) {
        Write-Host "VIRA is already running at http://localhost:$port/app (add -Restart to restart it)." -ForegroundColor Green
        Start-Process "http://localhost:$port/app"
        return
    }
    Write-Host "Stopping the running copy (process $id)..."
    Stop-Process -Id $id -Force
    for ($i = 0; $i -lt 15 -and (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
}

# Open the browser once the server is listening
Start-Job -ArgumentList $port -ScriptBlock {
    param($port)
    for ($i = 0; $i -lt 90; $i++) {
        if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { Start-Process "http://localhost:$port/app"; return }
        Start-Sleep 1
    }
} | Out-Null

$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = $root
& $python -u .\app.py
