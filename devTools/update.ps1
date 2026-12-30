# Brings in new work from other branches and restarts VIRA, so new modules show in the web app at once.
#
#   .\devTools\update.ps1                                  # merge origin/master, then restart VIRA
#   .\devTools\update.ps1 -Branches master,joseph-osubu    # also take a teammate's branch before it reaches master
#   .\devTools\update.ps1 -NoRestart                       # merge only
#
# Why the restart matters: VIRA reads app.py once when it starts, and the web app's menu lists the modules app.py wires
# in (feature_registry.py). Pulled code shows up only after a restart; then reload the web page.
#
# Steps: fetch -> keep your uncommitted changes aside (stash) -> merge each branch (stops on a conflict and undoes that
# merge) -> put your changes back -> install packages if requirements.txt changed -> list the new modules -> restart.

param(
    [string[]]$Branches = @('master'),
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
$root   = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root 'venv\Scripts\python.exe'
$port   = 3978                                                     # VIRA's default; .env or the shell can change it
$envPort = Select-String -Path (Join-Path $root '.env') -Pattern '^\s*PORT\s*=\s*"?(\d+)' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($envPort) { $port = [int]$envPort.Matches[0].Groups[1].Value }
if ($env:PORT) { $port = [int]$env:PORT }
Set-Location $root
$env:GCM_INTERACTIVE = 'always'

function Invoke-Git { & git @args; if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed" } }

Write-Output "Fetching from GitHub..."
Invoke-Git fetch origin --prune --quiet
$before = (git rev-parse HEAD).Trim()

# Your own uncommitted work is kept aside during the merge (git refuses to merge over staged changes).
$stashed = $false
if (git status --porcelain --untracked-files=no) {
    Invoke-Git stash push --quiet -m "update.ps1 $(Get-Date -Format s)"
    $stashed = $true
    Write-Output "Your uncommitted changes are set aside for the merge."
}

$failed = $null
try {
    foreach ($b in $Branches) {
        $ref = "origin/$($b -replace '^origin/', '')"
        git rev-parse --verify --quiet $ref | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Warning "There is no branch $ref on GitHub; skipped."; continue }
        Write-Output "Merging $ref..."
        git merge --no-edit $ref
        if ($LASTEXITCODE -ne 0) {
            git merge --abort 2>$null
            $failed = $ref
            break
        }
    }
} finally {
    if ($stashed) {
        git stash pop --index --quiet
        if ($LASTEXITCODE -ne 0) { Write-Warning "Your set-aside changes could not be put back automatically: run 'git stash pop' and resolve." }
        else { Write-Output "Your uncommitted changes are back." }
    }
}
if ($failed) {
    throw "$failed conflicts with your branch, so that merge was undone (nothing changed from it). Merge it by hand: git merge $failed"
}

$after = (git rev-parse HEAD).Trim()
if ($before -eq $after) {
    Write-Output "Already up to date: nothing new to merge."
} else {
    $changed = git diff --name-only --diff-filter=AM $before $after
    if ($changed -contains 'requirements.txt') {
        Write-Output "requirements.txt changed: installing packages..."
        & $python -m pip install -q -r requirements.txt
        if ($LASTEXITCODE -ne 0) { throw "Installing packages failed; see the messages above." }
    }
    $newFiles = git diff --name-only --diff-filter=A $before $after | Where-Object { $_ -match '\.(py|html)$' }
    if ($newFiles) { Write-Output "New files:"; $newFiles | ForEach-Object { Write-Output "  $_" } }
}

if ($NoRestart) { Write-Output "Not restarted (-NoRestart). Restart VIRA to see the new modules."; return }

# Restart: stop whatever listens on the port, start VIRA in its own window, wait until it listens.
Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
Start-Sleep 1
New-Item -ItemType Directory -Force "$root\scratch" | Out-Null      # vira.log (ignored by git)
$log = "$root\scratch\vira.log"
Set-Content -Path $log -Value "VIRA started $(Get-Date -Format s)" -Encoding utf8
$cmd = "`$host.UI.RawUI.WindowTitle = 'VIRA'; Set-Location '$root'; & '$python' -u .\app.py 2>&1 | ForEach-Object { `$line = `"`$_`"; `$line; Add-Content -Path '$log' -Value `$line -Encoding utf8 }"
Start-Process powershell -ArgumentList '-NoExit', '-ExecutionPolicy', 'Bypass', '-Command', $cmd -WorkingDirectory $root
$deadline = (Get-Date).AddSeconds(90)
while (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
    if ((Get-Date) -gt $deadline) { throw "VIRA did not start on port $port within 90 seconds. Check the VIRA window or scratch\vira.log." }
    Start-Sleep 1
}
Write-Output "VIRA restarted on port $port. Reload the web app page to see the new modules."
