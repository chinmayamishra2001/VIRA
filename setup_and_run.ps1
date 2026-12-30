Set-Location -Path $PSScriptRoot

Write-Host "Setting up VIRA Bot environment..." -ForegroundColor Cyan

$PythonVersion = python --version 2>&1
if ($null -eq $PythonVersion -or $PythonVersion -match "not found") {
    Write-Error "Python is not installed or not in the system PATH. Please install Python 3.10+ on this server."
    Exit
}
Write-Host "Using Python: $PythonVersion" -ForegroundColor Green

if (-not (Test-Path ".venv")) {
    Write-Host "Creating python virtual environment (.venv)..." -ForegroundColor Cyan
    python -m venv .venv
}

Write-Host "Installing dependencies..." -ForegroundColor Cyan
$installResult = & ".\.venv\Scripts\pip" install --no-index --find-links=offline_packages -r requirements.txt 2>&1
if ($LastExitCode -ne 0) {
    Write-Host "Offline installation failed (likely due to Python version mismatch). Retrying online from PyPI..." -ForegroundColor Yellow
    & ".\.venv\Scripts\pip" install -r requirements.txt
}

Write-Host "Starting VIRA Bot Server..." -ForegroundColor Cyan
Write-Host "The server will listen on http://0.0.0.0:8082/api/messages" -ForegroundColor Yellow
& ".\.venv\Scripts\python" app.py
