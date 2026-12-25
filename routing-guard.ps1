#Requires -Version 7.0
# Shared routing guard. Dot-source only; no firewall changes on import.
function Resolve-LocalClaudeExe([string]$Path) {
    if (-not $Path) {
        $Path = (Get-Command claude -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    }
    if (-not [IO.Path]::IsPathFullyQualified($Path) -or [IO.Path]::GetExtension($Path) -ine '.exe' -or
        -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw 'Specify an approved absolute path to the native Claude executable, not a shell shim.'
    }
    return (Get-Item -LiteralPath $Path -ErrorAction Stop).FullName
}

function Get-ClaudeFirewallName([string]$Exe) {
    $bytes = [Text.Encoding]::UTF8.GetBytes($Exe.ToUpperInvariant())
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try { $hash = ([BitConverter]::ToString($algorithm.ComputeHash($bytes)) -replace '-','').ToLowerInvariant() }
    finally { $algorithm.Dispose() }
    return 'sec-ai-eval-claude-egress-' + $hash.Substring(0,24)
}

function Get-ClaudeBlockedAddresses {
    # All routable non-loopback IPv4/IPv6; :: itself is unspecified, not a remote endpoint.
    return @('0.0.0.0-126.255.255.255','128.0.0.0-255.255.255.255','::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff')
}

function ConvertTo-FirewallInterval([string]$Address) {
    # Windows may return an equivalent CIDR instead of a range. Compare numeric coverage.
    $parts = $Address.Split('-')
    if ($parts.Count -gt 2) { throw 'Unexpected firewall address syntax' }
    $cidr = $parts[0].Split('/')
    if ($cidr.Count -gt 2 -or ($parts.Count -eq 2 -and $cidr.Count -ne 1)) { throw 'Unexpected firewall address syntax' }
    $first = [Net.IPAddress]::Parse($cidr[0])
    $bytes = $first.GetAddressBytes()
    $bits = $bytes.Length * 8
    [array]::Reverse($bytes)
    $start = [bigint]::new([byte[]]($bytes + [byte]0))
    $end = $start
    if ($parts.Count -eq 2) {
        $last = [Net.IPAddress]::Parse($parts[1])
        if ($last.AddressFamily -ne $first.AddressFamily) { throw 'Mixed address families' }
        $bytes = $last.GetAddressBytes()
        [array]::Reverse($bytes)
        $end = [bigint]::new([byte[]]($bytes + [byte]0))
    } elseif ($cidr.Count -eq 2) {
        $prefix = 0
        # NetSecurity sometimes returns an IPv4 netmask, not a prefix.
        if ($cidr[1] -match '^[0-9]+$') {
            $prefix = [int]$cidr[1]
        } elseif ($bits -eq 32) {
            $mask = [Net.IPAddress]::Parse($cidr[1])
            $binary = -join ($mask.GetAddressBytes() | ForEach-Object { [Convert]::ToString($_,2).PadLeft(8,'0') })
            if ($binary -notmatch '^1*0*$') { throw 'Noncontiguous netmask' }
            $prefix = ($binary -replace '0','').Length
        } else { throw 'Invalid IPv6 prefix' }
        if ($prefix -lt 0 -or $prefix -gt $bits) { throw 'Invalid address prefix' }
        $size = [bigint]::Pow(2,($bits - $prefix))
        $start = $start - ($start % $size)
        $end = $start + $size - 1
    }
    if ($end -lt $start) { throw 'Reversed firewall range' }
    return [pscustomobject]@{ Bits=$bits; Start=$start; End=$end }
}

function Get-FirewallCoverage($Addresses) {
    $intervals = @($Addresses | ForEach-Object { ConvertTo-FirewallInterval ([string]$_) } | Sort-Object Bits,Start,End)
    $merged = [Collections.Generic.List[object]]::new()
    foreach ($row in $intervals) {
        if ($merged.Count -gt 0) {
            $last = $merged[$merged.Count-1]
            if ($last.Bits -eq $row.Bits -and $row.Start -le ($last.End + 1)) {
                if ($row.End -gt $last.End) { $last.End = $row.End }
                continue
            }
        }
        $merged.Add($row)
    }
    return @($merged | ForEach-Object { '{0}:{1}:{2}' -f $_.Bits,$_.Start,$_.End })
}

function Assert-ClaudeFirewall([string]$Exe) {
    if (-not $IsWindows) { throw 'Native Windows Firewall validation is required for this launcher.' }
    $name = Get-ClaudeFirewallName $Exe
    # ActiveStore includes the effective policy, not just locally persisted rules.
    $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction Stop)
    if ($profiles.Count -ne 3 -or @($profiles | Where-Object { [string]$_.Enabled -ne 'True' -or [string]$_.AllowLocalFirewallRules -eq 'False' }).Count) {
        throw 'Firewall disabled or local-rule merging forbidden; consult administrator. No agent launch.'
    }
    if (@(Get-Service -Name BFE,MpsSvc -ErrorAction Stop | Where-Object Status -ne 'Running').Count) {
        throw 'Windows filtering services are not running.'
    }
    $rules = @(Get-NetFirewallRule -Name $name -PolicyStore ActiveStore -ErrorAction Stop)
    if ($rules.Count -ne 1) { throw 'Required Claude egress rule is not uniquely present in ActiveStore.' }
    $r = $rules[0]
    if ([string]$r.Enabled -ne 'True' -or [string]$r.Direction -ne 'Outbound' -or
        [string]$r.Action -ne 'Block' -or [string]$r.Profile -ne 'Any' -or [string]$r.PrimaryStatus -ne 'OK') {
        throw 'Claude firewall rule is disabled, narrowed or unhealthy.'
    }
    $app = $r | Get-NetFirewallApplicationFilter -ErrorAction Stop
    $address = $r | Get-NetFirewallAddressFilter -ErrorAction Stop
    $port = $r | Get-NetFirewallPortFilter -ErrorAction Stop
    $service = $r | Get-NetFirewallServiceFilter -ErrorAction Stop
    $iface = $r | Get-NetFirewallInterfaceFilter -ErrorAction Stop
    $ifaceType = $r | Get-NetFirewallInterfaceTypeFilter -ErrorAction Stop
    $security = $r | Get-NetFirewallSecurityFilter -ErrorAction Stop
    if ([Environment]::ExpandEnvironmentVariables([string]$app.Program) -ine $Exe -or
        [string]$app.Package -notin @('','Any') -or
        (@($address.LocalAddress) -join ',') -ne 'Any' -or
        [string]$port.Protocol -ne 'Any' -or
        (@($port.LocalPort) -join ',') -ne 'Any' -or (@($port.RemotePort) -join ',') -ne 'Any' -or
        [string]$service.Service -ne 'Any' -or
        (@($iface.InterfaceAlias) -join ',') -ne 'Any' -or
        [string]$ifaceType.InterfaceType -ne 'Any' -or
        [string]$security.Authentication -ne 'NotRequired' -or
        [string]$security.Encryption -ne 'NotRequired' -or
        [string]$security.LocalUser -notin @('','Any') -or
        [string]$security.RemoteUser -notin @('','Any') -or
        [string]$security.RemoteMachine -notin @('','Any')) {
        throw 'Claude firewall rule filters do not match the reviewed program-wide block.'
    }
    $expected = @(Get-FirewallCoverage (Get-ClaudeBlockedAddresses))
    $actual = @(Get-FirewallCoverage $address.RemoteAddress)
    if (($expected -join '|') -cne ($actual -join '|')) {
        throw 'Claude firewall remote address coverage differs from the reviewed non-loopback block.'
    }
    return $name
}

function Assert-RoutingEvidence($Evidence, [string]$Exe, [string]$Version, [string]$Hash, [string]$Alias, [string]$Image, [string]$Reasoning, [int]$Port, [string]$RuleName, [int]$MaxAgeDays = 7, [string]$ClientProfile = 'bare') {
    # Reports without the field predate claudeConfigDir and were all taken with --bare.
    $recorded = if ($Evidence.PSObject.Properties.Name -contains 'client_profile') { [string]$Evidence.client_profile } else { 'bare' }
    if ($Evidence.schema_version -ne 2 -or $Evidence.kind -cne 'claude-routing-evidence' -or
        $Evidence.status -cne 'PASS' -or $Evidence.outbound_block_enforced -isnot [bool] -or
        -not $Evidence.outbound_block_enforced -or $Evidence.firewall_rule -cne $RuleName -or
        $Evidence.claude_exe_path -ine $Exe -or $Evidence.claude_version -cne $Version -or
        $Hash -cnotmatch '^[a-f0-9]{64}$' -or $Evidence.claude_exe_sha256 -cne $Hash -or
        $Evidence.alias -cne $Alias -or -not $Image -or $Evidence.image -cne $Image -or
        $recorded -ine $ClientProfile -or
        -not $Reasoning -or $Evidence.reasoning -cne $Reasoning -or $Evidence.local_port -ne $Port -or
        $Evidence.timed_out -isnot [bool] -or $Evidence.timed_out -or $Evidence.samples -lt 1 -or
        $Evidence.prompt_tokens_delta -le 0 -or $Evidence.tools -cne 'none (--tools "")' -or
        @($Evidence.external_endpoints | Where-Object { $_ }).Count -ne 0 -or
        @($Evidence.reasons | Where-Object { $_ }).Count -ne 0) {
        throw 'Routing evidence is not an enforced PASS for this exact client/runtime. Run llm.ps1 routing-check -EnforceOutboundBlock again.'
    }
    $allowed = @("127.0.0.1|$Port","::1|$Port")
    $observed = @($Evidence.observed_endpoints | Where-Object { $_ })
    if (-not $observed.Count -or @($observed | Where-Object { $_ -notin $allowed }).Count) {
        throw 'Routing evidence has missing or unexpected observed endpoints.'
    }
    $when = if ($Evidence.completed_utc -is [datetime]) { [datetimeoffset]$Evidence.completed_utc }
        elseif ($Evidence.completed_utc -is [datetimeoffset]) { $Evidence.completed_utc }
        else { [datetimeoffset]::Parse([string]$Evidence.completed_utc, [Globalization.CultureInfo]::InvariantCulture) }
    $age = [datetimeoffset]::UtcNow - $when
    if ($age.TotalSeconds -lt 0 -or $age.TotalDays -gt $MaxAgeDays) { throw 'Routing evidence is stale or future-dated; repeat the enforced check.' }
}
# A Claude settings folder for self-hosted models, never the one with the user's Claude sign-in.
function Resolve-ClaudeConfigDir([string]$Path) {
    if (-not [IO.Path]::IsPathFullyQualified($Path) -or -not (Test-Path -LiteralPath $Path -PathType Container)) {
        throw 'claudeConfigDir must be an existing absolute folder.'
    }
    $full = (Resolve-Path -LiteralPath $Path).ProviderPath.TrimEnd('\', '/')
    if ($full -ieq (Join-Path $HOME '.claude') -or (Test-Path -LiteralPath (Join-Path $full '.credentials.json'))) {
        throw 'claudeConfigDir must not be the normal Claude folder: its sign-in, hooks and notes do not belong in a self-hosted session.'
    }
    return $full
}
# What can start programs or connections in that folder: hooks and other settings, plugins and MCP servers.
# Permission rules are left out, because Claude Code adds to them during normal work.
function Get-ClientSettingsHash([string]$Folder) {
    $parts = [ordered]@{}
    foreach ($name in 'settings.json', 'settings.local.json') {
        $path = Join-Path $Folder $name
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $parts[$name] = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json | Select-Object -Property * -ExcludeProperty permissions
        }
    }
    $path = Join-Path $Folder '.claude.json'
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $state = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -AsHashtable
        $parts['mcp'] = $state['mcpServers']
        $projects = $state['projects']
        foreach ($project in @(if ($projects) { $projects.Keys | Sort-Object })) {
            if ($projects[$project]['mcpServers'].Count) { $parts["mcp $project"] = $projects[$project]['mcpServers'] }
        }
    }
    $path = Join-Path $Folder 'plugins/installed_plugins.json'
    if (Test-Path -LiteralPath $path -PathType Leaf) { $parts['plugins'] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash }
    $bytes = [Text.Encoding]::UTF8.GetBytes(($parts | ConvertTo-Json -Depth 30 -Compress))
    return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
}

# The evidence stays valid for the client and model. The operator decides whether the change matters.
function Test-ClientSettingsChanged($Evidence, [string]$CurrentHash) {
    return [bool]($Evidence.PSObject.Properties.Name -contains 'client_settings_sha256' -and $Evidence.client_settings_sha256 -and $Evidence.client_settings_sha256 -cne $CurrentHash)
}

function Read-RoutingEvidence([string]$Path) {
    if (-not $Path -or -not [IO.Path]::IsPathFullyQualified($Path) -or [IO.Path]::GetExtension($Path) -ine '.json' -or
        $Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Substring(2).Contains(':')) {
        throw 'routingEvidenceRef must be an existing absolute local JSON file; no generic acknowledgement.'
    }
    # Exclude UNC paths and alternate streams; no remote fetching.
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw 'Routing evidence file is missing.' }
    $file = Get-Item -LiteralPath $Path -ErrorAction Stop
    if ($file.Length -gt 1MB) { throw 'Routing evidence exceeds size limit.' }
    return (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop)
}
