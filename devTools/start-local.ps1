# Starts VIRA locally (Python 3.12 venv) and Microsoft 365 Agents Playground.
# Each runs in its own window, so this script returns once VIRA is listening
# (Power Automate Desktop waits for "Run PowerShell script" to finish).

$ErrorActionPreference = 'Stop'
$root   = Split-Path $PSScriptRoot -Parent   # repo folder (this script lives in devTools\)
$python = Join-Path $root 'venv\Scripts\python.exe'
$port   = 3978
Set-Location $root

if (-not (Test-Path $python))       { throw "venv not found at $python" }
if (-not (Test-Path "$root\.env"))  { throw ".env not found in $root" }
New-Item -ItemType Directory -Force "$root\scratch" | Out-Null   # holds vira.log (ignored by git)

# 1. LocalDB
& 'C:\Program Files\Microsoft SQL Server\170\Tools\Binn\SqlLocalDB.exe' start MSSQLLocalDB | Out-Null

# 2. Free the port if an old server is still running
Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
Start-Sleep 1

# 3. VIRA server in its own window
$cmd = "`$host.UI.RawUI.WindowTitle = 'VIRA'; Set-Location '$root'; `$env:PYTHONPATH = '$root'; `$env:PLAYGROUND = 'true'; & '$python' -u .\app.py 2>&1 | ForEach-Object { `"`$_`" } | Tee-Object -FilePath '$root\scratch\vira.log'"
Start-Process powershell -ArgumentList '-NoExit', '-ExecutionPolicy', 'Bypass', '-Command', $cmd -WorkingDirectory $root

# 4. Wait until the server is listening (up to 90 seconds)
$deadline = (Get-Date).AddSeconds(90)
while (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
    if ((Get-Date) -gt $deadline) { throw "VIRA did not start listening on port $port within 90 seconds. Check the VIRA window." }
    Start-Sleep 1
}
Write-Output "VIRA started on http://127.0.0.1:$port"

# 5. Playground in its own window. No credentials: with PLAYGROUND=true VIRA uses
#    anonymous auth, and a signed token from the Playground fails validation.
$cmd = "`$host.UI.RawUI.WindowTitle = 'Agents Playground'; Set-Location '$root'; agentsplayground -e 'http://127.0.0.1:$port/api/messages' -c 'emulator'"
Start-Process powershell -ArgumentList '-NoExit', '-ExecutionPolicy', 'Bypass', '-Command', $cmd -WorkingDirectory $root
Write-Output "Agents Playground started"
