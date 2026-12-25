#Requires -Version 7.0
# PowerShell 7+. Unified operator interface for the local agent -> SSM -> AWS GPU workflow.
# Wraps the existing lifecycle scripts; adds no new AWS permissions and never retries a paid apply.
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Position = 0)]
    [ValidateSet('help','status','preflight','plan','start','resume','connect','wait','verify','claude','stop','models','diagnostics','launch-diagnostics','routing-check','orphans','work')]
    [string]$Command = 'help',
    # Private configuration (never in Git). See docs/operations.md.
    [string]$Config = (Join-Path $HOME '.sec-ai-eval/llm.config.json'),
    # Model profile name: <modelsDir>/<Model>.tfvars.json. Defaults to config defaultModel.
    [string]$Model,
    [ValidateSet('on','off')][string]$Compute,
    [ValidateRange(1024,65535)][int]$LocalPort,
    [switch]$AcknowledgeUnverifiedChecks,
    [switch]$FullCheck,
    [switch]$Remote,
    [switch]$Yes,
    # Second, explicit gate for a profile with purchase_option = on-demand (start/resume only).
    [switch]$AllowOnDemand,
    # start/resume: permit a profile whose context Claude Code refuses (API-only or evaluation use).
    [switch]$AllowSmallContext,
    # start: permit a new deployment although project-tagged resources exist without local state.
    [switch]$AllowSecondDeployment,
    # routing-check: verify an independently installed persistent program-specific firewall block.
    [switch]$EnforceOutboundBlock,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
. (Join-Path $Root 'client-limits.ps1')

# Terminals opened before a tool was installed keep a stale PATH. If the Session Manager
# plugin is missing, append any persisted Machine/User PATH entries this process lacks
# (child scripts and 'aws ssm start-session' inherit it). Nothing is written back.
if ($IsWindows -and -not (Get-Command session-manager-plugin -ErrorAction SilentlyContinue)) {
    $current = @($env:Path -split ';' | Where-Object { $_ })
    $persisted = @([Environment]::GetEnvironmentVariable('Path','Machine'), [Environment]::GetEnvironmentVariable('Path','User')) -join ';'
    $missing = @($persisted -split ';' | Where-Object { $_ -and $current -notcontains $_ } | Select-Object -Unique)
    if ($missing.Count -gt 0) { $env:Path = (@($current) + $missing) -join ';' }
}

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }
function Fail([string]$Text) { Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

function Show-Help {
@"
Usage: llm.ps1 <command> [-Model NAME] [-Config PATH] [options]

Daily workflow (from any directory):
  llm.ps1 status                 Read-only EC2/EBS/SSM state vs Terraform state
  llm.ps1 start  [-Model NAME]   Preflight -> reviewed plan -> typed confirmation -> apply (paid)
  llm.ps1 connect                SSM tunnel with keepalive (keep this terminal open)
  llm.ps1 claude [-- claude args] In another terminal, from the assessment workspace
  llm.ps1 stop                   Reviewed plan -> confirmation -> terminate compute, keep model EBS

The same in one terminal, from the assessment workspace:
  llm.ps1 work [-Model NAME] [-- claude args]
                                 start if needed (still asks for START), open the tunnel, wait for the
                                 model, run Claude Code, close the tunnel, then offer to stop compute

Other:
  llm.ps1 resume [-Model NAME]   Like start, but requires existing retained storage
  -AllowOnDemand                 start/resume: required for a profile with purchase_option = on-demand
  -AllowSmallContext             start/resume: accept a context Claude Code refuses (API/evaluation only)
  -AllowSecondDeployment         start: accept existing project resources that are not in local state
  -Model auto                    start/resume/preflight/plan: pick the cheapest eligible profile from
                                 config autoCandidates (current Spot price <= profile max, placement
                                 score >= autoMinPlacementScore, vCPUs within Spot quota)
  llm.ps1 preflight              Read-only AWS/model/cost checks for the selected model
  llm.ps1 plan -Compute on|off   Save and summarize a plan without applying it
  llm.ps1 wait                   Wait for inference readiness and runtime identity
  llm.ps1 verify [-FullCheck]    Full synthetic API compatibility suite (no Claude launch)
  llm.ps1 models                 List private model profiles and the deployed model
  llm.ps1 diagnostics [-Remote]  Local tool/tunnel/identity checks; -Remote adds guest logs via SSM
  llm.ps1 orphans                Read-only list of project-tagged AWS resources missing from local state
  llm.ps1 launch-diagnostics     Read-only: why the last guest shut down, and recent RunInstances errors
  llm.ps1 routing-check [-EnforceOutboundBlock]  Tool-less Claude CLI request with connection capture;
                                 use claude-firewall.ps1 -Action Install separately as administrator;
                                 writes private/routing-evidence/<utc>.json for routingEvidenceRef

Paid operations always show the reviewed plan and require typing START. stop accepts -Yes.
Nothing is relaunched automatically after failure, Spot interruption or deadline.
"@ | Write-Host
}

function Get-Config {
    if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
        Fail "Private config not found: $Config. Copy docs/llm.config.example.json there and fill in approved values."
    }
    $c = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
    foreach ($k in 'expectedAccountId','profile','infraVarFile','modelsDir') {
        if (-not $c.$k) { Fail "Config field '$k' is required" }
    }
    if ($c.expectedAccountId -notmatch '^[0-9]{12}$') { Fail 'expectedAccountId must be a 12-digit account ID' }
    if (-not (Test-Path -LiteralPath $c.infraVarFile -PathType Leaf)) { Fail "infraVarFile not found: $($c.infraVarFile)" }
    if (-not $LocalPort) { $script:LocalPort = if ($c.localPort) { [int]$c.localPort } else { 8080 } }
    return $c
}

# Pure selection over operator-approved candidates (unit-tested offline). A row is eligible only
# with a valid quote at or below its profile's max price, a known placement score at or above
# the minimum, and vCPUs within the Spot quota. Cheapest wins; ties go to the higher score.
function Select-AutoCandidate($Rows, [int]$MinScore, [bool]$RequireClientContext = $false) {
    foreach ($r in $Rows) {
        $r | Add-Member -NotePropertyName Reason -NotePropertyValue '' -Force
        if ($r.Market -eq 'on-demand') { $r.Reason = 'on-demand is never auto-selected' }
        elseif ($RequireClientContext -and -not (Get-ClaudeContextLimits $r.Context).Fits) { $r.Reason = 'context too small for Claude Code' }
        elseif ($null -eq $r.Price) { $r.Reason = 'no Spot quote' }
        elseif ($r.Price -gt $r.MaxPrice) { $r.Reason = 'price above profile max' }
        elseif ($null -eq $r.Score) { $r.Reason = 'placement score unavailable' }
        elseif ($r.Score -lt $MinScore) { $r.Reason = "placement score below $MinScore" }
        elseif ($r.VCpus -gt $r.QuotaVCpus) { $r.Reason = 'vCPUs exceed Spot quota' }
        else { $r.Reason = 'eligible' }
    }
    return @($Rows | Where-Object Reason -eq 'eligible' | Sort-Object @{ Expression = 'Price' }, @{ Expression = 'Score'; Descending = $true }) | Select-Object -First 1
}

function Select-AutoModel($c) {
    $names = @($c.autoCandidates | Where-Object { $_ })
    if ($names.Count -eq 0) { Fail 'Config autoCandidates (approved model profile names) is required for -Model auto' }
    $minScore = if ($c.autoMinPlacementScore) { [int]$c.autoMinPlacementScore } else { 5 }
    $infra = Read-TfVars $c.infraVarFile
    $az = Get-AuthorizedAz $infra
    $aws = @('--region','eu-north-1','--profile',$c.profile,'--output','json','--no-cli-pager')
    $identity = aws sts get-caller-identity @aws | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $identity.Account -ne $c.expectedAccountId) { Fail 'Cannot verify approved AWS account' }
    $azId = ((aws ec2 describe-availability-zones --zone-names $az @aws | ConvertFrom-Json).AvailabilityZones | Select-Object -First 1).ZoneId
    $quota = [int](aws service-quotas get-service-quota --service-code ec2 --quota-code L-3819A6DF @aws | ConvertFrom-Json).Quota.Value
    $rows = foreach ($name in $names) {
        $script:Model = $name
        $m = Get-Content -LiteralPath (Get-ModelVarFile $c) -Raw | ConvertFrom-Json
        [pscustomobject]@{ Profile = $name; Type = [string](Get-Setting $infra $m 'instance_type' 'g7.4xlarge')
            Market = [string](Get-Setting $infra $m 'purchase_option' 'spot')
            MaxPrice = [double](Get-Setting $infra $m 'spot_max_price' 0.60); Price = $null; Score = $null; VCpus = 0; QuotaVCpus = $quota; Context = $m.context_size }
    }
    $script:Model = 'auto'
    $types = @($rows.Type | Select-Object -Unique)
    $vcpus = @{}; (aws ec2 describe-instance-types --instance-types $types @aws | ConvertFrom-Json).InstanceTypes | ForEach-Object { $vcpus[$_.InstanceType] = [int]$_.VCpuInfo.DefaultVCpus }
    $now = [datetime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    $history = (aws ec2 describe-spot-price-history --instance-types $types --availability-zone $az --product-descriptions Linux/UNIX --start-time $now @aws | ConvertFrom-Json).SpotPriceHistory
    $scores = @{}
    foreach ($t in $types) {
        $PSNativeCommandUseErrorActionPreference = $false
        $raw = aws ec2 get-spot-placement-scores --instance-types $t --target-capacity 1 --single-availability-zone --region-names eu-north-1 @aws 2>$null
        if ($LASTEXITCODE -eq 0) { $s = ($raw | ConvertFrom-Json).SpotPlacementScores | Where-Object AvailabilityZoneId -eq $azId | Select-Object -First 1; if ($s) { $scores[$t] = [int]$s.Score } }
    }
    foreach ($r in $rows) {
        $r.VCpus = $vcpus[$r.Type]
        $q = $history | Where-Object InstanceType -eq $r.Type | Sort-Object { [datetimeoffset]$_.Timestamp } -Descending | Select-Object -First 1
        if ($q) { $r.Price = [double]::Parse($q.SpotPrice, [Globalization.CultureInfo]::InvariantCulture) }
        if ($scores.ContainsKey($r.Type)) { $r.Score = $scores[$r.Type] }
    }
    $pick = Select-AutoCandidate $rows $minScore (-not $AllowSmallContext)
    $rows | Format-Table Profile, Type, Context, Price, MaxPrice, Score, VCpus, Reason -AutoSize | Out-Host
    Write-Host "Placement score is AWS's 1-10 likelihood estimate for $az, not a capacity guarantee; Spot quota $quota vCPU."
    if (-not $pick) { Fail 'No eligible candidate now. Nothing launched; retry later or review autoCandidates.' }
    Write-Host "Selected: $($pick.Profile) ($($pick.Type), USD $($pick.Price)/h, score $($pick.Score)). It is not replaced by another candidate if the launch fails." -ForegroundColor Green
    return $pick.Profile
}

function Get-ModelVarFile($c) {
    $name = if ($Model) { $Model } else { $c.defaultModel }
    if (-not $name) { Fail 'No model selected: pass -Model or set defaultModel in config' }
    if ($name -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$') { Fail 'Invalid model profile name' }
    $path = Join-Path $c.modelsDir ($name + '.tfvars.json')
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Fail "Model profile not found: $path (see llm.ps1 models)" }
    return $path
}

# Minimal reader for simple 'key = value' tfvars lines (strings, numbers, bools).
function Read-TfVars([string]$Path) {
    $vars = @{}
    foreach ($line in Get-Content -LiteralPath $Path) {
        $l = ($line -replace '\s+#.*$','').Trim()
        if (-not $l -or $l.StartsWith('#')) { continue }
        if ($l -match '^([a-z_][a-z0-9_]*)\s*=\s*"([^"]*)"$') { $vars[$Matches[1]] = $Matches[2] }
        elseif ($l -match '^([a-z_][a-z0-9_]*)\s*=\s*(true|false)$') { $vars[$Matches[1]] = ($Matches[2] -eq 'true') }
        elseif ($l -match '^([a-z_][a-z0-9_]*)\s*=\s*([0-9.]+)$') { $vars[$Matches[1]] = $Matches[2] }
    }
    return $vars
}

function Get-AuthorizedAz($infra) {
    if ($infra.ContainsKey('authorized_az')) { return $infra['authorized_az'] }
    return 'eu-north-1a'
}

function Get-Setting($infra, $model, [string]$Name, $Default) {
    if ($model.PSObject.Properties.Name -contains $Name) { return $model.$Name }
    if ($infra.ContainsKey($Name)) { return $infra[$Name] }
    return $Default
}

function Get-TerraformVarArgs($c, [string]$ModelFile, [bool]$ComputeOn) {
    $tfVarArgs = @("-var-file=$($c.infraVarFile)")
    if ($ModelFile) { $tfVarArgs += "-var-file=$ModelFile" }
    # Command-line -var values take precedence over var files.
    $infra = Read-TfVars $c.infraVarFile
    $az = Get-AuthorizedAz $infra
    # Infrastructure identity and placement are operator-owned, not model-profile overrides.
    $tfVarArgs += @("-var=expected_account_id=$($c.expectedAccountId)", "-var=aws_profile=$($c.profile)",
        "-var=authorized_az=$az", "-var=subnet_id=$($infra['subnet_id'])", "-var=ssm_instance_profile=$($infra['ssm_instance_profile'])",
        "-var=termination_role=$($infra['termination_role'])")
    if ($ComputeOn) {
        if (-not $c.amiId -or $c.amiId -notmatch '^ami-[a-f0-9]{8,17}$') { Fail 'Config amiId (immutable, reviewed AMI ID) is required for compute' }
        $tfVarArgs += "-var=ami_id=$($c.amiId)"
    }
    $tfVarArgs += "-var=compute_enabled=$($ComputeOn.ToString().ToLowerInvariant())"
    return $tfVarArgs
}

function Test-StatePresent { Test-Path -LiteralPath (Join-Path $Root 'terraform.tfstate') -PathType Leaf }

function Get-Outputs {
    if (-not (Test-StatePresent)) { return $null }
    $raw = terraform "-chdir=$Root" output -json
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot read Terraform outputs' }
    return ($raw | ConvertFrom-Json)
}

function Invoke-Status($c, [switch]$Quiet) {
    if (-not (Test-StatePresent)) {
        if (-not $Quiet) { Write-Host 'status: NO_STATE (nothing deployed from this checkout; first start creates storage and compute)' }
        return 'NO_STATE'
    }
    $json = & (Join-Path $Root 'status.ps1') -ExpectedAccountId $c.expectedAccountId -Profile $c.profile -AuthorizedAz (Get-AuthorizedAz (Read-TfVars $c.infraVarFile)) -Json
    $s = ($json | Out-String | ConvertFrom-Json)
    if (-not $Quiet) {
        $s | Format-List | Out-Host
        if ($s.outside_deadline_utc) {
            # main.tf sets the outside deadline 30 minutes after the guest's own.
            $ends = [datetime]::SpecifyKind([datetime]$s.outside_deadline_utc, 'Utc').AddMinutes(-30)
            Write-Host ("This session ends by itself at about {0:HH:mm} local time, in {1} minutes. Save your work before that." -f $ends.ToLocalTime(), [Math]::Max(0, [int]($ends - [datetime]::UtcNow).TotalMinutes))
        }
        if (@($s.external_deadline, $s.external_health) | Where-Object { $_ -in @('MISSING','unknown') }) {
            Write-Warning 'Termination from outside the guest is not confirmed; only the timers inside the guest limit the cost. Run llm.ps1 stop if you do not need the instance.'
        }
        if (-not (Test-StateBackedUp $c)) { Write-Warning "The current Terraform state has no copy in $(Get-StateBackupDir $c). The next start or stop makes one." }
    }
    return $s.status
}

function Get-RetainedResources {
    if (-not (Test-StatePresent)) { return @{} }
    # Inspect local Terraform state only; do not print JSON (may contain sensitive values).
    $raw = terraform "-chdir=$Root" show -json
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot inspect local Terraform state; reconcile before launch' }
    $state = $raw | ConvertFrom-Json
    $resources = @{}
    foreach ($r in $state.values.root_module.resources) {
        if ($r.address -eq 'aws_security_group.llm') { $resources.SecurityGroupId = $r.values.id }
        if ($r.address -eq 'aws_ebs_volume.models') { $resources.RetainedVolumeId = $r.values.id }
    }
    return $resources
}

# Read-only inventory by the provider's default Project tag. Any failed query stops the caller:
# an incomplete inventory must not be mistaken for an empty account.
function Get-ProjectResources($c, [string[]]$Types = @('instance','volume','snapshot','security-group','launch-template','schedule','alarm')) {
    $aws = @('--region','eu-north-1','--profile',$c.profile,'--output','json','--no-cli-pager')
    $identity = aws sts get-caller-identity @aws | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $identity.Account -ne $c.expectedAccountId) { Fail 'Cannot verify approved AWS account' }
    $tag = 'Name=tag:Project,Values=sec-ai-eval-infra'
    foreach ($type in $Types) {
        $query = switch ($type) {
            'instance'        { @('ec2','describe-instances','--filters',$tag,'Name=instance-state-name,Values=pending,running,stopping,stopped') }
            'volume'          { @('ec2','describe-volumes','--filters',$tag) }
            'snapshot'        { @('ec2','describe-snapshots','--owner-ids','self','--filters',$tag) }
            'security-group'  { @('ec2','describe-security-groups','--filters',$tag) }
            'launch-template' { @('ec2','describe-launch-templates','--filters',$tag) }
            # Schedules have no tags, so both are found by the name prefix used in main.tf.
            'schedule'        { @('scheduler','list-schedules','--name-prefix','sec-ai-eval-') }
            'alarm'           { @('cloudwatch','describe-alarms','--alarm-name-prefix','sec-ai-eval-') }
            default           { Fail "Unknown resource type: $type" }
        }
        $raw = aws @query @aws
        if ($LASTEXITCODE -ne 0) { Fail "Cannot list project resources ($type); inventory incomplete" }
        $r = $raw | ConvertFrom-Json
        switch ($type) {
            'instance'        { $r.Reservations.Instances | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.InstanceId; State = $_.State.Name; Detail = "$($_.InstanceType) $($_.Placement.AvailabilityZone)" } } }
            'volume'          { $r.Volumes | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.VolumeId; State = $_.State; Detail = "$($_.Size) GiB $($_.AvailabilityZone)" } } }
            'snapshot'        { $r.Snapshots | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.SnapshotId; State = $_.State; Detail = "$($_.VolumeSize) GiB source" } } }
            'security-group'  { $r.SecurityGroups | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.GroupId; State = 'n/a'; Detail = 'not billed' } } }
            'launch-template' { $r.LaunchTemplates | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.LaunchTemplateId; State = 'n/a'; Detail = 'not billed' } } }
            'schedule'        { $r.Schedules | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = "$($_.GroupName)/$($_.Name)"; State = $_.State; Detail = 'terminates one instance' } } }
            'alarm'           { $r.MetricAlarms | Where-Object { $_ } | ForEach-Object { [pscustomobject]@{ Type = $type; Id = $_.AlarmName; State = $_.StateValue; Detail = 'terminates one instance' } } }
        }
    }
}

function Get-ManagedResourceIds {
    if (-not (Test-StatePresent)) { return @() }
    $raw = terraform "-chdir=$Root" show -json
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot inspect local Terraform state' }
    foreach ($r in ($raw | ConvertFrom-Json).values.root_module.resources) {
        if ($r.mode -ne 'managed') { continue }
        $r.values.id
        # The root volume is tagged like the instance but is not a resource of its own.
        if ($r.type -eq 'aws_instance') { $r.values.root_block_device | ForEach-Object { $_.volume_id } }
    }
}

function Select-UnmanagedResources($Found, $ManagedIds) {
    return @($Found | Where-Object { $_ -and $_.Id -notin @($ManagedIds) })
}

function Invoke-Orphans($c) {
    $unmanaged = Select-UnmanagedResources (Get-ProjectResources $c) (Get-ManagedResourceIds)
    if ($unmanaged.Count -eq 0) { Write-Host 'No project-tagged resources outside local Terraform state (eu-north-1).'; return 0 }
    $unmanaged | Format-Table Type, Id, State, Detail -AutoSize | Out-Host
    Write-Warning 'These resources are not in this checkout''s state. They may belong to another checkout. Nothing was changed; review before removing anything.'
    return 1
}

function Invoke-Preflight($c, [string]$ModelFile) {
    $infra = Read-TfVars $c.infraVarFile
    $m = Get-Content -LiteralPath $ModelFile -Raw | ConvertFrom-Json
    if (-not $c.amiId) { Fail 'Config amiId is required for preflight' }
    $p = @{
        Profile = $c.profile; ExpectedAccountId = $c.expectedAccountId
        SubnetId = $infra['subnet_id']; InstanceProfile = $infra['ssm_instance_profile']; AmiId = $c.amiId
        AuthorizedAz = (Get-AuthorizedAz $infra); TerminationRole = [string]$infra['termination_role']
        ModelUrl = $m.model_url; ModelSha256 = $m.model_sha256; Image = $m.llama_image
        ModelParts = @($m.model_parts | Where-Object { $_ })
        ModelSizeBytes = [long]$m.model_size_bytes; MinHostRamMib = [int]$m.min_host_ram_mib; MinGpuVramMib = [int]$m.min_gpu_vram_mib
        InstanceType = (Get-Setting $infra $m 'instance_type' 'g7.4xlarge')
        ModelsDiskGiB = [int](Get-Setting $infra $m 'models_disk_gib' 200)
        SpotMaxPrice = [double](Get-Setting $infra $m 'spot_max_price' 0.60)
        PurchaseOption = [string](Get-Setting $infra $m 'purchase_option' 'spot')
        OnDemandPriceUsd = $(if ((Get-Setting $infra $m 'on_demand_price_usd' '') -as [double]) { [double](Get-Setting $infra $m 'on_demand_price_usd' '') } else { 0 })
        MaxRuntimeHours = [int](Get-Setting $infra $m 'max_runtime_hours' 8)
        SessionComputeCapUsd = [double](Get-Setting $infra $m 'session_compute_cap_usd' 5)
    }
    $retained = Get-RetainedResources
    foreach ($key in $retained.Keys) { $p[$key] = $retained[$key] }
    if ((Get-Setting $infra $m 'associate_public_ip' $false) -eq $true) { $p.AssociatePublicIp = $true }
    if ($AcknowledgeUnverifiedChecks) { $p.AcknowledgeUnverifiedChecks = $true }
    & (Join-Path $Root 'preflight.ps1') @p | Out-Host
    return [int]$LASTEXITCODE
}

function New-ReviewedPlan($c, [string]$ModelFile, [bool]$ComputeOn) {
    $dir = Join-Path $Root 'private/plans'
    $null = New-Item -ItemType Directory -Force -Path $dir
    $file = Join-Path $dir ("{0}-{1}.tfplan" -f [datetime]::UtcNow.ToString('yyyyMMddTHHmmssZ'), $(if ($ComputeOn) { 'start' } else { 'stop' }))
    $tfArgs = @("-chdir=$Root",'plan','-input=false','-no-color',"-out=$file") + (Get-TerraformVarArgs $c $ModelFile $ComputeOn)
    Write-Step "terraform plan (compute=$(if ($ComputeOn) {'on'} else {'off'}))"
    terraform @tfArgs | Out-Host
    if ($LASTEXITCODE -ne 0) { Fail 'terraform plan failed; nothing applied' }
    $plan = terraform "-chdir=$Root" show -json $file | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot read saved plan' }
    $changes = @($plan.resource_changes | Where-Object { -not ($_.change.actions.Count -eq 1 -and $_.change.actions[0] -eq 'no-op') })
    $problems = [System.Collections.Generic.List[string]]::new()
    # Everything that exists only while compute is on.
    $computeTypes = @('aws_instance','aws_volume_attachment','aws_launch_template','aws_scheduler_schedule','aws_cloudwatch_metric_alarm')
    foreach ($rc in $changes) {
        $acts = $rc.change.actions -join ','
        Write-Host ("  {0,-16} {1}" -f $acts, $rc.address)
        if ($rc.type -eq 'aws_ebs_volume' -and $rc.change.actions -contains 'delete') { $problems.Add("model volume would be deleted/replaced: $($rc.address)") }
        if ($rc.type -eq 'aws_ebs_volume' -and $rc.change.actions -contains 'update') { $problems.Add("model volume would be modified: $($rc.address)") }
        if ($ComputeOn -and $rc.change.actions -contains 'delete' -and $rc.type -notin $computeTypes) { $problems.Add("unexpected deletion: $($rc.address)") }
        if (-not $ComputeOn -and $rc.change.actions -contains 'create') { $problems.Add("stop plan would create: $($rc.address)") }
        if (-not $ComputeOn -and $rc.change.actions -contains 'delete' -and $rc.type -notin $computeTypes) { $problems.Add("stop plan would delete: $($rc.address)") }
    }
    if ($changes.Count -eq 0) { Write-Host '  (no changes)' }
    if ($problems.Count -gt 0) {
        $problems | ForEach-Object { Write-Host "  UNSAFE: $_" -ForegroundColor Red }
        Fail "Plan rejected by safety review; saved for inspection: $file"
    }
    return [pscustomobject]@{ File = $file; Changes = $changes.Count; Plan = $plan }
}

function Confirm-Paid([string]$Word, [string]$Summary, [switch]$AllowYes) {
    Write-Host $Summary -ForegroundColor Yellow
    if ($AllowYes -and $Yes) { return }
    $answer = Read-Host "Type $Word to apply this exact saved plan (anything else aborts)"
    if ($answer -cne $Word) { Fail 'Not confirmed; nothing applied' }
}

# The Spot price check and the outside deadline both date from the moment the plan was made.
function Assert-FreshPlan([string]$File, [int]$Minutes = 15) {
    if ((Get-Item -LiteralPath $File).LastWriteTimeUtc -lt [datetime]::UtcNow.AddMinutes(-$Minutes)) {
        Fail "The reviewed plan is older than $Minutes minutes; nothing applied. Run start again."
    }
}

# Terraform state is one local file. Keep a dated copy of every version; nothing is deleted here.
function Get-StateBackupDir($c) {
    if ($c.stateBackupDir) { return [string]$c.stateBackupDir }
    return (Join-Path $HOME '.sec-ai-eval/state-backups')
}

function Test-StateBackedUp($c) {
    $state = Get-Item -LiteralPath (Join-Path $Root 'terraform.tfstate')
    $hash = (Get-FileHash -LiteralPath $state.FullName).Hash
    $copies = @(Get-ChildItem -LiteralPath (Get-StateBackupDir $c) -Filter '*.tfstate' -File -ErrorAction SilentlyContinue | Where-Object Length -eq $state.Length)
    return [bool]($copies | Where-Object { (Get-FileHash -LiteralPath $_.FullName).Hash -eq $hash } | Select-Object -First 1)
}

function Backup-State($c) {
    if (-not (Test-StatePresent) -or (Test-StateBackedUp $c)) { return }
    $dir = Get-StateBackupDir $c
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $target = Join-Path $dir ('terraform-' + [datetime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ') + '.tfstate')
    Copy-Item -LiteralPath (Join-Path $Root 'terraform.tfstate') -Destination $target
    if (-not (Test-StateBackedUp $c)) { throw 'State backup does not match the current state' }
}

function Get-LaunchFailureClass([string]$Text) {
    switch -Regex ($Text) {
        'InsufficientInstanceCapacity|capacity-not-available' { return 'CAPACITY_UNAVAILABLE' }
        'SpotMaxPriceTooLow|price-too-low' { return 'PRICE_ABOVE_LIMIT' }
        'MaxSpotInstanceCountExceeded|VcpuLimitExceeded|InstanceLimitExceeded' { return 'QUOTA_EXCEEDED' }
        'UnauthorizedOperation|AccessDenied' { return 'AUTHORIZATION_DENIED' }
        'RequestLimitExceeded|Throttl' { return 'THROTTLED' }
        default { return 'UNKNOWN' }
    }
}

# The guest writes a short reason to the EC2 console before it powers off (report.sh in
# prepare.sh.tftpl). EC2 keeps terminated instances and their console for about an hour.
function Show-GuestReason([string[]]$AwsArgs, [string]$TerminationRole = '') {
    $found = aws ec2 describe-instances --filters 'Name=tag:Project,Values=sec-ai-eval-infra' @AwsArgs | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Write-Warning 'Cannot list project instances; guest reason unavailable.'; return }
    $latest = $found.Reservations.Instances | Where-Object { $_ } | Sort-Object LaunchTime -Descending | Select-Object -First 1
    if (-not $latest) { Write-Host 'Guest reason: no recent project instance found.'; return }
    Show-EndCause $latest $TerminationRole $AwsArgs
    # Boot output is not valid text in every Windows code page; without this the AWS CLI stops
    # halfway (live, 2026-12-24).
    $previous = $env:PYTHONUTF8
    try {
        $env:PYTHONUTF8 = '1'
        $console = aws ec2 get-console-output --latest --instance-id $latest.InstanceId @AwsArgs | ConvertFrom-Json
    } finally { $env:PYTHONUTF8 = $previous }
    if ($LASTEXITCODE -ne 0) { Write-Warning 'Console output unavailable (needs ec2:GetConsoleOutput).'; return }
    $lines = @([regex]::Matches([string]$console.Output, 'LLM-REASON ([\x20-\x7e]{1,200})') | ForEach-Object { $_.Groups[1].Value })
    # At its start a guest repeats what the one before it left on the model disk.
    $before = @([regex]::Matches([string]$console.Output, 'LLM-PREVIOUS ([\x20-\x7e]{1,200})') | ForEach-Object { $_.Groups[1].Value })
    if ($before.Count) {
        Write-Host 'Reason that the guest before it left on the model disk (UTC time first):'
        $before | Select-Object -Last 20 | ForEach-Object { Write-Host "  $_" }
    }
    if (-not $lines.Count -and $latest.State.Name -in @('pending','running')) {
        Write-Host "$($latest.InstanceId) is $($latest.State.Name), so it has no shutdown reason."
        return
    }
    Write-Host "Guest reason for $($latest.InstanceId) ($($latest.State.Name)):"
    if ($lines.Count) { $lines | Select-Object -Last 20 | ForEach-Object { Write-Host "  $_" } }
    else {
        # AWS keeps a copy from some moment, which can be older than the shutdown (23 minutes, live 2026-12-25).
        $copied = if ($console.Timestamp) { ([datetime]$console.Timestamp).ToUniversalTime().ToString('HH:mm:ssZ') } else { 'an unknown time' }
        Write-Host "  none in the console copy that AWS made at $copied. A copy older than the shutdown cannot contain the reason; it may be updated later."
        Write-Host '  A guest that shuts itself down also leaves the reason on the model disk. After the next start, this command and diagnostics -Remote show it.'
    }
}

# The guest shuts itself down when the two-minute notice arrives, so EC2 reports a normal guest
# shutdown. Only the Spot request knows about the interruption (live, 2026-12-25).
function Get-SpotCause([string]$Code) {
    switch -Regex ($Code) {
        '^instance-terminated-by-experiment$' { return 'a Spot interruption sent by an AWS FIS experiment' }
        '^(marked-for-termination|instance-terminated-(by-price|no-capacity|capacity-oversubscribed|launch-group-constraint))$' { return "AWS took the Spot capacity back ($Code)" }
    }
}

# Who ended an instance. EC2 names a shutdown from inside and a Spot interruption; anything else is a
# TerminateInstances call, and CloudTrail knows the caller.
function Get-EndCause($Instance, $Events, [string]$TerminationRole) {
    switch -Wildcard ([string]$Instance.StateReason.Code) {
        'Client.InstanceInitiatedShutdown' { return 'the guest shut itself down (its own deadline, idle limit or a failed start; see the guest reason)' }
        'Server.SpotInstance*' { return 'AWS took the Spot capacity back' }
    }
    $call = @($Events | Where-Object { -not $_.errorCode -and @($_.requestParameters.instancesSet.items.instanceId) -contains $Instance.InstanceId }) |
        Sort-Object eventTime | Select-Object -First 1
    if (-not $call) { return 'a TerminateInstances call, not yet visible in CloudTrail (it can take 15 minutes)' }
    $role = [string]$call.userIdentity.sessionContext.sessionIssuer.userName
    $at = ([datetime]$call.eventTime).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ssZ')
    if ($TerminationRole -and $role -ceq $TerminationRole) { return "the AWS schedule at $at; the guest had missed its own deadline" }
    if ($role -like 'AWSServiceRoleForCloudWatch*') { return "the hung-guest alarm at $at; the guest had stopped answering" }
    $name = $role ? "role $role" : "$($call.userIdentity.type) $($call.userIdentity.userName)".Trim()
    return "$name at $at (llm.ps1 stop, or someone else with access to the account)"
}

function Show-EndCause($Instance, [string]$TerminationRole, [string[]]$AwsArgs) {
    if ($Instance.State.Name -notin @('shutting-down','terminated')) { return }
    if ($Instance.SpotInstanceRequestId) {
        $code = aws ec2 describe-spot-instance-requests --spot-instance-request-ids $Instance.SpotInstanceRequestId --query 'SpotInstanceRequests[0].Status.Code' @AwsArgs | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0) { Write-Warning 'Spot request unavailable; a Spot interruption can look like a normal guest shutdown.' }
        elseif ($cause = Get-SpotCause $code) { Write-Host "Ended by: $cause"; return }
    }
    $since = ([datetime]$Instance.LaunchTime).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $found = aws cloudtrail lookup-events --lookup-attributes AttributeKey=EventName,AttributeValue=TerminateInstances --start-time $since @AwsArgs | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Write-Warning 'CloudTrail lookup failed; cannot tell who ended the instance.'; return }
    $events = @($found.Events | Where-Object { $_ } | ForEach-Object { $_.CloudTrailEvent | ConvertFrom-Json })
    Write-Host "Ended by: $(Get-EndCause $Instance $events $TerminationRole)"
}

function Invoke-LaunchDiagnostics($c) {
    $awsArgs = @('--region','eu-north-1','--profile',$c.profile,'--output','json','--no-cli-pager')
    $identity = aws sts get-caller-identity @awsArgs | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $identity.Account -ne $c.expectedAccountId) { Fail 'Cannot verify approved AWS account' }
    $infra = Read-TfVars $c.infraVarFile
    Show-GuestReason $awsArgs $infra['termination_role']
    $m = Get-Content -LiteralPath (Get-ModelVarFile $c) -Raw | ConvertFrom-Json
    $type = Get-Setting $infra $m 'instance_type' 'g7.4xlarge'
    $since = [datetime]::UtcNow.AddMinutes(-60).ToString('yyyy-MM-ddTHH:mm:ssZ')
    $events = aws cloudtrail lookup-events --lookup-attributes AttributeKey=EventName,AttributeValue=RunInstances --start-time $since @awsArgs | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Fail 'CloudTrail lookup failed; inspect permissions' }
    $matches = @($events.Events | ForEach-Object {
        $event = $_.CloudTrailEvent | ConvertFrom-Json
        $req = $event.requestParameters
        $subnets = @($req.subnetId) + @($req.networkInterfaceSet.items | ForEach-Object { $_.subnetId })
        $types = @($req.instanceType) + @($req.instancesSet.items | ForEach-Object { $_.instanceType })
        if ($event.recipientAccountId -eq $c.expectedAccountId -and $event.errorCode -and $types -contains $type -and $subnets -contains $infra['subnet_id'] -and $event.errorCode -notmatch 'DryRunOperation') {
            [pscustomobject]@{ Time = $event.eventTime; Category = Get-LaunchFailureClass ([string]$event.errorCode) }
        }
    })
    if ($matches.Count) { $matches | Format-Table -AutoSize | Out-Host }
    else { Write-Host 'No matching error with exact account/type/subnet found in the last hour; CloudTrail delivery or request fields may be incomplete.' }
    Write-Host 'Read-only diagnostic. No raw authorization messages or automatic retry; verify status before any new launch.'
}

function Invoke-Apply($c, [string]$PlanFile) {
    # Before the paid step: without a copy, a lost state file orphans billable resources.
    try { Backup-State $c } catch { Fail "State backup failed; nothing applied. $($_.Exception.Message)" }
    # Applies only the saved, reviewed plan. Never retried automatically.
    $PSNativeCommandUseErrorActionPreference = $false
    $classification = 'UNKNOWN'
    terraform "-chdir=$Root" apply -input=false -no-color $PlanFile 2>&1 | ForEach-Object {
        $line = [string]$_
        $category = Get-LaunchFailureClass $line
        if ($category -ne 'UNKNOWN') { $classification = $category }
        Write-Host $line
    }
    $applyExit = $LASTEXITCODE
    # Also after a failed apply, which may have created resources.
    try { Backup-State $c } catch { Write-Warning "State changed but its backup failed: $($_.Exception.Message)" }
    if ($applyExit -ne 0) {
        Write-Warning "Apply failure classification: $classification. Run llm.ps1 launch-diagnostics for recent AWS events."
        Fail 'terraform apply failed. Do not retry blindly: run llm.ps1 status and review docs/reliability.md.'
    }
}

function Wait-SsmReady($c, [int]$Minutes = 20) {
    $deadline = [datetime]::UtcNow.AddMinutes($Minutes)
    while ([datetime]::UtcNow -lt $deadline) {
        $s = Invoke-Status $c -Quiet
        Write-Host ("  {0:HH:mm:ss} status={1}" -f (Get-Date), $s)
        if ($s -eq 'SSM_READY') { return $true }
        if ($s -in @('UNSAFE','RECONCILE_REQUIRED','UNKNOWN')) { Fail "Status $s after apply; inspect with llm.ps1 status. No relaunch attempted." }
        Start-Sleep -Seconds 20
    }
    Write-Warning "SSM not ready after $Minutes minutes; inspect llm.ps1 diagnostics. Compute is still running and billable."
    return $false
}

function Invoke-Start($c, [switch]$RequireStorage) {
    $modelFile = Get-ModelVarFile $c
    $state = Invoke-Status $c
    if ($RequireStorage -and $state -ne 'STORAGE_ONLY') { Fail "resume requires STORAGE_ONLY (retained model volume, no compute); current: $state" }
    if ($state -notin @('NO_STATE','NO_STORAGE','STORAGE_ONLY')) { Fail "start requires NO_STATE, NO_STORAGE or STORAGE_ONLY; current: $state. Run llm.ps1 stop or reconcile first." }
    # Refuse before any paid step: the client launcher would reject this deployment.
    $context = [int](Get-Content -LiteralPath $modelFile -Raw | ConvertFrom-Json).context_size
    $limits = Get-ClaudeContextLimits $context
    if (-not $limits.Fits -and -not $AllowSmallContext) {
        Fail "Profile context $context is below the $($limits.Required) tokens Claude Code needs; llm.ps1 claude would refuse it. Use a 131072 profile, or -AllowSmallContext for API/evaluation use only."
    }
    # Neither state proves that AWS is empty. Do not create a second billable volume.
    if ($state -in @('NO_STATE','NO_STORAGE') -and -not $AllowSecondDeployment) {
        $existing = @(Get-ProjectResources $c @('instance','volume'))
        if ($existing.Count -gt 0) {
            $existing | Format-Table Type, Id, State, Detail -AutoSize | Out-Host
            Fail 'This checkout has no model disk in its Terraform state, but project resources already exist. Run from the checkout that holds the state, or restore it. -AllowSecondDeployment is only for a reviewed separate deployment (docs/reliability.md).'
        }
    }
    Write-Step 'preflight (read-only)'
    $pf = Invoke-Preflight $c $modelFile
    if ($pf -ne 0) { Fail "Preflight exit $pf. Resolve FAIL items; review UNKNOWN items and only then pass -AcknowledgeUnverifiedChecks." }
    $reviewed = New-ReviewedPlan $c $modelFile $true
    $infra = Read-TfVars $c.infraVarFile
    $m = Get-Content -LiteralPath $modelFile -Raw | ConvertFrom-Json
    $market = [string](Get-Setting $infra $m 'purchase_option' 'spot')
    if ($market -eq 'on-demand' -and -not $AllowOnDemand) { Fail 'This profile uses On-Demand (no Spot discount, not interruptible). Re-run with -AllowOnDemand to confirm that choice.' }
    $price = if ($market -eq 'on-demand') { [double](Get-Setting $infra $m 'on_demand_price_usd' 0) } else { [double](Get-Setting $infra $m 'spot_max_price' 0.60) }
    $hours = [int](Get-Setting $infra $m 'max_runtime_hours' 8)
    $idle = [int](Get-Setting $infra $m 'idle_timeout_minutes' 30)
    $connectedIdle = [int](Get-Setting $infra $m 'connected_idle_timeout_minutes' 120)
    $summary = @"
Paid launch review
  model profile : $([IO.Path]::GetFileNameWithoutExtension([IO.Path]::GetFileNameWithoutExtension($modelFile)))  context $($m.context_size)  sha256 $($m.model_sha256.Substring(0,12))...
  instance      : $(Get-Setting $infra $m 'instance_type' 'g7.4xlarge') $(if ($market -eq 'on-demand') { "ON-DEMAND, reviewed price `$$price/h" } else { "one-time Spot, max `$$price/h" })
  placement     : $(Get-AuthorizedAz $infra)
  create timeout: $(Get-Setting $infra $m 'instance_create_timeout_minutes' 5) min waiting for a created instance; capacity errors fail after 3 provider retries
  limits        : hard deadline ${hours}h, enforced from outside 30 min later; idle ${idle} min (${connectedIdle} min while an SSM session is open)
  max compute   : `$$([Math]::Round($price * $hours, 2)) for this launch (estimate; EBS, transfer and snapshots extra)
  plan          : $($reviewed.File) ($($reviewed.Changes) resource changes)
"@
    Confirm-Paid 'START' $summary
    Assert-FreshPlan $reviewed.File
    Invoke-Apply $c $reviewed.File
    Write-Step 'waiting for EC2, EBS attachment and SSM (read-only polling)'
    if (Wait-SsmReady $c) {
        Invoke-Status $c | Out-Null  # Shows whether both outside controls are armed.
        Write-Host 'Next: llm.ps1 connect (keep open), then in another terminal: llm.ps1 wait; llm.ps1 claude' -ForegroundColor Green
    }
}

function Invoke-Stop($c) {
    if (-not (Test-StatePresent)) { Fail 'No Terraform state; nothing to stop from this checkout' }
    # Without this, the compute-off plan would create a new billable disk.
    if ((Invoke-Status $c -Quiet) -eq 'NO_STORAGE') { Write-Host 'No model disk and no compute in state; nothing to stop.'; return }
    $reviewed = New-ReviewedPlan $c $null $false
    if ($reviewed.Changes -eq 0) { Write-Host 'Compute already disabled in state.'; Invoke-Status $c | Out-Null; return }
    Confirm-Paid 'STOP' "Terminate compute and keep the encrypted model volume. Plan: $($reviewed.File)" -AllowYes
    Invoke-Apply $c $reviewed.File
    $s = Invoke-Status $c
    if ($s -ne 'STORAGE_ONLY') { Write-Warning "Expected STORAGE_ONLY after stop; got $s. Volume detach can lag termination; rerun llm.ps1 status." }
}

function Assert-EvidenceRef($c) {
    if (-not $c.routingEvidenceRef -or [string]$c.routingEvidenceRef -notmatch '^[A-Za-z]:[\\/]' -or
        [IO.Path]::GetExtension([string]$c.routingEvidenceRef) -ine '.json') {
        Fail 'routingEvidenceRef must be an existing absolute local JSON file. Run llm.ps1 routing-check again.'
    }
}

function Invoke-Claude($c) {
    Assert-EvidenceRef $c
    # The lower-level launcher validates evidence and active firewall itself; direct invocation is not a bypass.
    $p = @{ ApprovedLocalRouting = $true; NetworkIsolationVerified = $true; RoutingEvidencePath = [string]$c.routingEvidenceRef; LocalPort = $LocalPort; ClaudeArgs = $Rest }
    if ($c.localClaudeExe) { $p.ClaudeExe = [string]$c.localClaudeExe }
    if ($c.claudeConfigDir) { $p.ClaudeConfigDir = [string]$c.claudeConfigDir }
    if ($FullCheck) { $p.FullCheck = $true }
    & (Join-Path $Root 'claude-local.ps1') @p
}

# Files on the model disk, from the guest's "MODEL-FILE <bytes> <name>" lines. Nothing is deleted.
function Get-ModelDiskReport([string]$Text, [string[]]$KnownIds) {
    foreach ($m in [regex]::Matches($Text, '(?m)^MODEL-FILE ([0-9]+) (\S+)\s*$')) {
        $name = $m.Groups[2].Value
        $used = $name -cmatch '^([a-f0-9]{64})(-[0-9]{5}-of-[0-9]{5})?[.]gguf$' -and $KnownIds -contains $Matches[1]
        [pscustomobject]@{ GiB = [Math]::Round([long]$m.Groups[1].Value / 1GB, 1); Profile = $(if ($used) { 'used' } else { 'NOT USED' }); File = $name }
    }
}

# The tunnel as a child of this console: closing the window or leaving 'work' ends it. Input comes from an empty file,
# because a shared console input would take keystrokes from Claude Code.
function Start-Tunnel($c) {
    $dir = Join-Path $Root 'private/tunnel'
    $null = New-Item -ItemType Directory -Force -Path $dir
    $none = Join-Path $dir 'no-input.txt'
    Set-Content -LiteralPath $none -Value '' -NoNewline
    $quoted = @((Join-Path $Root 'connect.ps1'), $c.profile) | ForEach-Object { "'" + ($_ -replace "'","''") + "'" }
    $command = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes("& $($quoted[0]) -Profile $($quoted[1]) -LocalPort $LocalPort"))
    return Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList @('-NoProfile','-NonInteractive','-EncodedCommand',$command) -PassThru -NoNewWindow `
        -RedirectStandardInput $none -RedirectStandardOutput (Join-Path $dir 'output.txt') -RedirectStandardError (Join-Path $dir 'errors.txt')
}

# Ending the process alone leaves the session open at AWS for 20 more minutes, and the guest counts it as a
# connected operator (live, 2026-12-25). So the session is closed there too.
function Close-Tunnel($Tunnel, $c) {
    if (-not $Tunnel.HasExited) { $Tunnel.Kill($true); $null = $Tunnel.WaitForExit(5000) }
    $PSNativeCommandUseErrorActionPreference = $false
    $text = [string](Get-Content -LiteralPath (Join-Path $Root 'private/tunnel/output.txt') -Raw -ErrorAction SilentlyContinue)
    foreach ($m in [regex]::Matches($text, 'Starting session with SessionId: ([A-Za-z0-9_.=,@+-]{1,96})')) {
        $null = aws ssm terminate-session --session-id $m.Groups[1].Value --region eu-north-1 --profile $c.profile --no-cli-pager 2>$null
        if ($LASTEXITCODE -ne 0) { Write-Warning 'The SSM session could not be closed; the instance may take longer to stop by itself when idle.' }
    }
}

function Test-LocalHealth {
    try { return (Invoke-RestMethod -Uri "http://127.0.0.1:$LocalPort/health" -NoProxy -TimeoutSec 5 -MaximumRedirection 0).status -eq 'ok' } catch { return $false }
}

# False when the model is not ready in time, is not the expected one, or the tunnel ended.
function Wait-Model($Tunnel) {
    # A process of its own, because the script ends with exit.
    $wait = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList @('-NoProfile','-File',('"' + (Join-Path $Root 'wait-ready.ps1') + '"'),'-LocalPort',$LocalPort) -PassThru -NoNewWindow
    $null = $wait.Handle  # Without it, .NET does not keep the exit code.
    while (-not $wait.WaitForExit(1000)) {
        if ($Tunnel -and $Tunnel.HasExited) { $wait.Kill($true); return $false }
    }
    return $wait.ExitCode -eq 0
}

function Invoke-Work($c) {
    Assert-EvidenceRef $c  # Before anything paid.
    if ($env:ANTHROPIC_BASE_URL -and $env:ANTHROPIC_BASE_URL.TrimEnd('/') -ne "http://127.0.0.1:$LocalPort") { Fail 'ANTHROPIC_BASE_URL points somewhere else; unset it first. Nothing started.' }
    $state = Invoke-Status $c -Quiet
    if ($state -ne 'SSM_READY') { Invoke-Start $c }
    if ((Invoke-Status $c) -ne 'SSM_READY') { Fail 'The instance is not reachable; inspect llm.ps1 status. Compute may be running and billable.' }
    $tunnel = $null
    try {
        if (Test-LocalHealth) { Write-Step 'using the tunnel that is already open' }
        else {
            Write-Step 'opening the tunnel and waiting for the model'
            $tunnel = Start-Tunnel $c
        }
        if (-not (Wait-Model $tunnel)) {
            Get-Content -LiteralPath (Join-Path $Root 'private/tunnel/errors.txt') -Tail 5 -ErrorAction SilentlyContinue | Out-Host
            Write-Warning 'The model is not reachable. Compute is still running and billable.'
        } else {
            try { Invoke-Claude $c } catch { Write-Warning $_.Exception.Message }
        }
    } finally {
        if ($tunnel) { Close-Tunnel $tunnel $c }
    }
    $null = Invoke-Status $c
    if ($Yes) { Write-Warning 'Compute is still running and billable. Run llm.ps1 stop when you are done.'; return }
    if ((Read-Host 'Type STOP to stop compute now, or press Enter to keep it running') -ceq 'STOP') { $script:Yes = $true; Invoke-Stop $c }
    else { Write-Warning 'Compute is still running and billable. Run llm.ps1 stop when you are done.' }
}

function Invoke-Models($c) {
    Write-Step "Private model profiles in $($c.modelsDir)"
    $files = @(Get-ChildItem -LiteralPath $c.modelsDir -Filter '*.tfvars.json' -File -ErrorAction SilentlyContinue)
    if ($files.Count -eq 0) { Write-Host '  (none; create with model_manager.py export, see docs/model-management.md)' }
    foreach ($f in $files) {
        $m = Get-Content -LiteralPath $f.FullName -Raw | ConvertFrom-Json
        $name = $f.Name -replace '\.tfvars\.json$',''
        $mark = if ($name -eq $c.defaultModel) { '*' } else { ' ' }
        Write-Host ("  {0} {1,-28} {2,-28} ctx {3,-6} {4:N1} GiB  gpu_layers {5}" -f $mark, $name, $m.model_filename, $m.context_size, ($m.model_size_bytes / 1GB), $m.gpu_layers)
    }
    $o = Get-Outputs
    if ($o -and $o.model_api_alias.value) {
        Write-Host "Deployed: $($o.model_source_filename.value) context $($o.model_context_size.value) ($($o.model_api_alias.value.Substring(0,18))...)"
    } else { Write-Host 'Deployed: none (compute disabled or no state)' }
}

function Invoke-Diagnostics($c) {
    Write-Step 'Local tools'
    foreach ($t in 'terraform','aws','session-manager-plugin','python','claude') {
        $cmd = Get-Command $t -ErrorAction SilentlyContinue
        Write-Host ("  {0,-24} {1}" -f $t, $(if ($cmd) { 'found' } else { 'MISSING' }))
    }
    Write-Step 'AWS / Terraform state'
    $s = Invoke-Status $c
    $o = Get-Outputs
    Write-Step "Local tunnel 127.0.0.1:$LocalPort"
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:$LocalPort/health" -NoProxy -TimeoutSec 5 -MaximumRedirection 0
        Write-Host "  /health: $($h.status)"
        if ($o -and $o.model_artifact_sha256.value) {
            python (Join-Path $Root 'compatibility_check.py') --sha256 $o.model_artifact_sha256.value --context $o.model_context_size.value --identity-only --timeout 10 --port $LocalPort | Out-Host
        }
    } catch { Write-Host '  no response (tunnel closed, server loading, or another service on this port)' }
    if ($Remote) {
        if ($s -ne 'SSM_READY') { Fail 'Remote diagnostics need SSM_READY' }
        Write-Step 'Guest diagnostics via SSM Run Command (read-only commands; requires ssm:SendCommand)'
        # Output is filtered to ASCII on the guest: AWS CLI v2 on Windows truncated the JSON
        # when systemctl printed non-ASCII status glyphs (live, 2026-11-30).
        $cmds = @('systemctl --no-pager --lines=0 status local-llm-prepare local-llm local-llm-watchdog.timer local-llm-deadline.timer',
            # '-u' and '-t' together show only entries that match both, which hid the server log.
            'journalctl --no-pager -o short-iso -n 60 _SYSTEMD_UNIT=local-llm-prepare.service + _SYSTEMD_UNIT=local-llm.service + SYSLOG_IDENTIFIER=local-llm',
            'nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv',
            'df -h /models; find /models -maxdepth 1 -type f -printf "MODEL-FILE %s %f\n"; free -m',
            'cat /var/lib/local-llm/versions; docker inspect --format "user {{.Config.User}} read-only {{.HostConfig.ReadonlyRootfs}} memory {{.HostConfig.Memory}}" local-llm; iptables -S DOCKER-USER; iptables -S INPUT',
            'cat /var/lib/local-llm/deadline; date +%s',
            'test ! -f /var/lib/local-llm/previous-shutdown || { echo "Why the guest before this one shut down (UTC time first):"; cat /var/lib/local-llm/previous-shutdown; }') | ForEach-Object { "{ $_ ; } 2>&1 | LC_ALL=C tr -cd '\11\12\40-\176' || true" }
        $paramJson = @{ commands = $cmds } | ConvertTo-Json -Compress
        $paramFile = Join-Path ([IO.Path]::GetTempPath()) ("llm-diag-" + [guid]::NewGuid().ToString('N') + '.json')
        Set-Content -LiteralPath $paramFile -Value $paramJson -Encoding utf8
        try {
            $aws = @('--region','eu-north-1','--profile',$c.profile,'--output','json','--no-cli-pager')
            $id = $o.instance_id.value
            $sent = aws ssm send-command --instance-ids $id --document-name AWS-RunShellScript --comment 'sec-ai-eval read-only diagnostics' --parameters "file://$paramFile" @aws | ConvertFrom-Json
            if ($LASTEXITCODE -ne 0) { Fail 'send-command failed (permissions?)' }
            $cid = $sent.Command.CommandId
            for ($i = 0; $i -lt 30; $i++) {
                Start-Sleep -Seconds 3
                $inv = aws ssm get-command-invocation --command-id $cid --instance-id $id @aws 2>$null | ConvertFrom-Json
                if ($inv -and $inv.Status -notin @('Pending','InProgress','Delayed')) { break }
            }
            Write-Host $inv.StandardOutputContent
            $known = @(Get-ChildItem -LiteralPath $c.modelsDir -Filter '*.tfvars.json' -File | ForEach-Object { [string](Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json).model_sha256 })
            Write-Step 'Model disk: files compared with your model profiles'
            Get-ModelDiskReport ([string]$inv.StandardOutputContent) $known | Format-Table -AutoSize | Out-Host
            if ($inv.StandardErrorContent) { Write-Host $inv.StandardErrorContent -ForegroundColor DarkYellow }
        } finally { Remove-Item -LiteralPath $paramFile -Force -ErrorAction SilentlyContinue }
    }
}

if ($Command -eq 'help') { Show-Help; exit 0 }
$cfg = Get-Config
if ($Model -eq 'auto') {
    # Read-only selection among operator-approved profiles; the selected profile then goes through
    # the unchanged preflight, reviewed plan and typed START. No fallback to another candidate.
    if ($Command -notin @('start','resume','preflight','plan')) { Fail '-Model auto applies only to start, resume, preflight and plan' }
    Write-Step 'automatic candidate selection (read-only)'
    $Model = Select-AutoModel $cfg
}
switch ($Command) {
    'status'      { $s = Invoke-Status $cfg; exit $(if ($s -in @('SSM_READY','STORAGE_ONLY','NO_STORAGE','NO_STATE')) { 0 } elseif ($s -eq 'WAIT') { 2 } else { 1 }) }
    'preflight'   { exit (Invoke-Preflight $cfg (Get-ModelVarFile $cfg)) }
    'plan'        {
        if (-not $Compute) { Fail 'plan requires -Compute on|off' }
        $on = $Compute -eq 'on'
        $mf = if ($on) { Get-ModelVarFile $cfg } else { $null }
        $r = New-ReviewedPlan $cfg $mf $on
        Write-Host "Saved reviewed plan (not applied): $($r.File)"
    }
    'start'       { Invoke-Start $cfg }
    'resume'      { Invoke-Start $cfg -RequireStorage }
    'work'        { Invoke-Work $cfg }
    'connect'     { & (Join-Path $Root 'connect.ps1') -Profile $cfg.profile -LocalPort $LocalPort; exit $LASTEXITCODE }
    'wait'        { & (Join-Path $Root 'wait-ready.ps1') -LocalPort $LocalPort; exit $LASTEXITCODE }
    'verify'      {
        & (Join-Path $Root 'wait-ready.ps1') -LocalPort $LocalPort
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & (Join-Path $Root 'claude-local.ps1') -VerifyOnly -LocalPort $LocalPort
    }
    'claude'      { Invoke-Claude $cfg }
    'routing-check' {
        & (Join-Path $Root 'wait-ready.ps1') -LocalPort $LocalPort
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $p = @{ RoutingEvidence = $true; LocalPort = $LocalPort }
        if ($EnforceOutboundBlock) { $p.EnforceOutboundBlock = $true }
        if ($cfg.localClaudeExe) { $p.ClaudeExe = [string]$cfg.localClaudeExe }
        if ($cfg.claudeConfigDir) { $p.ClaudeConfigDir = [string]$cfg.claudeConfigDir }
        & (Join-Path $Root 'claude-local.ps1') @p
    }
    'stop'        { Invoke-Stop $cfg }
    'models'      { Invoke-Models $cfg }
    'diagnostics' { Invoke-Diagnostics $cfg }
    'launch-diagnostics' { Invoke-LaunchDiagnostics $cfg }
    'orphans'     { exit (Invoke-Orphans $cfg) }
}
