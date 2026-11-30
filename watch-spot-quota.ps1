#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Profile,
    [string]$Region = 'eu-north-1',
    [ValidatePattern('^(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.]')][string]$InstanceType = 'g7.4xlarge',
    [string]$AvailabilityZone = 'eu-north-1a',
    [ValidateRange(1,10000)][int]$TargetVcpu = 16,
    [ValidateRange(1,1440)][int]$IntervalMinutes = 15,
    [string]$RequestId,
    [switch]$Watch
)
$ErrorActionPreference = 'Stop'
function Invoke-AwsJson {
    param([string[]]$Arguments)
    $response = aws @Arguments --profile $Profile --region $Region --output json --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'AWS CLI query failed; check session and permissions.' }
    $response | ConvertFrom-Json
}
do {
    $q = Invoke-AwsJson -Arguments @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')
    $value = [double]$q.Quota.Value
    $status = 'not queried'
    if ($RequestId) {
        $r = Invoke-AwsJson -Arguments @('service-quotas','get-requested-service-quota-change','--request-id',$RequestId)
        $status = $r.RequestedQuota.Status
    }
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Write-Host "[$stamp] Regional quota: $value vCPU; target: $TargetVcpu; request: $status"
    if ($value -ge $TargetVcpu) {
        Write-Host 'Total quota threshold reached. Verify remaining quota, policy and actual capacity before deployment.' -ForegroundColor Green
        break
    }
    if ($status -in @('DENIED','NOT_APPROVED','CASE_CLOSED','INVALID_REQUEST')) {
        Write-Warning 'Request ended without reaching the quota threshold. Review in the AWS console.'
        break
    }
    if ($Watch) { Start-Sleep -Seconds ($IntervalMinutes * 60) }
} while ($Watch)
try {
    $now = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $spot = Invoke-AwsJson -Arguments @('ec2','describe-spot-price-history','--instance-types',$InstanceType,'--availability-zone',$AvailabilityZone,'--product-descriptions','Linux/UNIX','--start-time',$now)
    $spot.SpotPriceHistory | Select-Object InstanceType,AvailabilityZone,SpotPrice,Timestamp | Format-Table -AutoSize
    Write-Host 'Spot price is not a capacity guarantee. No launch, quota request or reservation was made.'
} catch {
    Write-Warning "Spot price check failed: $_"
}
