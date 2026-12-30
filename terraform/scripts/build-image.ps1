<#
.SYNOPSIS
    Builds the VIRA image in AWS CodeBuild (from GitHub) and pushes it to ECR. No Docker needed on this computer.

.EXAMPLE
    .\terraform\scripts\build-image.ps1 -Tag uat-0001
    Builds the default branch (tadesina). Then set image_tag = "uat-0001" in terraform.tfvars and run terraform apply.

.EXAMPLE
    .\terraform\scripts\build-image.ps1 -Tag uat-0002 -Branch main
#>
param(
    [Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')][string]$Tag,
    [string]$Branch,
    [string]$Project = "vira-uat-image",   # Terraform: "<name>-<environment>-image"
    [string]$Region = "eu-west-1"
)

$ErrorActionPreference = "Stop"
$project = $Project
$region = $Region

$startArgs = @("codebuild", "start-build", "--region", $region, "--project-name", $project,
    "--environment-variables-override", "name=IMAGE_TAG,value=$Tag,type=PLAINTEXT",
    "--query", "build.id", "--output", "text")
if ($Branch) { $startArgs += @("--source-version", $Branch) }

$buildId = & aws @startArgs
if ($LASTEXITCODE -ne 0 -or -not $buildId) { throw "Could not start the build." }

$encodedId = [uri]::EscapeDataString($buildId)
Write-Host "Started $buildId" -ForegroundColor Cyan
Write-Host "Console: https://$region.console.aws.amazon.com/codesuite/codebuild/projects/$project/build/$encodedId/log?region=$region"

$lastPhase = ""
while ($true) {
    Start-Sleep -Seconds 15
    $json = aws codebuild batch-get-builds --region $region --ids $buildId --query "builds[0].{status:buildStatus,phase:currentPhase}" --output json
    if ($LASTEXITCODE -ne 0) { throw "Could not read the build status." }
    $build = $json | Out-String | ConvertFrom-Json
    if ($build.phase -ne $lastPhase) { Write-Host ("{0:HH:mm:ss}  {1}" -f (Get-Date), $build.phase); $lastPhase = $build.phase }
    if ($build.status -ne "IN_PROGRESS") { break }
}

if ($build.status -eq "SUCCEEDED") {
    Write-Host "Image built and pushed with tag $Tag" -ForegroundColor Green
    Write-Host "Next: set image_tag = `"$Tag`" in terraform.tfvars, then: terraform -chdir=terraform apply" -ForegroundColor Yellow
} else {
    Write-Host "Build $($build.status). Last lines of the log:" -ForegroundColor Red
    aws logs tail "/codebuild/$project" --region $region --since 1h --format short 2>$null | Select-Object -Last 40
    exit 1
}
