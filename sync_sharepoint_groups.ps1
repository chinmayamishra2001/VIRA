param(
    [string[]]$Sites = @(
        "https://bqubeglobal.sharepoint.com/sites/PMO",
        "https://bqubeglobal.sharepoint.com/sites/Test",
        "https://bqubeglobal.sharepoint.com/sites/drilling",
        "https://bqubeglobal.sharepoint.com/sites/cs",
        "https://bqubeglobal.sharepoint.com/sites/bogel"
    ),
    [string]$OutFile = (Join-Path $PSScriptRoot "sharepoint_group_map.json")
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$tenant = "196e20ca-f848-4dbc-b812-0125cda86494"
$client = "b6e299a3-8c1a-4e4f-86ea-2959788a9b15"
$resource = "https://bqubeglobal.sharepoint.com"

function ConvertTo-B64Url([byte[]]$Bytes) {
    [Convert]::ToBase64String($Bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function Get-SharePointToken {
    $cert = Get-ChildItem Cert:\CurrentUser\My |
        Where-Object { $_.Subject -eq "CN=VIRA-SharePoint" -and $_.NotAfter -gt (Get-Date) } |
        Sort-Object NotAfter -Descending | Select-Object -First 1
    if (-not $cert) { throw "Valid VIRA-SharePoint certificate not found for this Windows user" }

    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $aud = "https://login.microsoftonline.com/$tenant/oauth2/v2.0/token"
    $header = @{ alg = "RS256"; typ = "JWT"; x5t = (ConvertTo-B64Url $cert.GetCertHash()) } | ConvertTo-Json -Compress
    $claims = @{ aud = $aud; iss = $client; sub = $client; jti = [guid]::NewGuid().ToString(); nbf = $now; exp = $now + 600 } | ConvertTo-Json -Compress
    $unsigned = (ConvertTo-B64Url ([Text.Encoding]::UTF8.GetBytes($header))) + "." + (ConvertTo-B64Url ([Text.Encoding]::UTF8.GetBytes($claims)))
    $rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
    $signature = $rsa.SignData([Text.Encoding]::UTF8.GetBytes($unsigned),
        [System.Security.Cryptography.HashAlgorithmName]::SHA256,
        [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)

    (Invoke-RestMethod -Method Post -Uri $aud -Body @{
        client_id             = $client
        scope                 = "$resource/.default"
        grant_type            = "client_credentials"
        client_assertion_type = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        client_assertion      = "$unsigned." + (ConvertTo-B64Url $signature)
    }).access_token
}

try {
    $headers = @{ Authorization = "Bearer $(Get-SharePointToken)"; Accept = "application/json;odata=nometadata" }
    $groups = @{}

    $skipped = 0
    foreach ($site in $Sites) {
        $siteKey = $site.TrimEnd('/').ToLowerInvariant()
        try {
            $list = (Invoke-RestMethod -Headers $headers -Uri "$site/_api/web/sitegroups?`$select=Id,Title&`$top=5000").value
        } catch {
            Write-Output "SKIPPED site ${site}: $($_.Exception.Message)"
            $skipped++
            continue
        }
        $read = 0
        foreach ($g in @($list | Where-Object { $_.Title -notlike "Limited Access*" -and $_.Title -notlike "SharingLinks.*" })) {
            try {
                $users = (Invoke-RestMethod -Headers $headers -Uri "$site/_api/web/sitegroups($($g.Id))/users?`$select=LoginName&`$top=5000").value
                $groups["spg:${siteKey}:$($g.Id)"] = @(@($users) | ForEach-Object { $_.LoginName })
                $read++
            } catch {
                Write-Output "SKIPPED group $($g.Id) '$($g.Title)' on ${site}: $($_.Exception.Message)"
                $skipped++
            }
        }
        Write-Output "$site : $read groups read"
    }
    if ($groups.Count -eq 0) { throw "No site groups could be read" }

    $json = @{ generated_at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); groups = $groups } | ConvertTo-Json -Depth 4
    $tmp = "$OutFile.tmp"
    [IO.File]::WriteAllText($tmp, $json, (New-Object Text.UTF8Encoding($false)))
    Move-Item -Path $tmp -Destination $OutFile -Force
    Write-Output "OK: $($groups.Count) site groups written to $OutFile ($skipped skipped)"
} catch {
    Write-Output "FAILED, keeping the previous file: $($_.Exception.Message)"
    exit 1
}
