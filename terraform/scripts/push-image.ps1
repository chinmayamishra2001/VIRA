<#
.SYNOPSIS
    Builds the VIRA image from the repository root and pushes it to the ECR repository created by Terraform.

.EXAMPLE
    .\terraform\scripts\push-image.ps1 -Tag uat-0002
    Then set image_tag = "uat-0002" in terraform.tfvars and run `terraform apply` to roll it out.
#>
param(
    [Parameter(Mandatory = $true)][string]$Tag
)

$ErrorActionPreference = "Stop"
$terraformDir = Split-Path -Parent $PSScriptRoot
$repoRoot = Split-Path -Parent $terraformDir

$repoUrl = (terraform -chdir="$terraformDir" output -raw ecr_repository_url)
if (-not $repoUrl) { throw "No ecr_repository_url output. Run Phase 1 of terraform/README.md first." }
$registry = $repoUrl.Split("/")[0]
$region = $registry.Split(".")[3]

Write-Host "Logging in to $registry" -ForegroundColor Cyan
aws ecr get-login-password --region $region | docker login --username AWS --password-stdin $registry
if ($LASTEXITCODE -ne 0) { throw "ECR login failed." }

$commit = (git -C "$repoRoot" rev-parse --short HEAD)
Write-Host "Building ${repoUrl}:$Tag from commit $commit" -ForegroundColor Cyan
docker build --platform linux/amd64 --label "org.opencontainers.image.revision=$commit" -t "${repoUrl}:$Tag" "$repoRoot"
if ($LASTEXITCODE -ne 0) { throw "docker build failed." }

docker push "${repoUrl}:$Tag"
if ($LASTEXITCODE -ne 0) { throw "docker push failed (tags are immutable: use a new tag for every build)." }

Write-Host "Pushed ${repoUrl}:$Tag" -ForegroundColor Green
Write-Host "Next: set image_tag = `"$Tag`" in terraform.tfvars, then: terraform -chdir=terraform apply" -ForegroundColor Yellow
