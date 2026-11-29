param(
    [Parameter(Mandatory)][string]$Profile,
    [Parameter(Mandatory)][string]$SubnetId,
    [string]$InstanceProfile,
    [string]$InstanceType = 'g7.4xlarge'
)
$ErrorActionPreference = 'Stop'
function Invoke-AwsJson {
    param([string[]]$Arguments)
    $response = aws @Arguments --region eu-north-1 --profile $Profile --output json
    if ($LASTEXITCODE -ne 0) { throw 'AWS preflight command failed' }
    $response | ConvertFrom-Json
}
$identity = Invoke-AwsJson -Arguments @('sts','get-caller-identity')
$spec = Invoke-AwsJson -Arguments @('ec2','describe-instance-types','--instance-types',$InstanceType)
$required = $spec.InstanceTypes[0].VCpuInfo.DefaultVCpus
$quota = Invoke-AwsJson -Arguments @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')
$subnet = Invoke-AwsJson -Arguments @('ec2','describe-subnets','--subnet-ids',$SubnetId)
if ($subnet.Subnets[0].AvailabilityZone -ne 'eu-north-1a') { throw 'Subnet must be in eu-north-1a' }
Write-Host "Required vCPUs: $required; regional quota: $($quota.Quota.Value)"
if ($quota.Quota.Value -lt $required) { throw 'Insufficient regional Spot quota. Request an approved increase before deployment.' }
if ($InstanceProfile) {
    $null = Invoke-AwsJson -Arguments @('iam','get-instance-profile','--instance-profile-name',$InstanceProfile)
} else {
    Write-Warning 'Approved SSM instance profile still required.'
}
Write-Host 'Basic checks passed. Remaining quota usage, capacity, IAM/SCP, network egress and credits still require review.'
