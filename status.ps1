#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9]{12}$')][string]$ExpectedAccountId,
    [string]$Profile,
    # Must match the approved authorized_az; llm.ps1 passes it from the infrastructure tfvars.
    [ValidatePattern('^eu-north-1[a-z]$')][string]$AuthorizedAz = 'eu-north-1a',
    [switch]$Json
)
# Read-only: never refresh/apply state, attach, detach, or terminate anything.
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $raw = terraform output -json
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read local Terraform outputs' }
    # Outputs keep the old disk ID after the disk leaves the state, so ask the state itself.
    $managed = @(terraform state list)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot list local Terraform state' }
    $outputs = $raw | ConvertFrom-Json
} finally { Pop-Location }
if ($outputs.expected_account_id.value -ne $ExpectedAccountId) { throw 'Expected account differs from Terraform state; no AWS requests made' }
if (-not $Profile) { $Profile = $outputs.aws_profile.value }
$volumeId = $outputs.models_volume_id.value
$instanceId = $outputs.instance_id.value
$hasVolume = $managed -contains 'aws_ebs_volume.models'
$hasInstance = $managed -contains 'aws_instance.llm[0]'
if ($hasVolume -and $volumeId -notmatch '^vol-[a-f0-9]+$') { throw 'No valid managed EBS ID in Terraform outputs' }
if ($instanceId -and $instanceId -notmatch '^i-[a-f0-9]+$') { throw 'Invalid instance ID in Terraform outputs' }
function Invoke-AwsJson([string[]]$Arguments) {
    $cli = @($Arguments) + @('--region','eu-north-1','--output','json','--no-cli-pager')
    if ($Profile) { $cli += @('--profile',$Profile) }
    $raw = aws @cli
    if ($LASTEXITCODE -ne 0) { throw 'AWS read-only query failed' }
    $raw | ConvertFrom-Json
}
# The two controls in main.tf that terminate the instance from outside. A failed query is not a
# missing control, and it must not hide the state of the instance.
function Get-ExternalControl([string]$Id, [string]$Kind) {
    try {
        if ($Kind -eq 'deadline') {
            $name = "sec-ai-eval-deadline-$Id"
            $on = (Invoke-AwsJson @('scheduler','list-schedules','--name-prefix',$name)).Schedules | Where-Object { $_.Name -eq $name -and $_.State -eq 'ENABLED' }
        } else {
            $name = "sec-ai-eval-hung-guest-$Id"
            $on = (Invoke-AwsJson @('cloudwatch','describe-alarms','--alarm-names',$name)).MetricAlarms | Where-Object { $_.AlarmName -eq $name -and $_.ActionsEnabled }
        }
        if ($on) { return 'armed' }
        return 'MISSING'
    } catch { return 'unknown' }
}
# How long this instance has run, roughly what that cost, and when AWS ends it. Information only:
# a failed query leaves its field empty.
function Get-SessionFacts($Instance) {
    $facts = @{ running_minutes = $null; compute_usd_estimate = $null; outside_deadline_utc = $null }
    try {
        $minutes = ([datetime]::UtcNow - ([datetime]$Instance.LaunchTime).ToUniversalTime()).TotalMinutes
        $facts.running_minutes = [int][Math]::Floor($minutes)
        $schedule = Invoke-AwsJson @('scheduler','get-schedule','--name',"sec-ai-eval-deadline-$($Instance.InstanceId)")
        if ($schedule.ScheduleExpression -match '^at\(([0-9T:-]+)\)$') { $facts.outside_deadline_utc = $Matches[1] }
    } catch { }
    try {
        if ($Instance.InstanceLifecycle -eq 'spot') {
            $quotes = (Invoke-AwsJson @('ec2','describe-spot-price-history','--instance-types',$Instance.InstanceType,'--availability-zone',$Instance.Placement.AvailabilityZone,
                '--product-descriptions','Linux/UNIX','--start-time',[datetime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ'))).SpotPriceHistory
            $price = [double]::Parse(@($quotes)[0].SpotPrice, [Globalization.CultureInfo]::InvariantCulture)
            $facts.compute_usd_estimate = [Math]::Round($minutes / 60 * $price, 2)
        }
    } catch { }
    return $facts
}
$identity = Invoke-AwsJson @('sts','get-caller-identity')
if ($identity.Account -ne $ExpectedAccountId) { throw 'AWS account mismatch; no resource queries made' }
$result = [ordered]@{
    status = 'UNKNOWN'
    instance_state = 'not-in-state'
    volume_state = 'unknown'
    attachment_state = 'unknown'
    ssm = 'unknown'
    external_deadline = 'n/a'
    external_health = 'n/a'
    running_minutes = $null
    compute_usd_estimate = $null
    outside_deadline_utc = $null
    detail = ''
}
try {
    if (-not $hasVolume) {
        $result.volume_state = 'not-in-state'
        if ($hasInstance) {
            $result.status = 'RECONCILE_REQUIRED'
            $result.detail = 'Compute is in state without the model disk; inspect before proceeding.'
        } else {
            $result.status = 'NO_STORAGE'
            $result.detail = 'No model disk and no compute in state. The next approved start creates a new disk.'
        }
    } else {
    $volumes = (Invoke-AwsJson @('ec2','describe-volumes','--volume-ids',$volumeId)).Volumes
    if (@($volumes).Count -ne 1 -or $volumes[0].VolumeId -ne $volumeId) { throw 'Volume identity not confirmed' }
    $v = $volumes[0]
    $result.volume_state = $v.State
    if ($v.Encrypted -ne $true -or $v.AvailabilityZone -ne $AuthorizedAz -or
        -not ($v.Tags | Where-Object { $_.Key -eq 'Project' -and $_.Value -eq 'sec-ai-eval-infra' })) {
        $result.status = 'UNSAFE'
        $result.detail = 'Unexpected encryption, AZ, or project tag; do not attach or launch'
    } elseif (-not $instanceId) {
        if ($v.State -eq 'available' -and @($v.Attachments | Where-Object { $_ }).Count -eq 0) {
            $result.status = 'STORAGE_ONLY'
            $result.detail = 'No compute in state; volume is available. Fresh launch requires approval and preflight.'
        } else {
            $result.status = 'RECONCILE_REQUIRED'
            $result.detail = 'No instance in state, but volume is not cleanly available; inspect before proceeding.'
        }
    } else {
        $instances = (Invoke-AwsJson @('ec2','describe-instances','--instance-ids',$instanceId)).Reservations.Instances
        if (@($instances).Count -ne 1 -or $instances[0].InstanceId -ne $instanceId) { throw 'Instance identity not confirmed' }
        $i = $instances[0]
        $result.instance_state = $i.State.Name
        if (-not ($i.Tags | Where-Object { $_.Key -eq 'Project' -and $_.Value -eq 'sec-ai-eval-infra' })) {
            $result.status = 'UNSAFE'
            $result.detail = 'Unexpected EC2 project tag'
        } elseif ($i.State.Name -in @('terminated','shutting-down','stopped','stopping')) {
            $result.status = 'RECONCILE_REQUIRED'
            $result.detail = 'Compute is not running. Set compute_enabled=false; review a reconciliation plan before relaunch.'
        } elseif ($i.State.Name -ne 'running') {
            $result.status = 'WAIT'
            $result.detail = 'Compute is not yet running.'
        } else {
            $result.external_deadline = Get-ExternalControl $instanceId 'deadline'
            $result.external_health = Get-ExternalControl $instanceId 'health'
            $facts = Get-SessionFacts $i
            foreach ($name in $facts.Keys) { $result[$name] = $facts[$name] }
            $attachments = @($v.Attachments | Where-Object { $_ })
            if ($attachments.Count -eq 1) { $result.attachment_state = $attachments[0].State }
            if ($i.Placement.AvailabilityZone -ne $v.AvailabilityZone -or
                $attachments.Count -gt 1 -or
                ($attachments.Count -eq 1 -and $attachments[0].InstanceId -ne $instanceId)) {
                $result.status = 'UNSAFE'
                $result.detail = 'Unexpected volume attachment or AZ; do not force-detach.'
            } elseif ($v.State -ne 'in-use' -or $attachments.Count -ne 1 -or $attachments[0].State -ne 'attached') {
                $result.status = 'WAIT'
                $result.detail = 'Expected attachment is not confirmed.'
            } else {
                $ssm = (Invoke-AwsJson @('ssm','describe-instance-information','--filters',"Key=InstanceIds,Values=$instanceId")).InstanceInformationList
                $result.ssm = ($ssm | Where-Object InstanceId -eq $instanceId | Select-Object -First 1).PingStatus
                if ($result.ssm -eq 'Online') {
                    $result.status = 'SSM_READY'
                    $result.detail = 'EC2, attachment and SSM confirmed. Inference readiness must be tested through tunnel.'
                } else {
                    $result.status = 'WAIT'
                    $result.detail = 'SSM not yet online.'
                }
            }
        }
    }
    }
} catch {
    $result.status = 'UNKNOWN'
    $result.detail = 'Resource status unavailable (missing resource or permissions). Inspect privately; do not relaunch.'
}
if ($Json) { [pscustomobject]$result | ConvertTo-Json -Depth 4 }
else { [pscustomobject]$result | Format-List | Out-Host }
switch ($result.status) {
    'SSM_READY' { exit 0 }
    'STORAGE_ONLY' { exit 0 }
    'NO_STORAGE' { exit 0 }
    'WAIT' { exit 2 }
    default { exit 1 }
}
