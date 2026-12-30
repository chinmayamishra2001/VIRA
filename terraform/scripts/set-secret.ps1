<#
.SYNOPSIS
    Fills (or updates) VIRA's Secrets Manager secret vira/uat/env, one value at a time.

.DESCRIPTION
    Asks for each key without showing what you type. Press Enter to keep a value that is already saved.
    VIRA_WEB_SECRET and VIRA_WEBHOOK_KEY are generated when left empty. Nothing is written to disk except a temporary
    file that is deleted straight after the upload. Run it as many times as you like.

.EXAMPLE
    .\terraform\scripts\set-secret.ps1
#>
param(
    [string]$SecretId = "vira/uat/env",
    [string]$Region = "eu-west-1"
)

# "Continue", not "Stop": Windows PowerShell 5.1 turns any stderr output of aws.exe into a fatal error under "Stop".
# Failures are checked through $LASTEXITCODE instead.
$ErrorActionPreference = "Continue"

$null = aws sts get-caller-identity --region $Region --output text 2>&1
if ($LASTEXITCODE -ne 0) { Write-Host "Not signed in to AWS. Run: aws login --region $Region" -ForegroundColor Red; exit 1 }

$items = [ordered]@{
    "MICROSOFT_APP_ID"        = "Azure portal > Entra ID > App registrations > VIRA > Overview > Application (client) ID"
    "MICROSOFT_APP_TENANT_ID" = "Same page > Directory (tenant) ID"
    "MICROSOFT_APP_PASSWORD"  = "Same app > Certificates & secrets > client secret VALUE (create a new one if nobody has it)"
    "GEMINI_API_KEY"          = "VIRA's .env, or Google AI Studio > API keys"
    "FRESHSERVICE_API_KEY"    = "VIRA's .env, or Freshservice > profile of VIRA's API user > Profile settings > API key"
    "AZURE_SEARCH_API_KEY"    = "Azure portal > vira-sharepoint-search > Settings > Keys (or VIRA's .env)"
    "MSSQL_PASSWORD"          = "The vira_app SQL password you saved"
    "VIRA_WEB_SECRET"         = "Leave empty to generate (signs web sign-in cookies)"
    "VIRA_WEBHOOK_KEY"        = "Freshservice webhook key from VIRA's .env; leave empty to generate if UAT doesn't use the webhooks"
}
$generate = @("VIRA_WEB_SECRET", "VIRA_WEBHOOK_KEY")

function New-RandomValue { [Convert]::ToBase64String((1..48 | ForEach-Object { Get-Random -Maximum 256 }) -as [byte[]]) }
function ConvertFrom-Secure([Security.SecureString]$s) {
    $p = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($p) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p) }
}

# Current values, if the secret already has some.
$current = @{}
$versionCount = aws secretsmanager list-secret-version-ids --region $Region --secret-id $SecretId --query "length(Versions)" --output text 2>&1
if ($LASTEXITCODE -ne 0) { Write-Host "Can't open secret $SecretId in $Region : $versionCount" -ForegroundColor Red; exit 1 }
if ([int]$versionCount -gt 0) {
    $existing = aws secretsmanager get-secret-value --region $Region --secret-id $SecretId --query SecretString --output text 2>$null
    if ($LASTEXITCODE -eq 0 -and $existing -and $existing -ne "None") {
        ($existing | Out-String | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $current[$_.Name] = $_.Value }
    }
    $existing = $null
}

Write-Host "Filling $SecretId ($Region). Typing is hidden. Enter keeps a saved value." -ForegroundColor Cyan
$values = [ordered]@{}
foreach ($key in $items.Keys) {
    $has = $current.ContainsKey($key) -and $current[$key]
    Write-Host ""
    Write-Host "$key" -ForegroundColor Yellow -NoNewline
    if ($has) { Write-Host "  (saved: Enter keeps it)" -ForegroundColor DarkGray } else { Write-Host "" }
    Write-Host "  where: $($items[$key])" -ForegroundColor DarkGray
    $v = ConvertFrom-Secure (Read-Host -AsSecureString "  value")
    if (-not $v) {
        if ($has) { $v = $current[$key]; Write-Host "  kept" -ForegroundColor DarkGray }
        elseif ($generate -contains $key) { $v = New-RandomValue; Write-Host "  generated" -ForegroundColor Green }
        else { Write-Host "  left empty: the task won't work until you set it" -ForegroundColor Red }
    }
    $values[$key] = $v
}

# Keep any extra keys already in the secret.
foreach ($k in $current.Keys) { if (-not $values.Contains($k)) { $values[$k] = $current[$k] } }

$empty = @($items.Keys | Where-Object { -not $values[$_] })

$tmp = Join-Path $env:TEMP ("vira-secret-" + [Guid]::NewGuid().ToString("N") + ".json")
try {
    [IO.File]::WriteAllText($tmp, ($values | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding($false)))
    $version = aws secretsmanager put-secret-value --region $Region --secret-id $SecretId --secret-string "file://$tmp" --query VersionId --output text 2>&1
    $saved = ($LASTEXITCODE -eq 0)
} finally {
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
}
$values = $null; $current = $null
if (-not $saved) { Write-Host "Saving the secret failed: $version" -ForegroundColor Red; exit 1 }

Write-Host ""
Write-Host "Saved (version $version)." -ForegroundColor Green
if ($empty.Count) { Write-Host "Still empty: $($empty -join ', ')" -ForegroundColor Red } else { Write-Host "All $($items.Count) keys have a value." -ForegroundColor Green }
