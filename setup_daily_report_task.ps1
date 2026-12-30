# The project's virtual environment is "venv" (older setups used ".venv")
$Python = "$PSScriptRoot\.venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { $Python = "$PSScriptRoot\venv\Scripts\python.exe" }
if (-not (Test-Path $Python)) { Write-Host "No virtual environment found (venv or .venv)." -ForegroundColor Red; exit 1 }
$Action = New-ScheduledTaskAction -Execute $Python -Argument "$PSScriptRoot\send_daily_report.py" -WorkingDirectory "$PSScriptRoot"
$Trigger = New-ScheduledTaskTrigger -Daily -At 8:00AM
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName "VIRA Daily Chatlogs Report" -Action $Action -Trigger $Trigger -Settings $Settings -Description "Sends VIRA daily Excel chatlogs report to managers at 8:00 AM." -Force

Write-Host "Task successfully registered in Windows Task Scheduler to run daily at 8:00 AM!" -ForegroundColor Green
