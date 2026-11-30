[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Profile,
    [Parameter(Mandatory)][ValidatePattern('^[0-9]{12}$')][string]$ExpectedAccountId,
    [Parameter(Mandatory)][ValidatePattern('^subnet-[a-f0-9]{8,17}$')][string]$SubnetId,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_+=,.@-]{1,128}$')][string]$InstanceProfile,
    [Parameter(Mandatory)][ValidatePattern('^ami-[a-f0-9]{8,17}$')][string]$AmiId,
    [Parameter(Mandatory)][ValidatePattern('^https://huggingface\.co/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/resolve/[a-fA-F0-9]{40}/[A-Za-z0-9._-]+[.]gguf$')][string]$ModelUrl,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ModelSha256,
    [Parameter(Mandatory)][ValidatePattern('^ghcr\.io/ggml-org/llama\.cpp@sha256:[a-f0-9]{64}$')][string]$Image,
    [ValidatePattern('^(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.]')][string]$InstanceType = 'g7.4xlarge',
    [Parameter(Mandatory)][ValidateRange(1,1099511627776)][long]$ModelSizeBytes,
    [Parameter(Mandatory)][ValidateRange(1,1048576)][int]$MinHostRamMib,
    [Parameter(Mandatory)][ValidateRange(1,1048576)][int]$MinGpuVramMib,
    [ValidateRange(40,1024)][int]$ModelsDiskGiB = 200,
    [ValidateRange(0.001,200)][double]$SpotMaxPrice = 0.60,
    [ValidateRange(1,24)][int]$MaxRuntimeHours = 8,
    [ValidateRange(0.001,200)][double]$SessionComputeCapUsd = 5,
    [ValidatePattern('^eu-north-1[a-z]
    [switch]$AcknowledgeUnverifiedChecks,
    [string]$ReportPath
)
$ErrorActionPreference = 'Stop'
if ($ExpectedAccountId -eq '000000000000' -or $InstanceProfile -eq 'REPLACE' -or $ModelUrl.Length -gt 512 -or $ModelUrl -match '(^|/)[.]{1,2}(/|$)') { throw 'Placeholder or unsupported configuration input' }
$checks = [System.Collections.Generic.List[object]]::new()
function Add-Check([string]$Name,[string]$Status,[string]$Detail) {
    $checks.Add([pscustomobject]@{name=$Name; status=$Status; detail=$Detail})
}
function Invoke-AwsJson([string[]]$Arguments) {
    $response = aws @Arguments --region eu-north-1 --profile $Profile --output json --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'AWS CLI request failed' }
    $response | ConvertFrom-Json
}
# Classify AWS CLI dry-run output without echoing it (it can contain an encoded authorization message).
function Get-DryRunVerdict([string]$Output) {
    if ($Output -match 'DryRunOperation') {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'RunInstances dry run allowed (IAM, PassRole, SCP); capacity not evaluated' }
    }
    if ($Output -match 'UnauthorizedOperation' -and $Output -match 'service control policy') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by an organization SCP; decode with aws sts decode-authorization-message and contact the org administrator' }
    }
    if ($Output -match 'UnauthorizedOperation') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by IAM (RunInstances or iam:PassRole); decode with aws sts decode-authorization-message' }
    }
    return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = 'Dry run returned an unexpected response; inspect privately' }
}
# Select the newest observed price for each pool; do not treat an offering as capacity.
function Get-SpotPriceVerdict($History, [string]$Type, [string]$Az, [decimal]$Limit) {
    $row = $History | Where-Object { $_.InstanceType -eq $Type -and $_.AvailabilityZone -eq $Az } |
        Sort-Object { [datetimeoffset]$_.Timestamp } -Descending | Select-Object -First 1
    $price = [decimal]0
    if (-not $row -or -not [decimal]::TryParse([string]$row.SpotPrice, [Globalization.NumberStyles]::Number, [Globalization.CultureInfo]::InvariantCulture, [ref]$price) -or $price -le 0) {
        return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = "No valid Spot quote for $Type in $Az" }
    }
    $status = if ($price -gt $Limit) { 'FAIL' } else { 'PASS' }
    $detail = "$Type in ${Az}: USD $($price.ToString([Globalization.CultureInfo]::InvariantCulture))/h; max USD $($Limit.ToString([Globalization.CultureInfo]::InvariantCulture))/h; capacity not verified"
    return [pscustomobject]@{ Status = $status; Detail = $detail; Price = $price }
}
function Get-ProfileVerdict($Attached, $Inline) {
    $arns = @($Attached | ForEach-Object { $_.PolicyArn })
    if ($arns.Count -eq 1 -and $arns[0] -eq 'arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore' -and @($Inline | Where-Object { $_ }).Count -eq 0) {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'Only AWS-managed AmazonSSMManagedInstanceCore attached; no inline policies' }
    }
    return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Dedicated SSM-only instance profile required; generic acknowledgement cannot override' }
}
function Get-VolumeVerdict($Volume, [string]$Az) {
    if (-not $Volume -or $Volume.AvailabilityZone -ne $Az -or $Volume.State -ne 'available' -or -not $Volume.Encrypted) {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Retained model EBS must be encrypted, available and in the selected AZ; no automatic migration' }
    }
    return [pscustomobject]@{ Status = 'PASS'; Detail = 'Retained encrypted model volume available in selected AZ' }
}
function Test-Check([string]$Name,[scriptblock]$Test) {
    try { & $Test } catch { Add-Check $Name UNKNOWN 'Check could not be completed; inspect permissions and connectivity privately.' }
}
foreach ($tool in @('aws','terraform','session-manager-plugin')) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) { Add-Check "tool:$tool" PASS 'Available' }
    else { Add-Check "tool:$tool" FAIL 'Required local tool not found' }
}
try {
    $identity = Invoke-AwsJson @('sts','get-caller-identity')
    if ($identity.Account -eq $ExpectedAccountId) { Add-Check account PASS 'Approved account matches' }
    else { Add-Check account FAIL 'AWS account mismatch' }
} catch { Add-Check account FAIL 'AWS identity could not be verified' }
# No resource queries in an unapproved or unidentified account.
if (($checks | Where-Object name -eq 'account').status -eq 'PASS') {
    Test-Check instance {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $gpus = @($spec.GpuInfo.Gpus | Where-Object { $_ })
        if ($spec.ProcessorInfo.SupportedArchitectures -contains 'x86_64' -and $gpus.Count -eq 1 -and $gpus[0].Count -eq 1 -and $gpus[0].Manufacturer -eq 'NVIDIA') {
            Add-Check instance PASS 'Single NVIDIA GPU x86_64 instance type'
            if ($spec.MemoryInfo.SizeInMiB -ge $MinHostRamMib -and $gpus[0].MemoryInfo.SizeInMiB -ge $MinGpuVramMib) {
                Add-Check memory PASS 'Nominal hardware meets reviewed thresholds; guest checks actual available memory'
            } else { Add-Check memory FAIL 'Nominal RAM/VRAM below reviewed sizing thresholds' }
        } else { Add-Check instance FAIL 'Unsupported GPU count, manufacturer or architecture' }
    }
    Test-Check offering {
        $offering = Invoke-AwsJson @('ec2','describe-instance-type-offerings','--location-type','availability-zone','--filters',"Name=location,Values=$AuthorizedAz","Name=instance-type,Values=$InstanceType")
        if ($offering.InstanceTypeOfferings.Count -gt 0) { Add-Check offering PASS 'Instance offered in AZ; capacity not guaranteed' }
        else { Add-Check offering FAIL 'Instance type not offered in selected AZ' }
    }
    Test-Check quota {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $quota = (Invoke-AwsJson @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')).Quota
        $required = [double]$spec.VCpuInfo.DefaultVCpus
        if ([double]$quota.Value -lt $required) { Add-Check quota FAIL 'Total regional Spot quota too low'; return }
        Add-Check quota PASS 'Total regional quota sufficient'
        $m = $quota.UsageMetric
        if (-not $m.MetricNamespace -or -not $m.MetricDimensions) { Add-Check quota_remaining UNKNOWN 'Usage metric unavailable'; return }
        $dimensions = @($m.MetricDimensions.PSObject.Properties | ForEach-Object { "Name=$($_.Name),Value=$($_.Value)" })
        $end = (Get-Date).ToUniversalTime()
        try {
            $usage = Invoke-AwsJson (@('cloudwatch','get-metric-statistics','--namespace',$m.MetricNamespace,'--metric-name',$m.MetricName,'--dimensions') + $dimensions + @('--start-time',$end.AddMinutes(-15).ToString('o'),'--end-time',$end.ToString('o'),'--period','300','--statistics','Maximum'))
            $latest = $usage.Datapoints | Sort-Object Timestamp -Descending | Select-Object -First 1
            if (-not $latest -or ([datetime]$latest.Timestamp).ToUniversalTime() -lt $end.AddMinutes(-10)) { Add-Check quota_remaining UNKNOWN 'No recent usage datapoint' }
            elseif ([double]$quota.Value - [double]$latest.Maximum -lt $required) { Add-Check quota_remaining FAIL 'Insufficient remaining Spot quota' }
            else { Add-Check quota_remaining PASS 'Recent usage leaves estimated quota; concurrent requests may change it' }
        } catch { Add-Check quota_remaining UNKNOWN 'Usage metric query failed' }
    }
    Test-Check subnet {
        $subnet = (Invoke-AwsJson @('ec2','describe-subnets','--subnet-ids',$SubnetId)).Subnets[0]
        if ($subnet.AvailabilityZone -ne $AuthorizedAz -or $subnet.State -ne 'available') { Add-Check subnet FAIL 'Subnet AZ or state invalid'; return }
        if ($subnet.AvailableIpAddressCount -lt 1) { Add-Check subnet FAIL 'No available IPv4 address'; return }
        Add-Check subnet PASS 'Subnet available in expected AZ'
        try {
            $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=association.subnet-id,Values=$SubnetId")).RouteTables
            if (-not $tables) { $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=vpc-id,Values=$($subnet.VpcId)",'Name=association.main,Values=true')).RouteTables }
            $route = $tables.Routes | Where-Object { $_.DestinationCidrBlock -eq '0.0.0.0/0' -and $_.State -eq 'active' } | Select-Object -First 1
            if (-not $route) { Add-Check egress UNKNOWN 'No active default IPv4 route; verify approved proxy or private connectivity' }
            elseif ($route.GatewayId -like 'igw-*' -and -not $AssociatePublicIp) { Add-Check egress FAIL 'IGW-only route requires an approved public IP or alternate egress' }
            else { Add-Check egress UNKNOWN 'Default route exists; verify actual DNS, NACL, firewall, SSM and package egress' }
        } catch { Add-Check egress UNKNOWN 'Route inspection failed' }
    }
    Test-Check spot_price {
        $types = @($InstanceType, 'g6e.xlarge', 'g6e.2xlarge' | Select-Object -Unique)
        $now = [datetime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        $history = (Invoke-AwsJson (@('ec2','describe-spot-price-history','--instance-types') + $types + @('--product-descriptions','Linux/UNIX','--start-time',$now))).SpotPriceHistory
        $result = Get-SpotPriceVerdict $history $InstanceType $AuthorizedAz ([decimal]$SpotMaxPrice)
        Add-Check spot_price $result.Status $result.Detail
        # Alternatives are informational only, not vetted for memory, quota, AZ authorization or capacity.
        $history | Group-Object InstanceType,AvailabilityZone | ForEach-Object {
            $row = $_.Group | Sort-Object { [datetimeoffset]$_.Timestamp } -Descending | Select-Object -First 1
            if ($row) { Write-Host "  Spot quote (informational): $($row.InstanceType) $($row.AvailabilityZone) USD $($row.SpotPrice)/h" }
        }
    }
    if ($RetainedVolumeId) {
        Test-Check retained_volume {
            $volume = (Invoke-AwsJson @('ec2','describe-volumes','--volume-ids',$RetainedVolumeId)).Volumes[0]
            $result = Get-VolumeVerdict $volume $AuthorizedAz
            Add-Check retained_volume $result.Status $result.Detail
        }
    }
    Test-Check ami {
        $ami = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0]
        if ($ami.State -eq 'available' -and $ami.Architecture -eq 'x86_64' -and $ami.RootDeviceType -eq 'ebs') { Add-Check ami PASS 'AMI available; verify publisher and NVIDIA driver separately' }
        else { Add-Check ami FAIL 'AMI missing or incompatible' }
    }
    Test-Check profile {
        $p = (Invoke-AwsJson @('iam','get-instance-profile','--instance-profile-name',$InstanceProfile)).InstanceProfile
        if ($p.Roles.Count -eq 1) { Add-Check profile PASS 'Instance profile has one role' }
        else { Add-Check profile FAIL 'Instance profile missing required role'; return }
        # The guest only needs SSM managed-instance access. Extra data-plane policies are
        # reachable by any host process via IMDS and widen the blast radius of a compromise.
        $role = $p.Roles[0].RoleName
        $attached = (Invoke-AwsJson @('iam','list-attached-role-policies','--role-name',$role)).AttachedPolicies
        $inline = (Invoke-AwsJson @('iam','list-role-policies','--role-name',$role)).PolicyNames
        $result = Get-ProfileVerdict $attached $inline
        Add-Check profile_least_privilege $result.Status $result.Detail
    }
    Test-Check launch_dry_run {
        # RunInstances --dry-run evaluates IAM, iam:PassRole and organization SCPs (including
        # market-type conditions) for the planned launch shape without creating anything.
        # IAM policy simulation does not see SCPs; a real apply would otherwise fail only after
        # storage was created. Capacity and quota are not evaluated by a dry run.
        $rootDevice = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0].RootDeviceName
        if ($rootDevice -notmatch '^/dev/[a-z0-9]+$') { Add-Check launch_dry_run UNKNOWN 'AMI root device name unavailable'; return }
        $tags = 'Tags=[{Key=Name,Value=sec-ai-eval-spot},{Key=Project,Value=sec-ai-eval-infra},{Key=ManagedBy,Value=Terraform}]'
        $dry = @('ec2','run-instances','--dry-run','--count','1','--image-id',$AmiId,'--instance-type',$InstanceType,
            '--subnet-id',$SubnetId,'--iam-instance-profile',"Name=$InstanceProfile",
            '--instance-initiated-shutdown-behavior','terminate',
            '--metadata-options','HttpTokens=required,HttpPutResponseHopLimit=1,HttpEndpoint=enabled',
            '--instance-market-options',("MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate,MaxPrice=" + $SpotMaxPrice.ToString([Globalization.CultureInfo]::InvariantCulture) + "}"),
            '--block-device-mappings',"DeviceName=$rootDevice,Ebs={VolumeSize=80,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}",
            '--tag-specifications',"ResourceType=instance,$tags","ResourceType=volume,$tags",
            $(if ($AssociatePublicIp) { '--associate-public-ip-address' } else { '--no-associate-public-ip-address' }),
            '--region','eu-north-1','--profile',$Profile,'--no-cli-pager')
        if ($SecurityGroupId) { $dry += @('--security-group-ids',$SecurityGroupId) }
        else { Add-Check dry_run_security_group UNKNOWN 'No retained security group ID supplied; dry run uses AWS default group, not exact planned SG' }
        $PSNativeCommandUseErrorActionPreference = $false
        $raw = (aws @dry 2>&1 | Out-String)
        $result = Get-DryRunVerdict $raw
        Add-Check launch_dry_run $result.Status $result.Detail
    }
    Add-Check iam_permissions UNKNOWN 'Verify EC2 trust, SSM-only permissions, SSM session and operator termination rights with AWS administrator'
    Add-Check capacity UNKNOWN 'Spot availability and billing credits cannot be guaranteed by preflight'
}
# Do not mistake a syntactically valid digest for a verified manifest.
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Test-Check container {
        docker manifest inspect $Image 1>$null
        if ($LASTEXITCODE -eq 0) { Add-Check container PASS 'Pinned container manifest reachable; GPU compatibility not proven' }
        else { Add-Check container UNKNOWN 'Could not retrieve pinned container manifest' }
    }
} else { Add-Check container UNKNOWN 'Docker unavailable locally; verify container digest separately' }
Test-Check model {
    $r = Invoke-WebRequest -Method Head -Uri $ModelUrl -TimeoutSec 30 -MaximumRedirection 5
    $length = [long]($r.Headers['Content-Length'] | Select-Object -First 1)
    if ($length -le 0) { Add-Check model UNKNOWN 'Model length unavailable' }
    elseif ($length -ne $ModelSizeBytes) { Add-Check model FAIL 'Reported model length differs from trusted manifest' }
    else { Add-Check model PASS 'Pinned URL reachable and exact reported size matches; checksum verified during bootstrap' }
}
if ($ModelSizeBytes + 4GB -gt $ModelsDiskGiB * 1GB) { Add-Check disk FAIL 'Model plus reserve exceeds nominal EBS capacity' }
else { Add-Check disk PASS 'Nominal disk size sufficient; actual free space checked in guest' }
if ($SpotMaxPrice * $MaxRuntimeHours -gt $SessionComputeCapUsd) { Add-Check cost FAIL 'Session compute allowance exceeded' }
else { Add-Check cost PASS 'Estimated maximum session compute cost within allowance; other AWS costs excluded' }
$checks | Format-Table -AutoSize | Out-Host
if ($ReportPath) {
    $checks | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReportPath -Encoding utf8
}
if ($checks.status -contains 'FAIL') { exit 1 }
$mandatory = @('account','instance','memory','offering','quota','subnet','ami','profile','profile_least_privilege','spot_price','launch_dry_run')
if ($RetainedVolumeId) { $mandatory += 'retained_volume' }
foreach ($name in $mandatory) {
    if (-not ($checks | Where-Object { $_.name -eq $name -and $_.status -eq 'PASS' })) {
        Write-Warning "Mandatory check did not pass: $name"
        exit 1
    }
}
if ($checks.status -contains 'UNKNOWN' -and -not $AcknowledgeUnverifiedChecks) {
    Write-Warning 'Review UNKNOWN checks before using -AcknowledgeUnverifiedChecks.'
    exit 2
}
exit 0
)][string]$AuthorizedAz = 'eu-north-1a',
    [ValidatePattern('^sg-[a-f0-9]{8,17}
    [switch]$AcknowledgeUnverifiedChecks,
    [string]$ReportPath
)
$ErrorActionPreference = 'Stop'
if ($ExpectedAccountId -eq '000000000000' -or $InstanceProfile -eq 'REPLACE' -or $ModelUrl.Length -gt 512 -or $ModelUrl -match '(^|/)[.]{1,2}(/|$)') { throw 'Placeholder or unsupported configuration input' }
$checks = [System.Collections.Generic.List[object]]::new()
function Add-Check([string]$Name,[string]$Status,[string]$Detail) {
    $checks.Add([pscustomobject]@{name=$Name; status=$Status; detail=$Detail})
}
function Invoke-AwsJson([string[]]$Arguments) {
    $response = aws @Arguments --region eu-north-1 --profile $Profile --output json --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'AWS CLI request failed' }
    $response | ConvertFrom-Json
}
# Classify AWS CLI dry-run output without echoing it (it can contain an encoded authorization message).
function Get-DryRunVerdict([string]$Output) {
    if ($Output -match 'DryRunOperation') {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'RunInstances dry run allowed (IAM, PassRole, SCP); capacity not evaluated' }
    }
    if ($Output -match 'UnauthorizedOperation' -and $Output -match 'service control policy') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by an organization SCP; decode with aws sts decode-authorization-message and contact the org administrator' }
    }
    if ($Output -match 'UnauthorizedOperation') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by IAM (RunInstances or iam:PassRole); decode with aws sts decode-authorization-message' }
    }
    return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = 'Dry run returned an unexpected response; inspect privately' }
}
function Test-Check([string]$Name,[scriptblock]$Test) {
    try { & $Test } catch { Add-Check $Name UNKNOWN 'Check could not be completed; inspect permissions and connectivity privately.' }
}
foreach ($tool in @('aws','terraform','session-manager-plugin')) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) { Add-Check "tool:$tool" PASS 'Available' }
    else { Add-Check "tool:$tool" FAIL 'Required local tool not found' }
}
try {
    $identity = Invoke-AwsJson @('sts','get-caller-identity')
    if ($identity.Account -eq $ExpectedAccountId) { Add-Check account PASS 'Approved account matches' }
    else { Add-Check account FAIL 'AWS account mismatch' }
} catch { Add-Check account FAIL 'AWS identity could not be verified' }
# No resource queries in an unapproved or unidentified account.
if (($checks | Where-Object name -eq 'account').status -eq 'PASS') {
    Test-Check instance {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $gpus = @($spec.GpuInfo.Gpus | Where-Object { $_ })
        if ($spec.ProcessorInfo.SupportedArchitectures -contains 'x86_64' -and $gpus.Count -eq 1 -and $gpus[0].Count -eq 1 -and $gpus[0].Manufacturer -eq 'NVIDIA') {
            Add-Check instance PASS 'Single NVIDIA GPU x86_64 instance type'
            if ($spec.MemoryInfo.SizeInMiB -ge $MinHostRamMib -and $gpus[0].MemoryInfo.SizeInMiB -ge $MinGpuVramMib) {
                Add-Check memory PASS 'Nominal hardware meets reviewed thresholds; guest checks actual available memory'
            } else { Add-Check memory FAIL 'Nominal RAM/VRAM below reviewed sizing thresholds' }
        } else { Add-Check instance FAIL 'Unsupported GPU count, manufacturer or architecture' }
    }
    Test-Check offering {
        $offering = Invoke-AwsJson @('ec2','describe-instance-type-offerings','--location-type','availability-zone','--filters',"Name=location,Values=eu-north-1a","Name=instance-type,Values=$InstanceType")
        if ($offering.InstanceTypeOfferings.Count -gt 0) { Add-Check offering PASS 'Instance offered in AZ; capacity not guaranteed' }
        else { Add-Check offering FAIL 'Instance type not offered in selected AZ' }
    }
    Test-Check quota {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $quota = (Invoke-AwsJson @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')).Quota
        $required = [double]$spec.VCpuInfo.DefaultVCpus
        if ([double]$quota.Value -lt $required) { Add-Check quota FAIL 'Total regional Spot quota too low'; return }
        Add-Check quota PASS 'Total regional quota sufficient'
        $m = $quota.UsageMetric
        if (-not $m.MetricNamespace -or -not $m.MetricDimensions) { Add-Check quota_remaining UNKNOWN 'Usage metric unavailable'; return }
        $dimensions = @($m.MetricDimensions.PSObject.Properties | ForEach-Object { "Name=$($_.Name),Value=$($_.Value)" })
        $end = (Get-Date).ToUniversalTime()
        try {
            $usage = Invoke-AwsJson (@('cloudwatch','get-metric-statistics','--namespace',$m.MetricNamespace,'--metric-name',$m.MetricName,'--dimensions') + $dimensions + @('--start-time',$end.AddMinutes(-15).ToString('o'),'--end-time',$end.ToString('o'),'--period','300','--statistics','Maximum'))
            $latest = $usage.Datapoints | Sort-Object Timestamp -Descending | Select-Object -First 1
            if (-not $latest -or ([datetime]$latest.Timestamp).ToUniversalTime() -lt $end.AddMinutes(-10)) { Add-Check quota_remaining UNKNOWN 'No recent usage datapoint' }
            elseif ([double]$quota.Value - [double]$latest.Maximum -lt $required) { Add-Check quota_remaining FAIL 'Insufficient remaining Spot quota' }
            else { Add-Check quota_remaining PASS 'Recent usage leaves estimated quota; concurrent requests may change it' }
        } catch { Add-Check quota_remaining UNKNOWN 'Usage metric query failed' }
    }
    Test-Check subnet {
        $subnet = (Invoke-AwsJson @('ec2','describe-subnets','--subnet-ids',$SubnetId)).Subnets[0]
        if ($subnet.AvailabilityZone -ne 'eu-north-1a' -or $subnet.State -ne 'available') { Add-Check subnet FAIL 'Subnet AZ or state invalid'; return }
        if ($subnet.AvailableIpAddressCount -lt 1) { Add-Check subnet FAIL 'No available IPv4 address'; return }
        Add-Check subnet PASS 'Subnet available in expected AZ'
        try {
            $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=association.subnet-id,Values=$SubnetId")).RouteTables
            if (-not $tables) { $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=vpc-id,Values=$($subnet.VpcId)",'Name=association.main,Values=true')).RouteTables }
            $route = $tables.Routes | Where-Object { $_.DestinationCidrBlock -eq '0.0.0.0/0' -and $_.State -eq 'active' } | Select-Object -First 1
            if (-not $route) { Add-Check egress UNKNOWN 'No active default IPv4 route; verify approved proxy or private connectivity' }
            elseif ($route.GatewayId -like 'igw-*' -and -not $AssociatePublicIp) { Add-Check egress FAIL 'IGW-only route requires an approved public IP or alternate egress' }
            else { Add-Check egress UNKNOWN 'Default route exists; verify actual DNS, NACL, firewall, SSM and package egress' }
        } catch { Add-Check egress UNKNOWN 'Route inspection failed' }
    }
    Test-Check ami {
        $ami = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0]
        if ($ami.State -eq 'available' -and $ami.Architecture -eq 'x86_64' -and $ami.RootDeviceType -eq 'ebs') { Add-Check ami PASS 'AMI available; verify publisher and NVIDIA driver separately' }
        else { Add-Check ami FAIL 'AMI missing or incompatible' }
    }
    Test-Check profile {
        $p = (Invoke-AwsJson @('iam','get-instance-profile','--instance-profile-name',$InstanceProfile)).InstanceProfile
        if ($p.Roles.Count -eq 1) { Add-Check profile PASS 'Instance profile has one role' }
        else { Add-Check profile FAIL 'Instance profile missing required role'; return }
        # The guest only needs SSM managed-instance access. Extra data-plane policies are
        # reachable by any host process via IMDS and widen the blast radius of a compromise.
        $role = $p.Roles[0].RoleName
        $attached = @((Invoke-AwsJson @('iam','list-attached-role-policies','--role-name',$role)).AttachedPolicies | ForEach-Object { $_.PolicyName })
        $inline = @((Invoke-AwsJson @('iam','list-role-policies','--role-name',$role)).PolicyNames)
        $extra = @($attached | Where-Object { $_ -ne 'AmazonSSMManagedInstanceCore' }) + $inline
        if ($attached -notcontains 'AmazonSSMManagedInstanceCore' -and $inline.Count -eq 0) {
            Add-Check profile_least_privilege UNKNOWN 'AmazonSSMManagedInstanceCore not attached; verify an approved equivalent SSM policy'
        } elseif ($extra.Count -gt 0) {
            Add-Check profile_least_privilege UNKNOWN "Role has $($extra.Count) policies beyond SSM core; use a dedicated SSM-only profile or obtain explicit risk acceptance"
        } else { Add-Check profile_least_privilege PASS 'Role limited to AmazonSSMManagedInstanceCore' }
    }
    Test-Check launch_dry_run {
        # RunInstances --dry-run evaluates IAM, iam:PassRole and organization SCPs (including
        # market-type conditions) for the planned launch shape without creating anything.
        # IAM policy simulation does not see SCPs; a real apply would otherwise fail only after
        # storage was created. Capacity and quota are not evaluated by a dry run.
        $rootDevice = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0].RootDeviceName
        if ($rootDevice -notmatch '^/dev/[a-z0-9]+$') { Add-Check launch_dry_run UNKNOWN 'AMI root device name unavailable'; return }
        $tags = 'Tags=[{Key=Name,Value=sec-ai-eval-spot},{Key=Project,Value=sec-ai-eval-infra},{Key=ManagedBy,Value=Terraform}]'
        $dry = @('ec2','run-instances','--dry-run','--count','1','--image-id',$AmiId,'--instance-type',$InstanceType,
            '--subnet-id',$SubnetId,'--iam-instance-profile',"Name=$InstanceProfile",
            '--instance-initiated-shutdown-behavior','terminate',
            '--metadata-options','HttpTokens=required,HttpPutResponseHopLimit=1,HttpEndpoint=enabled',
            '--instance-market-options',("MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate,MaxPrice=" + $SpotMaxPrice.ToString([Globalization.CultureInfo]::InvariantCulture) + "}"),
            '--block-device-mappings',"DeviceName=$rootDevice,Ebs={VolumeSize=80,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}",
            '--tag-specifications',"ResourceType=instance,$tags","ResourceType=volume,$tags",
            $(if ($AssociatePublicIp) { '--associate-public-ip-address' } else { '--no-associate-public-ip-address' }),
            '--region','eu-north-1','--profile',$Profile,'--no-cli-pager')
        $raw = (aws @dry 2>&1 | Out-String)
        $result = Get-DryRunVerdict $raw
        Add-Check launch_dry_run $result.Status $result.Detail
    }
    Add-Check iam_permissions UNKNOWN 'Verify EC2 trust, SSM-only permissions, SSM session and operator termination rights with AWS administrator'
    Add-Check capacity UNKNOWN 'Spot availability and billing credits cannot be guaranteed by preflight'
}
# Do not mistake a syntactically valid digest for a verified manifest.
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Test-Check container {
        docker manifest inspect $Image 1>$null
        if ($LASTEXITCODE -eq 0) { Add-Check container PASS 'Pinned container manifest reachable; GPU compatibility not proven' }
        else { Add-Check container UNKNOWN 'Could not retrieve pinned container manifest' }
    }
} else { Add-Check container UNKNOWN 'Docker unavailable locally; verify container digest separately' }
Test-Check model {
    $r = Invoke-WebRequest -Method Head -Uri $ModelUrl -TimeoutSec 30 -MaximumRedirection 5
    $length = [long]($r.Headers['Content-Length'] | Select-Object -First 1)
    if ($length -le 0) { Add-Check model UNKNOWN 'Model length unavailable' }
    elseif ($length -ne $ModelSizeBytes) { Add-Check model FAIL 'Reported model length differs from trusted manifest' }
    else { Add-Check model PASS 'Pinned URL reachable and exact reported size matches; checksum verified during bootstrap' }
}
if ($ModelSizeBytes + 4GB -gt $ModelsDiskGiB * 1GB) { Add-Check disk FAIL 'Model plus reserve exceeds nominal EBS capacity' }
else { Add-Check disk PASS 'Nominal disk size sufficient; actual free space checked in guest' }
if ($SpotMaxPrice * $MaxRuntimeHours -gt $SessionComputeCapUsd) { Add-Check cost FAIL 'Session compute allowance exceeded' }
else { Add-Check cost PASS 'Estimated maximum session compute cost within allowance; other AWS costs excluded' }
$checks | Format-Table -AutoSize | Out-Host
if ($ReportPath) {
    $checks | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReportPath -Encoding utf8
}
if ($checks.status -contains 'FAIL') { exit 1 }
$mandatory = @('account','instance','memory','offering','quota','subnet','ami','profile','launch_dry_run')
foreach ($name in $mandatory) {
    if (-not ($checks | Where-Object { $_.name -eq $name -and $_.status -eq 'PASS' })) {
        Write-Warning "Mandatory check did not pass: $name"
        exit 1
    }
}
if ($checks.status -contains 'UNKNOWN' -and -not $AcknowledgeUnverifiedChecks) {
    Write-Warning 'Review UNKNOWN checks before using -AcknowledgeUnverifiedChecks.'
    exit 2
}
exit 0
)][string]$SecurityGroupId,
    [ValidatePattern('^vol-[a-f0-9]{8,17}
    [switch]$AcknowledgeUnverifiedChecks,
    [string]$ReportPath
)
$ErrorActionPreference = 'Stop'
if ($ExpectedAccountId -eq '000000000000' -or $InstanceProfile -eq 'REPLACE' -or $ModelUrl.Length -gt 512 -or $ModelUrl -match '(^|/)[.]{1,2}(/|$)') { throw 'Placeholder or unsupported configuration input' }
$checks = [System.Collections.Generic.List[object]]::new()
function Add-Check([string]$Name,[string]$Status,[string]$Detail) {
    $checks.Add([pscustomobject]@{name=$Name; status=$Status; detail=$Detail})
}
function Invoke-AwsJson([string[]]$Arguments) {
    $response = aws @Arguments --region eu-north-1 --profile $Profile --output json --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'AWS CLI request failed' }
    $response | ConvertFrom-Json
}
# Classify AWS CLI dry-run output without echoing it (it can contain an encoded authorization message).
function Get-DryRunVerdict([string]$Output) {
    if ($Output -match 'DryRunOperation') {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'RunInstances dry run allowed (IAM, PassRole, SCP); capacity not evaluated' }
    }
    if ($Output -match 'UnauthorizedOperation' -and $Output -match 'service control policy') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by an organization SCP; decode with aws sts decode-authorization-message and contact the org administrator' }
    }
    if ($Output -match 'UnauthorizedOperation') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by IAM (RunInstances or iam:PassRole); decode with aws sts decode-authorization-message' }
    }
    return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = 'Dry run returned an unexpected response; inspect privately' }
}
function Test-Check([string]$Name,[scriptblock]$Test) {
    try { & $Test } catch { Add-Check $Name UNKNOWN 'Check could not be completed; inspect permissions and connectivity privately.' }
}
foreach ($tool in @('aws','terraform','session-manager-plugin')) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) { Add-Check "tool:$tool" PASS 'Available' }
    else { Add-Check "tool:$tool" FAIL 'Required local tool not found' }
}
try {
    $identity = Invoke-AwsJson @('sts','get-caller-identity')
    if ($identity.Account -eq $ExpectedAccountId) { Add-Check account PASS 'Approved account matches' }
    else { Add-Check account FAIL 'AWS account mismatch' }
} catch { Add-Check account FAIL 'AWS identity could not be verified' }
# No resource queries in an unapproved or unidentified account.
if (($checks | Where-Object name -eq 'account').status -eq 'PASS') {
    Test-Check instance {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $gpus = @($spec.GpuInfo.Gpus | Where-Object { $_ })
        if ($spec.ProcessorInfo.SupportedArchitectures -contains 'x86_64' -and $gpus.Count -eq 1 -and $gpus[0].Count -eq 1 -and $gpus[0].Manufacturer -eq 'NVIDIA') {
            Add-Check instance PASS 'Single NVIDIA GPU x86_64 instance type'
            if ($spec.MemoryInfo.SizeInMiB -ge $MinHostRamMib -and $gpus[0].MemoryInfo.SizeInMiB -ge $MinGpuVramMib) {
                Add-Check memory PASS 'Nominal hardware meets reviewed thresholds; guest checks actual available memory'
            } else { Add-Check memory FAIL 'Nominal RAM/VRAM below reviewed sizing thresholds' }
        } else { Add-Check instance FAIL 'Unsupported GPU count, manufacturer or architecture' }
    }
    Test-Check offering {
        $offering = Invoke-AwsJson @('ec2','describe-instance-type-offerings','--location-type','availability-zone','--filters',"Name=location,Values=eu-north-1a","Name=instance-type,Values=$InstanceType")
        if ($offering.InstanceTypeOfferings.Count -gt 0) { Add-Check offering PASS 'Instance offered in AZ; capacity not guaranteed' }
        else { Add-Check offering FAIL 'Instance type not offered in selected AZ' }
    }
    Test-Check quota {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $quota = (Invoke-AwsJson @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')).Quota
        $required = [double]$spec.VCpuInfo.DefaultVCpus
        if ([double]$quota.Value -lt $required) { Add-Check quota FAIL 'Total regional Spot quota too low'; return }
        Add-Check quota PASS 'Total regional quota sufficient'
        $m = $quota.UsageMetric
        if (-not $m.MetricNamespace -or -not $m.MetricDimensions) { Add-Check quota_remaining UNKNOWN 'Usage metric unavailable'; return }
        $dimensions = @($m.MetricDimensions.PSObject.Properties | ForEach-Object { "Name=$($_.Name),Value=$($_.Value)" })
        $end = (Get-Date).ToUniversalTime()
        try {
            $usage = Invoke-AwsJson (@('cloudwatch','get-metric-statistics','--namespace',$m.MetricNamespace,'--metric-name',$m.MetricName,'--dimensions') + $dimensions + @('--start-time',$end.AddMinutes(-15).ToString('o'),'--end-time',$end.ToString('o'),'--period','300','--statistics','Maximum'))
            $latest = $usage.Datapoints | Sort-Object Timestamp -Descending | Select-Object -First 1
            if (-not $latest -or ([datetime]$latest.Timestamp).ToUniversalTime() -lt $end.AddMinutes(-10)) { Add-Check quota_remaining UNKNOWN 'No recent usage datapoint' }
            elseif ([double]$quota.Value - [double]$latest.Maximum -lt $required) { Add-Check quota_remaining FAIL 'Insufficient remaining Spot quota' }
            else { Add-Check quota_remaining PASS 'Recent usage leaves estimated quota; concurrent requests may change it' }
        } catch { Add-Check quota_remaining UNKNOWN 'Usage metric query failed' }
    }
    Test-Check subnet {
        $subnet = (Invoke-AwsJson @('ec2','describe-subnets','--subnet-ids',$SubnetId)).Subnets[0]
        if ($subnet.AvailabilityZone -ne 'eu-north-1a' -or $subnet.State -ne 'available') { Add-Check subnet FAIL 'Subnet AZ or state invalid'; return }
        if ($subnet.AvailableIpAddressCount -lt 1) { Add-Check subnet FAIL 'No available IPv4 address'; return }
        Add-Check subnet PASS 'Subnet available in expected AZ'
        try {
            $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=association.subnet-id,Values=$SubnetId")).RouteTables
            if (-not $tables) { $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=vpc-id,Values=$($subnet.VpcId)",'Name=association.main,Values=true')).RouteTables }
            $route = $tables.Routes | Where-Object { $_.DestinationCidrBlock -eq '0.0.0.0/0' -and $_.State -eq 'active' } | Select-Object -First 1
            if (-not $route) { Add-Check egress UNKNOWN 'No active default IPv4 route; verify approved proxy or private connectivity' }
            elseif ($route.GatewayId -like 'igw-*' -and -not $AssociatePublicIp) { Add-Check egress FAIL 'IGW-only route requires an approved public IP or alternate egress' }
            else { Add-Check egress UNKNOWN 'Default route exists; verify actual DNS, NACL, firewall, SSM and package egress' }
        } catch { Add-Check egress UNKNOWN 'Route inspection failed' }
    }
    Test-Check ami {
        $ami = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0]
        if ($ami.State -eq 'available' -and $ami.Architecture -eq 'x86_64' -and $ami.RootDeviceType -eq 'ebs') { Add-Check ami PASS 'AMI available; verify publisher and NVIDIA driver separately' }
        else { Add-Check ami FAIL 'AMI missing or incompatible' }
    }
    Test-Check profile {
        $p = (Invoke-AwsJson @('iam','get-instance-profile','--instance-profile-name',$InstanceProfile)).InstanceProfile
        if ($p.Roles.Count -eq 1) { Add-Check profile PASS 'Instance profile has one role' }
        else { Add-Check profile FAIL 'Instance profile missing required role'; return }
        # The guest only needs SSM managed-instance access. Extra data-plane policies are
        # reachable by any host process via IMDS and widen the blast radius of a compromise.
        $role = $p.Roles[0].RoleName
        $attached = @((Invoke-AwsJson @('iam','list-attached-role-policies','--role-name',$role)).AttachedPolicies | ForEach-Object { $_.PolicyName })
        $inline = @((Invoke-AwsJson @('iam','list-role-policies','--role-name',$role)).PolicyNames)
        $extra = @($attached | Where-Object { $_ -ne 'AmazonSSMManagedInstanceCore' }) + $inline
        if ($attached -notcontains 'AmazonSSMManagedInstanceCore' -and $inline.Count -eq 0) {
            Add-Check profile_least_privilege UNKNOWN 'AmazonSSMManagedInstanceCore not attached; verify an approved equivalent SSM policy'
        } elseif ($extra.Count -gt 0) {
            Add-Check profile_least_privilege UNKNOWN "Role has $($extra.Count) policies beyond SSM core; use a dedicated SSM-only profile or obtain explicit risk acceptance"
        } else { Add-Check profile_least_privilege PASS 'Role limited to AmazonSSMManagedInstanceCore' }
    }
    Test-Check launch_dry_run {
        # RunInstances --dry-run evaluates IAM, iam:PassRole and organization SCPs (including
        # market-type conditions) for the planned launch shape without creating anything.
        # IAM policy simulation does not see SCPs; a real apply would otherwise fail only after
        # storage was created. Capacity and quota are not evaluated by a dry run.
        $rootDevice = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0].RootDeviceName
        if ($rootDevice -notmatch '^/dev/[a-z0-9]+$') { Add-Check launch_dry_run UNKNOWN 'AMI root device name unavailable'; return }
        $tags = 'Tags=[{Key=Name,Value=sec-ai-eval-spot},{Key=Project,Value=sec-ai-eval-infra},{Key=ManagedBy,Value=Terraform}]'
        $dry = @('ec2','run-instances','--dry-run','--count','1','--image-id',$AmiId,'--instance-type',$InstanceType,
            '--subnet-id',$SubnetId,'--iam-instance-profile',"Name=$InstanceProfile",
            '--instance-initiated-shutdown-behavior','terminate',
            '--metadata-options','HttpTokens=required,HttpPutResponseHopLimit=1,HttpEndpoint=enabled',
            '--instance-market-options',("MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate,MaxPrice=" + $SpotMaxPrice.ToString([Globalization.CultureInfo]::InvariantCulture) + "}"),
            '--block-device-mappings',"DeviceName=$rootDevice,Ebs={VolumeSize=80,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}",
            '--tag-specifications',"ResourceType=instance,$tags","ResourceType=volume,$tags",
            $(if ($AssociatePublicIp) { '--associate-public-ip-address' } else { '--no-associate-public-ip-address' }),
            '--region','eu-north-1','--profile',$Profile,'--no-cli-pager')
        $raw = (aws @dry 2>&1 | Out-String)
        $result = Get-DryRunVerdict $raw
        Add-Check launch_dry_run $result.Status $result.Detail
    }
    Add-Check iam_permissions UNKNOWN 'Verify EC2 trust, SSM-only permissions, SSM session and operator termination rights with AWS administrator'
    Add-Check capacity UNKNOWN 'Spot availability and billing credits cannot be guaranteed by preflight'
}
# Do not mistake a syntactically valid digest for a verified manifest.
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Test-Check container {
        docker manifest inspect $Image 1>$null
        if ($LASTEXITCODE -eq 0) { Add-Check container PASS 'Pinned container manifest reachable; GPU compatibility not proven' }
        else { Add-Check container UNKNOWN 'Could not retrieve pinned container manifest' }
    }
} else { Add-Check container UNKNOWN 'Docker unavailable locally; verify container digest separately' }
Test-Check model {
    $r = Invoke-WebRequest -Method Head -Uri $ModelUrl -TimeoutSec 30 -MaximumRedirection 5
    $length = [long]($r.Headers['Content-Length'] | Select-Object -First 1)
    if ($length -le 0) { Add-Check model UNKNOWN 'Model length unavailable' }
    elseif ($length -ne $ModelSizeBytes) { Add-Check model FAIL 'Reported model length differs from trusted manifest' }
    else { Add-Check model PASS 'Pinned URL reachable and exact reported size matches; checksum verified during bootstrap' }
}
if ($ModelSizeBytes + 4GB -gt $ModelsDiskGiB * 1GB) { Add-Check disk FAIL 'Model plus reserve exceeds nominal EBS capacity' }
else { Add-Check disk PASS 'Nominal disk size sufficient; actual free space checked in guest' }
if ($SpotMaxPrice * $MaxRuntimeHours -gt $SessionComputeCapUsd) { Add-Check cost FAIL 'Session compute allowance exceeded' }
else { Add-Check cost PASS 'Estimated maximum session compute cost within allowance; other AWS costs excluded' }
$checks | Format-Table -AutoSize | Out-Host
if ($ReportPath) {
    $checks | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReportPath -Encoding utf8
}
if ($checks.status -contains 'FAIL') { exit 1 }
$mandatory = @('account','instance','memory','offering','quota','subnet','ami','profile','launch_dry_run')
foreach ($name in $mandatory) {
    if (-not ($checks | Where-Object { $_.name -eq $name -and $_.status -eq 'PASS' })) {
        Write-Warning "Mandatory check did not pass: $name"
        exit 1
    }
}
if ($checks.status -contains 'UNKNOWN' -and -not $AcknowledgeUnverifiedChecks) {
    Write-Warning 'Review UNKNOWN checks before using -AcknowledgeUnverifiedChecks.'
    exit 2
}
exit 0
)][string]$RetainedVolumeId,
    [switch]$AssociatePublicIp,
    [switch]$AcknowledgeUnverifiedChecks,
    [string]$ReportPath
)
$ErrorActionPreference = 'Stop'
if ($ExpectedAccountId -eq '000000000000' -or $InstanceProfile -eq 'REPLACE' -or $ModelUrl.Length -gt 512 -or $ModelUrl -match '(^|/)[.]{1,2}(/|$)') { throw 'Placeholder or unsupported configuration input' }
$checks = [System.Collections.Generic.List[object]]::new()
function Add-Check([string]$Name,[string]$Status,[string]$Detail) {
    $checks.Add([pscustomobject]@{name=$Name; status=$Status; detail=$Detail})
}
function Invoke-AwsJson([string[]]$Arguments) {
    $response = aws @Arguments --region eu-north-1 --profile $Profile --output json --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'AWS CLI request failed' }
    $response | ConvertFrom-Json
}
# Classify AWS CLI dry-run output without echoing it (it can contain an encoded authorization message).
function Get-DryRunVerdict([string]$Output) {
    if ($Output -match 'DryRunOperation') {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'RunInstances dry run allowed (IAM, PassRole, SCP); capacity not evaluated' }
    }
    if ($Output -match 'UnauthorizedOperation' -and $Output -match 'service control policy') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by an organization SCP; decode with aws sts decode-authorization-message and contact the org administrator' }
    }
    if ($Output -match 'UnauthorizedOperation') {
        return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Launch denied by IAM (RunInstances or iam:PassRole); decode with aws sts decode-authorization-message' }
    }
    return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = 'Dry run returned an unexpected response; inspect privately' }
}
function Test-Check([string]$Name,[scriptblock]$Test) {
    try { & $Test } catch { Add-Check $Name UNKNOWN 'Check could not be completed; inspect permissions and connectivity privately.' }
}
foreach ($tool in @('aws','terraform','session-manager-plugin')) {
    if (Get-Command $tool -ErrorAction SilentlyContinue) { Add-Check "tool:$tool" PASS 'Available' }
    else { Add-Check "tool:$tool" FAIL 'Required local tool not found' }
}
try {
    $identity = Invoke-AwsJson @('sts','get-caller-identity')
    if ($identity.Account -eq $ExpectedAccountId) { Add-Check account PASS 'Approved account matches' }
    else { Add-Check account FAIL 'AWS account mismatch' }
} catch { Add-Check account FAIL 'AWS identity could not be verified' }
# No resource queries in an unapproved or unidentified account.
if (($checks | Where-Object name -eq 'account').status -eq 'PASS') {
    Test-Check instance {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $gpus = @($spec.GpuInfo.Gpus | Where-Object { $_ })
        if ($spec.ProcessorInfo.SupportedArchitectures -contains 'x86_64' -and $gpus.Count -eq 1 -and $gpus[0].Count -eq 1 -and $gpus[0].Manufacturer -eq 'NVIDIA') {
            Add-Check instance PASS 'Single NVIDIA GPU x86_64 instance type'
            if ($spec.MemoryInfo.SizeInMiB -ge $MinHostRamMib -and $gpus[0].MemoryInfo.SizeInMiB -ge $MinGpuVramMib) {
                Add-Check memory PASS 'Nominal hardware meets reviewed thresholds; guest checks actual available memory'
            } else { Add-Check memory FAIL 'Nominal RAM/VRAM below reviewed sizing thresholds' }
        } else { Add-Check instance FAIL 'Unsupported GPU count, manufacturer or architecture' }
    }
    Test-Check offering {
        $offering = Invoke-AwsJson @('ec2','describe-instance-type-offerings','--location-type','availability-zone','--filters',"Name=location,Values=eu-north-1a","Name=instance-type,Values=$InstanceType")
        if ($offering.InstanceTypeOfferings.Count -gt 0) { Add-Check offering PASS 'Instance offered in AZ; capacity not guaranteed' }
        else { Add-Check offering FAIL 'Instance type not offered in selected AZ' }
    }
    Test-Check quota {
        $spec = (Invoke-AwsJson @('ec2','describe-instance-types','--instance-types',$InstanceType)).InstanceTypes[0]
        $quota = (Invoke-AwsJson @('service-quotas','get-service-quota','--service-code','ec2','--quota-code','L-3819A6DF')).Quota
        $required = [double]$spec.VCpuInfo.DefaultVCpus
        if ([double]$quota.Value -lt $required) { Add-Check quota FAIL 'Total regional Spot quota too low'; return }
        Add-Check quota PASS 'Total regional quota sufficient'
        $m = $quota.UsageMetric
        if (-not $m.MetricNamespace -or -not $m.MetricDimensions) { Add-Check quota_remaining UNKNOWN 'Usage metric unavailable'; return }
        $dimensions = @($m.MetricDimensions.PSObject.Properties | ForEach-Object { "Name=$($_.Name),Value=$($_.Value)" })
        $end = (Get-Date).ToUniversalTime()
        try {
            $usage = Invoke-AwsJson (@('cloudwatch','get-metric-statistics','--namespace',$m.MetricNamespace,'--metric-name',$m.MetricName,'--dimensions') + $dimensions + @('--start-time',$end.AddMinutes(-15).ToString('o'),'--end-time',$end.ToString('o'),'--period','300','--statistics','Maximum'))
            $latest = $usage.Datapoints | Sort-Object Timestamp -Descending | Select-Object -First 1
            if (-not $latest -or ([datetime]$latest.Timestamp).ToUniversalTime() -lt $end.AddMinutes(-10)) { Add-Check quota_remaining UNKNOWN 'No recent usage datapoint' }
            elseif ([double]$quota.Value - [double]$latest.Maximum -lt $required) { Add-Check quota_remaining FAIL 'Insufficient remaining Spot quota' }
            else { Add-Check quota_remaining PASS 'Recent usage leaves estimated quota; concurrent requests may change it' }
        } catch { Add-Check quota_remaining UNKNOWN 'Usage metric query failed' }
    }
    Test-Check subnet {
        $subnet = (Invoke-AwsJson @('ec2','describe-subnets','--subnet-ids',$SubnetId)).Subnets[0]
        if ($subnet.AvailabilityZone -ne 'eu-north-1a' -or $subnet.State -ne 'available') { Add-Check subnet FAIL 'Subnet AZ or state invalid'; return }
        if ($subnet.AvailableIpAddressCount -lt 1) { Add-Check subnet FAIL 'No available IPv4 address'; return }
        Add-Check subnet PASS 'Subnet available in expected AZ'
        try {
            $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=association.subnet-id,Values=$SubnetId")).RouteTables
            if (-not $tables) { $tables = (Invoke-AwsJson @('ec2','describe-route-tables','--filters',"Name=vpc-id,Values=$($subnet.VpcId)",'Name=association.main,Values=true')).RouteTables }
            $route = $tables.Routes | Where-Object { $_.DestinationCidrBlock -eq '0.0.0.0/0' -and $_.State -eq 'active' } | Select-Object -First 1
            if (-not $route) { Add-Check egress UNKNOWN 'No active default IPv4 route; verify approved proxy or private connectivity' }
            elseif ($route.GatewayId -like 'igw-*' -and -not $AssociatePublicIp) { Add-Check egress FAIL 'IGW-only route requires an approved public IP or alternate egress' }
            else { Add-Check egress UNKNOWN 'Default route exists; verify actual DNS, NACL, firewall, SSM and package egress' }
        } catch { Add-Check egress UNKNOWN 'Route inspection failed' }
    }
    Test-Check ami {
        $ami = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0]
        if ($ami.State -eq 'available' -and $ami.Architecture -eq 'x86_64' -and $ami.RootDeviceType -eq 'ebs') { Add-Check ami PASS 'AMI available; verify publisher and NVIDIA driver separately' }
        else { Add-Check ami FAIL 'AMI missing or incompatible' }
    }
    Test-Check profile {
        $p = (Invoke-AwsJson @('iam','get-instance-profile','--instance-profile-name',$InstanceProfile)).InstanceProfile
        if ($p.Roles.Count -eq 1) { Add-Check profile PASS 'Instance profile has one role' }
        else { Add-Check profile FAIL 'Instance profile missing required role'; return }
        # The guest only needs SSM managed-instance access. Extra data-plane policies are
        # reachable by any host process via IMDS and widen the blast radius of a compromise.
        $role = $p.Roles[0].RoleName
        $attached = @((Invoke-AwsJson @('iam','list-attached-role-policies','--role-name',$role)).AttachedPolicies | ForEach-Object { $_.PolicyName })
        $inline = @((Invoke-AwsJson @('iam','list-role-policies','--role-name',$role)).PolicyNames)
        $extra = @($attached | Where-Object { $_ -ne 'AmazonSSMManagedInstanceCore' }) + $inline
        if ($attached -notcontains 'AmazonSSMManagedInstanceCore' -and $inline.Count -eq 0) {
            Add-Check profile_least_privilege UNKNOWN 'AmazonSSMManagedInstanceCore not attached; verify an approved equivalent SSM policy'
        } elseif ($extra.Count -gt 0) {
            Add-Check profile_least_privilege UNKNOWN "Role has $($extra.Count) policies beyond SSM core; use a dedicated SSM-only profile or obtain explicit risk acceptance"
        } else { Add-Check profile_least_privilege PASS 'Role limited to AmazonSSMManagedInstanceCore' }
    }
    Test-Check launch_dry_run {
        # RunInstances --dry-run evaluates IAM, iam:PassRole and organization SCPs (including
        # market-type conditions) for the planned launch shape without creating anything.
        # IAM policy simulation does not see SCPs; a real apply would otherwise fail only after
        # storage was created. Capacity and quota are not evaluated by a dry run.
        $rootDevice = (Invoke-AwsJson @('ec2','describe-images','--image-ids',$AmiId)).Images[0].RootDeviceName
        if ($rootDevice -notmatch '^/dev/[a-z0-9]+$') { Add-Check launch_dry_run UNKNOWN 'AMI root device name unavailable'; return }
        $tags = 'Tags=[{Key=Name,Value=sec-ai-eval-spot},{Key=Project,Value=sec-ai-eval-infra},{Key=ManagedBy,Value=Terraform}]'
        $dry = @('ec2','run-instances','--dry-run','--count','1','--image-id',$AmiId,'--instance-type',$InstanceType,
            '--subnet-id',$SubnetId,'--iam-instance-profile',"Name=$InstanceProfile",
            '--instance-initiated-shutdown-behavior','terminate',
            '--metadata-options','HttpTokens=required,HttpPutResponseHopLimit=1,HttpEndpoint=enabled',
            '--instance-market-options',("MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate,MaxPrice=" + $SpotMaxPrice.ToString([Globalization.CultureInfo]::InvariantCulture) + "}"),
            '--block-device-mappings',"DeviceName=$rootDevice,Ebs={VolumeSize=80,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}",
            '--tag-specifications',"ResourceType=instance,$tags","ResourceType=volume,$tags",
            $(if ($AssociatePublicIp) { '--associate-public-ip-address' } else { '--no-associate-public-ip-address' }),
            '--region','eu-north-1','--profile',$Profile,'--no-cli-pager')
        $raw = (aws @dry 2>&1 | Out-String)
        $result = Get-DryRunVerdict $raw
        Add-Check launch_dry_run $result.Status $result.Detail
    }
    Add-Check iam_permissions UNKNOWN 'Verify EC2 trust, SSM-only permissions, SSM session and operator termination rights with AWS administrator'
    Add-Check capacity UNKNOWN 'Spot availability and billing credits cannot be guaranteed by preflight'
}
# Do not mistake a syntactically valid digest for a verified manifest.
if (Get-Command docker -ErrorAction SilentlyContinue) {
    Test-Check container {
        docker manifest inspect $Image 1>$null
        if ($LASTEXITCODE -eq 0) { Add-Check container PASS 'Pinned container manifest reachable; GPU compatibility not proven' }
        else { Add-Check container UNKNOWN 'Could not retrieve pinned container manifest' }
    }
} else { Add-Check container UNKNOWN 'Docker unavailable locally; verify container digest separately' }
Test-Check model {
    $r = Invoke-WebRequest -Method Head -Uri $ModelUrl -TimeoutSec 30 -MaximumRedirection 5
    $length = [long]($r.Headers['Content-Length'] | Select-Object -First 1)
    if ($length -le 0) { Add-Check model UNKNOWN 'Model length unavailable' }
    elseif ($length -ne $ModelSizeBytes) { Add-Check model FAIL 'Reported model length differs from trusted manifest' }
    else { Add-Check model PASS 'Pinned URL reachable and exact reported size matches; checksum verified during bootstrap' }
}
if ($ModelSizeBytes + 4GB -gt $ModelsDiskGiB * 1GB) { Add-Check disk FAIL 'Model plus reserve exceeds nominal EBS capacity' }
else { Add-Check disk PASS 'Nominal disk size sufficient; actual free space checked in guest' }
if ($SpotMaxPrice * $MaxRuntimeHours -gt $SessionComputeCapUsd) { Add-Check cost FAIL 'Session compute allowance exceeded' }
else { Add-Check cost PASS 'Estimated maximum session compute cost within allowance; other AWS costs excluded' }
$checks | Format-Table -AutoSize | Out-Host
if ($ReportPath) {
    $checks | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReportPath -Encoding utf8
}
if ($checks.status -contains 'FAIL') { exit 1 }
$mandatory = @('account','instance','memory','offering','quota','subnet','ami','profile','launch_dry_run')
foreach ($name in $mandatory) {
    if (-not ($checks | Where-Object { $_.name -eq $name -and $_.status -eq 'PASS' })) {
        Write-Warning "Mandatory check did not pass: $name"
        exit 1
    }
}
if ($checks.status -contains 'UNKNOWN' -and -not $AcknowledgeUnverifiedChecks) {
    Write-Warning 'Review UNKNOWN checks before using -AcknowledgeUnverifiedChecks.'
    exit 2
}
exit 0
