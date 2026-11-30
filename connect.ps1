[CmdletBinding()]
param([string]$Profile)
$ErrorActionPreference = 'Stop'
function Get-StateOutput([string]$Name) {
    $value = terraform "-chdir=$PSScriptRoot" output -raw $Name
    if ($LASTEXITCODE -ne 0) { throw "Cannot read Terraform output: $Name" }
    return [string]$value
}
$id = Get-StateOutput 'instance_id'
if ($id -notmatch '^i-[a-f0-9]+$') { throw 'No running Terraform-managed instance ID' }
$expected = Get-StateOutput 'expected_account_id'
if ($expected -notmatch '^[0-9]{12}$') { throw 'No approved account in Terraform state' }
if (-not $Profile) { $Profile = Get-StateOutput 'aws_profile' }
$authArgs = @('--region','eu-north-1','--no-cli-pager')
if ($Profile) { $authArgs += @('--profile',$Profile) }
$actual = aws sts get-caller-identity @authArgs --query Account --output text
if ($LASTEXITCODE -ne 0 -or $actual -ne $expected) { throw 'AWS account mismatch or identity unavailable; no SSM session opened' }
$awsArgs = @('ssm','start-session','--target',$id,'--document-name','AWS-StartPortForwardingSession','--parameters','portNumber=8080,localPortNumber=8080') + $authArgs
aws @awsArgs
if ($LASTEXITCODE -ne 0) { throw 'SSM session failed or disconnected; check EC2 state and credentials.' }
