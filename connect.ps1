param([string]$Profile)
$ErrorActionPreference = 'Stop'
$id = terraform output -raw instance_id
if ($LASTEXITCODE -ne 0 -or $id -notmatch '^i-[a-f0-9]+$') { throw 'No running Terraform-managed instance ID' }
if (-not $Profile) {
    $Profile = terraform output -raw aws_profile
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read AWS profile from local state' }
}
$awsArgs = @('ssm','start-session','--target',$id,'--document-name','AWS-StartPortForwardingSession','--parameters','portNumber=8080,localPortNumber=8080','--region','eu-north-1')
if ($Profile) { $awsArgs += @('--profile',$Profile) }
aws @awsArgs
if ($LASTEXITCODE -ne 0) { throw 'SSM session failed or disconnected; check EC2 state and credentials.' }
