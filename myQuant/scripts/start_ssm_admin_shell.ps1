[CmdletBinding()]
param(
    [string]$InstanceId = "i-0063b5f53f3925bb5",
    [string]$Region = "ap-south-1",
    [string]$Profile = "panther"
)

$ErrorActionPreference = "Stop"

$awsInstallDirs = @(
    "C:\Program Files\Amazon\AWSCLIV2",
    "C:\Program Files\Amazon\SessionManagerPlugin\bin"
)
foreach ($installDir in $awsInstallDirs) {
    if ((Test-Path $installDir) -and (($env:Path -split ";") -notcontains $installDir)) {
        $env:Path = "$installDir;$env:Path"
    }
}

foreach ($command in ("aws", "session-manager-plugin")) {
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        throw "Required command '$command' was not found. See CLOUD_PHASE_2_SESSION_MANAGER.md."
    }
}

$commonArgs = @("--region", $Region, "--no-cli-pager")
if ($Profile) {
    $commonArgs += @("--profile", $Profile)
}

Write-Host "Checking AWS identity..." -ForegroundColor Cyan
& aws sts get-caller-identity @commonArgs --output table
if ($LASTEXITCODE -ne 0) {
    throw "AWS authentication failed. Run 'aws login --profile $Profile --region $Region' and retry."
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
    throw "EC2 instance $InstanceId is not Online in Systems Manager (reported status: '$pingStatus')."
}

Write-Host ""
Write-Host "Starting restricted SSM administrative shell on $InstanceId." -ForegroundColor Green
Write-Host "The remote login is ssm-user. Use sudo only for the required maintenance command." -ForegroundColor Yellow
Write-Host "For the Panther checkout, run commands as ec2-user:" -ForegroundColor Yellow
Write-Host "  sudo -u ec2-user -H bash -lc 'cd ~/pantherCloud/myQuant && docker compose ps'" -ForegroundColor Yellow
Write-Host "Type exit to close only the shell session." -ForegroundColor Yellow
Write-Host ""

& aws ssm start-session @commonArgs `
    --target $InstanceId `
    --document-name "SSM-SessionManagerRunShell"

if ($LASTEXITCODE -ne 0) {
    throw "The SSM administrative shell ended with exit code $LASTEXITCODE."
}
