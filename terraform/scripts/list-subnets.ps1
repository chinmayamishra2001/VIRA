<#
.SYNOPSIS
    Lists the subnets of a VPC with their CIDR, subnet mask, AZ and whether they are public (internet gateway),
    private (NAT gateway) or isolated, then prints the public_subnet_ids / private_subnet_ids lines for terraform.tfvars.

.EXAMPLE
    .\terraform\scripts\list-subnets.ps1 -VpcId vpc-0123456789abcdef0 -Region eu-west-1
#>
param(
    [Parameter(Mandatory = $true)][string]$VpcId,
    [string]$Region
)

$ErrorActionPreference = "Stop"
$regionArgs = @()
if ($Region) { $regionArgs = @("--region", $Region) }

$subnetJson = aws ec2 describe-subnets --filters "Name=vpc-id,Values=$VpcId" @regionArgs --output json
if ($LASTEXITCODE -ne 0) { throw "describe-subnets failed (check AWS sign-in, region and VPC ID)." }
$routeJson = aws ec2 describe-route-tables --filters "Name=vpc-id,Values=$VpcId" @regionArgs --output json
if ($LASTEXITCODE -ne 0) { throw "describe-route-tables failed." }

$subnets = ($subnetJson | Out-String | ConvertFrom-Json).Subnets
$routeTables = ($routeJson | Out-String | ConvertFrom-Json).RouteTables
if (-not $subnets) { throw "No subnets found in $VpcId." }

# Subnets without an explicit association use the VPC's main route table.
$mainTable = $routeTables | Where-Object { $_.Associations | Where-Object { $_.Main } } | Select-Object -First 1

function Get-SubnetMask([int]$prefix) {
    $bits = ("1" * $prefix).PadRight(32, "0")
    (0..3 | ForEach-Object { [Convert]::ToInt32($bits.Substring($_ * 8, 8), 2) }) -join "."
}

function Get-SubnetType($table) {
    $default = $table.Routes | Where-Object { $_.DestinationCidrBlock -eq "0.0.0.0/0" -and $_.State -eq "active" }
    if ($default | Where-Object { $_.GatewayId -like "igw-*" }) { return "Public (IGW)" }
    if ($default | Where-Object { $_.NatGatewayId }) { return "Private (NAT)" }
    if ($default | Where-Object { $_.TransitGatewayId }) { return "Private (TGW)" }
    if ($default | Where-Object { $_.NetworkInterfaceId -or $_.InstanceId }) { return "Private (NAT instance/appliance)" }
    return "Isolated (no internet)"
}

$rows = foreach ($s in $subnets) {
    $table = $routeTables | Where-Object { $_.Associations.SubnetId -contains $s.SubnetId } | Select-Object -First 1
    if (-not $table) { $table = $mainTable }
    $prefix = [int]($s.CidrBlock.Split("/")[1])
    [pscustomobject]@{
        Name       = ($s.Tags | Where-Object { $_.Key -eq "Name" } | Select-Object -First 1).Value
        SubnetId   = $s.SubnetId
        AZ         = $s.AvailabilityZone
        CIDR       = $s.CidrBlock
        Mask       = Get-SubnetMask $prefix
        TotalIPs   = [math]::Pow(2, 32 - $prefix)
        FreeIPs    = $s.AvailableIpAddressCount
        Type       = Get-SubnetType $table
        RouteTable = $table.RouteTableId
    }
}

$rows | Sort-Object Type, AZ | Format-Table -AutoSize

$public = @($rows | Where-Object { $_.Type -eq "Public (IGW)" } | Sort-Object AZ)
$private = @($rows | Where-Object { $_.Type -like "Private*" } | Sort-Object AZ)

Write-Host "For terraform.tfvars (pick subnets in at least two different AZs):" -ForegroundColor Cyan
Write-Host ("public_subnet_ids  = [" + (($public | ForEach-Object { '"' + $_.SubnetId + '"' }) -join ", ") + "]")
Write-Host ("private_subnet_ids = [" + (($private | ForEach-Object { '"' + $_.SubnetId + '"' }) -join ", ") + "]")

if (($public.AZ | Select-Object -Unique).Count -lt 2) { Write-Warning "Fewer than two AZs with public subnets: the load balancer needs two." }
if (($private.AZ | Select-Object -Unique).Count -lt 2) { Write-Warning "Fewer than two AZs with private (NAT) subnets." }
if (-not $private) { Write-Warning "No private subnet routes to the internet through NAT: VIRA can't reach Graph, Gemini or Freshservice from there." }
