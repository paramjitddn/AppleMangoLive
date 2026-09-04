[CmdletBinding()]
param(
    [string]$InstanceId = "i-0063b5f53f3925bb5",
    [string]$Region = "ap-south-1",
    [ValidateRange(1, 65535)]
    [int]$RemotePort = 8000,
    [ValidateRange(1, 65535)]
    [int]$LocalPort = 8000,
    [string]$Profile
)

$ErrorActionPreference = "Stop"

# Installers update the machine PATH, but an already-open PowerShell process
# does not receive that update. Add only the two standard AWS install folders
# so this script can be used immediately after installation.
$awsInstallDirs = @(
    "C:\Program Files\Amazon\AWSCLIV2",
    "C:\Program Files\Amazon\SessionManagerPlugin\bin"
)
foreach ($installDir in $awsInstallDirs) {
    if ((Test-Path $installDir) -and (($env:Path -split ";") -notcontains $installDir)) {
        $env:Path = "$installDir;$env:Path"
    }
}

function Require-Command {
    param([Parameter(Mandatory)][string]$Name)

    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command '$Name' was not found. See CLOUD_PHASE_2_SESSION_MANAGER.md."
    }
}

Require-Command "aws"
Require-Command "session-manager-plugin"

$commonArgs = @("--region", $Region, "--no-cli-pager")
if ($Profile) {
    $commonArgs += @("--profile", $Profile)
}

$listener = Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction SilentlyContinue
if ($listener) {
    $owners = ($listener | Select-Object -ExpandProperty OwningProcess -Unique) -join ", "
    throw "Local port $LocalPort is already in use by process ID(s): $owners. Close the existing tunnel or choose -LocalPort 8001 for a parallel SSM test."
}

Write-Host "Checking AWS identity..." -ForegroundColor Cyan
& aws sts get-caller-identity @commonArgs --output table
if ($LASTEXITCODE -ne 0) {
    throw "AWS authentication failed. Sign in/configure the selected AWS CLI profile and retry."
}

$instanceState = (& aws ec2 describe-instances @commonArgs `
    --instance-ids $InstanceId `
    --query "Reservations[0].Instances[0].State.Name" `
    --output text).Trim()
if ($LASTEXITCODE -ne 0 -or $instanceState -ne "running") {
    throw "EC2 instance $InstanceId is not running (reported state: '$instanceState')."
}

$pingStatus = (& aws ssm describe-instance-information @commonArgs `
    --filters "Key=InstanceIds,Values=$InstanceId" `
    --query "InstanceInformationList[0].PingStatus" `
    --output text).Trim()
if ($LASTEXITCODE -ne 0 -or $pingStatus -ne "Online") {
    throw "EC2 instance $InstanceId is not Online in Systems Manager (reported status: '$pingStatus'). Confirm its IAM instance role and SSM Agent."
}

# AWS CLI shorthand avoids Windows PowerShell removing quotes from inline JSON
# before the native aws.exe process receives the argument.
$parameters = "portNumber=$RemotePort,localPortNumber=$LocalPort"

Write-Host ""
Write-Host "Starting SSM port forwarding: 127.0.0.1:$LocalPort -> $InstanceId`:127.0.0.1:$RemotePort" -ForegroundColor Green
Write-Host "Keep this window open. Press Ctrl+C or close the window to end only the tunnel." -ForegroundColor Yellow
Write-Host "Test from another PowerShell window: Invoke-RestMethod http://127.0.0.1:$LocalPort/health" -ForegroundColor Yellow
Write-Host ""

& aws ssm start-session @commonArgs `
    --target $InstanceId `
    --document-name "AWS-StartPortForwardingSession" `
    --parameters $parameters

if ($LASTEXITCODE -ne 0) {
    throw "The SSM port-forwarding session ended with exit code $LASTEXITCODE."
}
