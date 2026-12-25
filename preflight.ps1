#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Profile,
    [Parameter(Mandatory)][ValidatePattern('^[0-9]{12}$')][string]$ExpectedAccountId,
    [Parameter(Mandatory)][ValidatePattern('^subnet-[a-f0-9]{8,17}$')][string]$SubnetId,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_+=,.@-]{1,128}$')][string]$InstanceProfile,
    # Role that EventBridge Scheduler uses to terminate the instance (docs/operations.md).
    [ValidatePattern('^([A-Za-z0-9_+=,.@-]{1,64})?$')][string]$TerminationRole = '',
    [Parameter(Mandatory)][ValidatePattern('^ami-[a-f0-9]{8,17}$')][string]$AmiId,
    [Parameter(Mandatory)][ValidatePattern('^https://huggingface\.co/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/resolve/[a-fA-F0-9]{40}/([A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+[.]gguf$')][string]$ModelUrl,
    # Split GGUF only: every part in order, as objects with sha256 and size_bytes (from model.tfvars.json).
    [object[]]$ModelParts = @(),
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ModelSha256,
    [Parameter(Mandatory)][ValidatePattern('^ghcr\.io/ggml-org/llama\.cpp@sha256:[a-f0-9]{64}$')][string]$Image,
    [ValidatePattern('^(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.]')][string]$InstanceType = 'g7.4xlarge',
    [Parameter(Mandatory)][ValidateRange(1,1099511627776)][long]$ModelSizeBytes,
    [Parameter(Mandatory)][ValidateRange(1,1048576)][int]$MinHostRamMib,
    [Parameter(Mandatory)][ValidateRange(1,1048576)][int]$MinGpuVramMib,
    [ValidateRange(40,1024)][int]$ModelsDiskGiB = 200,
    [ValidateRange(0.001,200)][double]$SpotMaxPrice = 0.60,
    [ValidateSet('spot','on-demand')][string]$PurchaseOption = 'spot',
    [ValidateRange(0,200)][double]$OnDemandPriceUsd = 0,
    [ValidateRange(1,24)][int]$MaxRuntimeHours = 8,
    [ValidateRange(0.001,200)][double]$SessionComputeCapUsd = 5,
    [ValidatePattern('^eu-north-1[a-z]$')][string]$AuthorizedAz = 'eu-north-1a',
    [ValidatePattern('^sg-[a-f0-9]{8,17}$')][string]$SecurityGroupId,
    [ValidatePattern('^vol-[a-f0-9]{8,17}$')][string]$RetainedVolumeId,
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
# Select the newest observed price for each pool; do not treat an offering as capacity.
function Get-SpotPriceVerdict($History, [string]$Type, [string]$Az, [decimal]$Limit) {
    # A double limit binds as e.g. 1.19999... on PowerShell 7.7; Spot prices have 6 decimals.
    $Limit = [decimal]::Round($Limit, 6)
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
# AWS Price List entries are JSON strings. Exactly one positive Linux/Shared/Used hourly price
# must be published, and the operator-reviewed price must not be below it.
function Get-OnDemandPriceVerdict($PriceList, [decimal]$Limit) {
    $Limit = [decimal]::Round($Limit, 6)
    $prices = @(foreach ($entry in @($PriceList)) {
        $product = $entry | ConvertFrom-Json
        foreach ($offer in $product.terms.OnDemand.PSObject.Properties.Value) {
            foreach ($dim in $offer.priceDimensions.PSObject.Properties.Value) {
                $p = [decimal]0
                if ($dim.unit -eq 'Hrs' -and [decimal]::TryParse([string]$dim.pricePerUnit.USD, [Globalization.NumberStyles]::Number, [Globalization.CultureInfo]::InvariantCulture, [ref]$p) -and $p -gt 0) { $p }
            }
        }
    }) | Select-Object -Unique
    if ($prices.Count -ne 1) { return [pscustomobject]@{ Status = 'UNKNOWN'; Detail = "Expected one published On-Demand price, found $($prices.Count)" } }
    $price = [decimal]$prices[0]
    $detail = "Published On-Demand USD $($price.ToString([Globalization.CultureInfo]::InvariantCulture))/h; reviewed USD $($Limit.ToString([Globalization.CultureInfo]::InvariantCulture))/h"
    if ($Limit -lt $price) { return [pscustomobject]@{ Status = 'FAIL'; Detail = "$detail; on_demand_price_usd understates the cost" } }
    return [pscustomobject]@{ Status = 'PASS'; Detail = $detail }
}
# One entry per file to download. Throws unless count, total size and identity all agree.
function Get-ModelDownloads([string]$Url, [string]$Sha256, [long]$Size, $Parts) {
    $list = @($Parts | Where-Object { $_ })
    if ($list.Count -eq 0) {
        if ($Url -match '-[0-9]{5}-of-[0-9]{5}[.]gguf$') { throw 'Split model URL without model_parts' }
        return @([pscustomobject]@{ Url = $Url; Size = $Size })
    }
    $suffix = '-00001-of-{0:d5}.gguf' -f $list.Count
    if ($list.Count -lt 2 -or -not $Url.EndsWith($suffix, [StringComparison]::Ordinal) -or [regex]::Matches($Url, '-00001-of-').Count -ne 1) {
        throw 'model_parts does not match the part count in the URL'
    }
    if (@($list | Where-Object { $_.sha256 -cnotmatch '^[a-f0-9]{64}$' -or [long]$_.size_bytes -le 0 }).Count) { throw 'Invalid model part' }
    if ([long]($list | Measure-Object -Property size_bytes -Sum).Sum -ne $Size) { throw 'Model part sizes do not add up to the total' }
    $text = -join ($list | ForEach-Object { $_.sha256 + "`n" })
    $id = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::ASCII.GetBytes($text)))
    if ($id -ine $Sha256) { throw 'Model identity does not match the ordered part checksums' }
    $n = 0
    return @($list | ForEach-Object { $n++; [pscustomobject]@{ Url = $Url.Replace('-00001-of-', ('-{0:d5}-of-' -f $n)); Size = [long]$_.size_bytes } })
}
function Get-ProfileVerdict($Attached, $Inline) {
    $arns = @($Attached | ForEach-Object { $_.PolicyArn })
    if ($arns.Count -eq 1 -and $arns[0] -eq 'arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore' -and @($Inline | Where-Object { $_ }).Count -eq 0) {
        return [pscustomobject]@{ Status = 'PASS'; Detail = 'Only AWS-managed AmazonSSMManagedInstanceCore attached; no inline policies' }
    }
    return [pscustomobject]@{ Status = 'FAIL'; Detail = 'Dedicated SSM-only instance profile required; generic acknowledgement cannot override' }
}
# The role may do one thing: terminate instances of this project, for the scheduler of this account.
function Get-TerminationRoleVerdict($Trust, $Attached, $Policies, [string]$Account) {
    $t = @($Trust.Statement | Where-Object { $_ })
    $p = @($Policies | ForEach-Object { $_.Statement } | Where-Object { $_ })
    $trusted = $t.Count -eq 1 -and $t[0].Effect -eq 'Allow' -and @($t[0].Principal.PSObject.Properties).Count -eq 1 -and
        (@($t[0].Principal.Service) -join ',') -eq 'scheduler.amazonaws.com' -and
        (@($t[0].Condition.StringEquals.'aws:SourceAccount') -join ',') -eq $Account
    $limited = @($Attached | Where-Object { $_ }).Count -eq 0 -and $p.Count -eq 1 -and $p[0].Effect -eq 'Allow' -and
        (@($p[0].Action) -join ',') -eq 'ec2:TerminateInstances' -and
        (@($p[0].Condition.StringEquals.'aws:ResourceTag/Project') -join ',') -eq 'sec-ai-eval-infra'
    if ($trusted -and $limited) { return [pscustomobject]@{ Status = 'PASS'; Detail = 'Scheduler may terminate only instances with the project tag' } }
    if (-not $trusted) { return [pscustomobject]@{ Status = 'FAIL'; Detail = 'termination_role must trust only scheduler.amazonaws.com for this account (docs/iam/termination-trust.json)' } }
    return [pscustomobject]@{ Status = 'FAIL'; Detail = 'termination_role must hold exactly the policy in docs/iam/termination-policy.json' }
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
$downloads = @(Get-ModelDownloads $ModelUrl $ModelSha256 $ModelSizeBytes $ModelParts)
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
        # Spot and On-Demand G/VT capacity have separate vCPU quotas.
        $quotaCode = if ($PurchaseOption -eq 'spot') { 'L-3819A6DF' } else { 'L-DB2E81BA' }
        $quota = (Invoke-AwsJson @('service-quotas','get-service-quota','--service-code','ec2','--quota-code',$quotaCode)).Quota
        $required = [double]$spec.VCpuInfo.DefaultVCpus
        if ([double]$quota.Value -lt $required) { Add-Check quota FAIL "Total regional $PurchaseOption G/VT quota too low"; return }
        Add-Check quota PASS 'Total regional quota sufficient'
        $m = $quota.UsageMetric
        if (-not $m.MetricNamespace -or -not $m.MetricDimensions) { Add-Check quota_remaining UNKNOWN 'Usage metric unavailable'; return }
        $dimensions = @($m.MetricDimensions.PSObject.Properties | ForEach-Object { "Name=$($_.Name),Value=$($_.Value)" })
        $end = (Get-Date).ToUniversalTime()
        try {
            $usage = Invoke-AwsJson (@('cloudwatch','get-metric-statistics','--namespace',$m.MetricNamespace,'--metric-name',$m.MetricName,'--dimensions') + $dimensions + @('--start-time',$end.AddMinutes(-15).ToString('o'),'--end-time',$end.ToString('o'),'--period','300','--statistics','Maximum'))
            $latest = $usage.Datapoints | Sort-Object Timestamp -Descending | Select-Object -First 1
            if (-not $latest -or ([datetime]$latest.Timestamp).ToUniversalTime() -lt $end.AddMinutes(-10)) { Add-Check quota_remaining UNKNOWN 'No recent usage datapoint' }
            elseif ([double]$quota.Value - [double]$latest.Maximum -lt $required) { Add-Check quota_remaining FAIL "Insufficient remaining $PurchaseOption quota. An instance that has just ended still counts; if there was one, try again in 10 minutes" }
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
    if ($PurchaseOption -eq 'on-demand') {
        Test-Check on_demand_price {
            if ($OnDemandPriceUsd -le 0) { Add-Check on_demand_price FAIL 'on_demand_price_usd is required for On-Demand'; return }
            # The Price List API is served from us-east-1; the filter selects eu-north-1 products.
            $filters = @("Type=TERM_MATCH,Field=instanceType,Value=$InstanceType", 'Type=TERM_MATCH,Field=regionCode,Value=eu-north-1',
                'Type=TERM_MATCH,Field=operatingSystem,Value=Linux', 'Type=TERM_MATCH,Field=tenancy,Value=Shared',
                'Type=TERM_MATCH,Field=preInstalledSw,Value=NA', 'Type=TERM_MATCH,Field=capacitystatus,Value=Used')
            $raw = aws pricing get-products --service-code AmazonEC2 --filters @filters --region us-east-1 --profile $Profile --output json --no-cli-pager
            if ($LASTEXITCODE -ne 0) { throw 'Price List request failed' }
            $result = Get-OnDemandPriceVerdict ($raw | ConvertFrom-Json).PriceList ([decimal]$OnDemandPriceUsd)
            Add-Check on_demand_price $result.Status $result.Detail
        }
    } else {
    Test-Check spot_price {
        $types = @(@($InstanceType, 'g6e.xlarge', 'g6e.2xlarge') | Select-Object -Unique)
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
        if ($ami.State -eq 'available' -and $ami.Architecture -eq 'x86_64' -and $ami.RootDeviceType -eq 'ebs') { Add-Check ami PASS "AMI available: $($ami.Name) (owner $($ami.ImageOwnerAlias ?? $ami.OwnerId)); it must include the NVIDIA driver, Docker and the container toolkit" }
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
    Test-Check termination_role {
        if (-not $TerminationRole) { Add-Check termination_role FAIL 'termination_role is not set in the infrastructure tfvars; an administrator creates the role once (docs/operations.md)'; return }
        $role = (Invoke-AwsJson @('iam','get-role','--role-name',$TerminationRole)).Role
        $attached = (Invoke-AwsJson @('iam','list-attached-role-policies','--role-name',$TerminationRole)).AttachedPolicies
        $policies = @((Invoke-AwsJson @('iam','list-role-policies','--role-name',$TerminationRole)).PolicyNames | Where-Object { $_ } |
            ForEach-Object { (Invoke-AwsJson @('iam','get-role-policy','--role-name',$TerminationRole,'--policy-name',$_)).PolicyDocument })
        $result = Get-TerminationRoleVerdict $role.AssumeRolePolicyDocument $attached $policies $ExpectedAccountId
        Add-Check termination_role $result.Status $result.Detail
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
            '--block-device-mappings',"DeviceName=$rootDevice,Ebs={VolumeSize=80,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}",
            '--tag-specifications',"ResourceType=instance,$tags","ResourceType=volume,$tags",
            $(if ($AssociatePublicIp) { '--associate-public-ip-address' } else { '--no-associate-public-ip-address' }),
            '--region','eu-north-1','--profile',$Profile,'--no-cli-pager')
        if ($PurchaseOption -eq 'spot') {
            $dry += @('--instance-market-options',("MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate,MaxPrice=" + $SpotMaxPrice.ToString([Globalization.CultureInfo]::InvariantCulture) + "}"))
        }
        if ($SecurityGroupId) { $dry += @('--security-group-ids',$SecurityGroupId) }
        else { Add-Check dry_run_security_group UNKNOWN 'No retained security group ID supplied; dry run uses AWS default group, not exact planned SG' }
        $PSNativeCommandUseErrorActionPreference = $false
        $raw = (aws @dry 2>&1 | Out-String)
        $result = Get-DryRunVerdict $raw
        Add-Check launch_dry_run $result.Status $result.Detail
    }
    Add-Check iam_permissions UNKNOWN 'Verify EC2 trust, SSM-only permissions, SSM session, and operator rights to terminate, create a schedule with the termination role and create an alarm'
    Add-Check capacity UNKNOWN "$PurchaseOption capacity and billing credits cannot be guaranteed by preflight"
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
    $status = 'PASS'
    foreach ($file in $downloads) {
        $r = Invoke-WebRequest -Method Head -Uri $file.Url -TimeoutSec 30 -MaximumRedirection 5
        $length = [long]($r.Headers['Content-Length'] | Select-Object -First 1)
        if ($length -gt 0 -and $length -ne $file.Size) { $status = 'FAIL'; break }
        if ($length -le 0) { $status = 'UNKNOWN' }
    }
    switch ($status) {
        'FAIL'    { Add-Check model FAIL 'Reported model length differs from trusted manifest' }
        'UNKNOWN' { Add-Check model UNKNOWN 'Model length unavailable' }
        'PASS'    { Add-Check model PASS "$($downloads.Count) pinned file(s) reachable and exact reported sizes match; checksums verified during bootstrap" }
    }
}
if ($ModelSizeBytes + 4GB -gt $ModelsDiskGiB * 1GB) { Add-Check disk FAIL 'Model plus reserve exceeds nominal EBS capacity' }
else { Add-Check disk PASS 'Nominal disk size sufficient; actual free space checked in guest' }
$hourly = if ($PurchaseOption -eq 'spot') { $SpotMaxPrice } else { $OnDemandPriceUsd }
if ($hourly -le 0 -or $hourly * $MaxRuntimeHours -gt $SessionComputeCapUsd) { Add-Check cost FAIL 'Session compute allowance exceeded' }
else { Add-Check cost PASS 'Estimated maximum session compute cost within allowance; other AWS costs excluded' }
$checks | Format-Table -AutoSize | Out-Host
if ($ReportPath) {
    $checks | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $ReportPath -Encoding utf8
}
if ($checks.status -contains 'FAIL') { exit 1 }
$mandatory = @('account','instance','memory','offering','quota','subnet','ami','profile','profile_least_privilege','termination_role','launch_dry_run')
$mandatory += $(if ($PurchaseOption -eq 'spot') { 'spot_price' } else { 'on_demand_price' })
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
