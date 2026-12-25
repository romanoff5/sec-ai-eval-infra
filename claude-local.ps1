#Requires -Version 7.0
# PowerShell 7+. Run in a separate terminal while the approved SSM tunnel is active, or with
# -LocalState for a server started by llm_local.py on this computer (its --isolated and
# routing-check commands; the everyday local-mode launch is in llm_local.py itself).
[CmdletBinding()]
param(
    [switch]$VerifyOnly,
    [switch]$SyntheticSmoke,
    [switch]$ApprovedLocalRouting,
    [switch]$NetworkIsolationVerified,
    # Capture independent routing evidence: one tool-less synthetic Claude CLI request while the
    # process tree's TCP connections are recorded. Writes private/routing-evidence/<utc>.json.
    [switch]$RoutingEvidence,
    # With -RoutingEvidence: verify the persistent program-specific outbound block.
    [switch]$EnforceOutboundBlock,
    [string]$ClaudeExe,
    [string]$RoutingEvidencePath,
    # Workstation mode: state file written by llm_local.py. Terraform and AWS are not used.
    [string]$LocalState,
    # Run the full synthetic API suite even when matching recent evidence exists.
    [switch]$FullCheck,
    [ValidateRange(1024,65535)][int]$LocalPort = 8080,
    [ValidateRange(0,30)][int]$EvidenceMaxAgeDays = 7,
    [ValidateRange(1,600)][int]$TimeoutSeconds = 120,
    [string]$ReportPath,
    # Separate Claude settings folder with plugins, MCP servers and permissions. Without it the client
    # runs with --bare, which has no plugins, agents or skills.
    [string]$ClaudeConfigDir,
    # Extra arguments passed to the interactive claude CLI (e.g. --continue).
    [string[]]$ClaudeArgs = @()
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'routing-guard.ps1')
. (Join-Path $PSScriptRoot 'client-limits.ps1')
. (Join-Path $PSScriptRoot 'runtime-identity.ps1')
if (@($VerifyOnly, $SyntheticSmoke, $RoutingEvidence | Where-Object { $_ }).Count -gt 1) { throw 'Choose one of VerifyOnly, SyntheticSmoke or RoutingEvidence.' }
if ($EnforceOutboundBlock -and -not $RoutingEvidence) { throw '-EnforceOutboundBlock applies only to -RoutingEvidence.' }
# RoutingEvidence is the step that produces the routing evidence; it sends no tools and one fixed prompt.
if (-not $VerifyOnly -and -not $RoutingEvidence -and (-not $ApprovedLocalRouting -or -not $NetworkIsolationVerified)) {
    throw 'Interactive/CLI smoke launch requires approved routing and independently verified outbound isolation. Read docs/claude-compatibility.md.'
}
$identity = Get-RuntimeIdentity $PSScriptRoot $LocalState
if ($LocalState) {
    if ($PSBoundParameters.ContainsKey('LocalPort') -and $LocalPort -ne $identity.Port) { throw 'LocalPort differs from the running local server' }
    $LocalPort = $identity.Port
    Assert-LocalServer $identity
}
$sha, $context, $alias, $image, $reasoning = $identity.Sha, $identity.Context, $identity.Alias, $identity.Image, $identity.Reasoning
$baseUrl = "http://127.0.0.1:$LocalPort"
$clientProfile, $clientArgs = 'bare', @('--bare')
if ($ClaudeConfigDir) {
    $clientProfile, $clientArgs = (Resolve-ClaudeConfigDir $ClaudeConfigDir), @()
}
$claudeVersion = ''
if (-not $VerifyOnly) {
    # Never override host-managed routing or an explicitly configured cloud provider.
    foreach ($key in @('CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST','CLAUDE_CODE_USE_BEDROCK',
        'CLAUDE_CODE_USE_VERTEX','CLAUDE_CODE_USE_FOUNDRY')) {
        if ([Environment]::GetEnvironmentVariable($key,'Process')) {
            throw "Conflicting or host-managed provider setting: $key. Consult administrator."
        }
    }
    if ($env:ANTHROPIC_BASE_URL -and $env:ANTHROPIC_BASE_URL.TrimEnd('/') -ne $baseUrl) {
        throw 'Existing nonlocal ANTHROPIC_BASE_URL; review approved configuration first.'
    }
    if (-not $IsWindows) { throw 'This launcher requires Windows for native routing verification.' }
    if (([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run Claude Code in a non-elevated PowerShell; install the firewall rule separately as administrator.'
    }
    $claudeExe = Resolve-LocalClaudeExe $ClaudeExe
    $firewallRule = $null
    if (-not $RoutingEvidence -or $EnforceOutboundBlock) {
        $firewallRule = Assert-ClaudeFirewall $claudeExe
    }
    $claudeVersion = ((& $claudeExe --version) -join ' ').Trim()
    if ($LASTEXITCODE -ne 0 -or -not $claudeVersion) { throw 'Cannot determine installed Claude Code version' }
    $claudeHash = (Get-FileHash -LiteralPath $claudeExe -Algorithm SHA256).Hash.ToLowerInvariant()
    if (-not $RoutingEvidence) {
        $evidence = Read-RoutingEvidence $RoutingEvidencePath
        Assert-RoutingEvidence $evidence $claudeExe $claudeVersion $claudeHash $alias $image $reasoning $LocalPort $firewallRule $EvidenceMaxAgeDays $clientProfile
        if ($ClaudeConfigDir -and (Test-ClientSettingsChanged $evidence (Get-ClientSettingsHash $clientProfile))) {
            Write-Warning 'Plugins, hooks, MCP servers or other settings in claudeConfigDir changed after the routing check. If you did not change them, review the folder; otherwise repeat llm.ps1 routing-check -EnforceOutboundBlock.'
        }
    }
}
# Evidence of a full synthetic API pass is bound to model hash+context (alias), runtime image
# digest, server options, reasoning mode and the exact client version. Any change requires the full suite again.
$evidenceDir = Join-Path $PSScriptRoot 'private/compat-state'
$evidenceFile = Join-Path $evidenceDir ($alias + '.json')
function Test-CompatEvidence {
    if ($FullCheck -or $VerifyOnly -or -not $image -or -not (Test-Path -LiteralPath $evidenceFile -PathType Leaf)) { return $false }
    try {
        $e = Get-Content -LiteralPath $evidenceFile -Raw | ConvertFrom-Json
        $age = [datetime]::UtcNow - ([datetime]::Parse($e.completed_utc, $null, [Globalization.DateTimeStyles]::RoundtripKind)).ToUniversalTime()
        return ($e.schema_version -eq 1 -and $e.status -eq 'PASS' -and $e.coverage -eq 'api' -and
            $e.alias -ceq $alias -and $e.image -ceq $image -and [string]$e.reasoning -ceq [string]$reasoning -and
            $identity.Options -and [string]$e.options_sha256 -ceq $identity.Options -and $e.claude_version -ceq $claudeVersion -and
            $age.TotalDays -ge 0 -and $age.TotalDays -le $EvidenceMaxAgeDays)
    } catch { return $false }
}
function Write-CompatEvidence {
    if (-not $image) { return }
    $null = New-Item -ItemType Directory -Force -Path $evidenceDir
    [ordered]@{
        schema_version = 1; status = 'PASS'; coverage = 'api'; alias = $alias; image = $image; reasoning = $reasoning
        options_sha256 = $identity.Options; claude_version = $claudeVersion; completed_utc = [datetime]::UtcNow.ToString('o')
    } | ConvertTo-Json | Set-Content -LiteralPath $evidenceFile -Encoding utf8
}
# All tests use synthetic prompts, fixed loopback, and never invoke model-generated tools.
$checkArgs = @((Join-Path $PSScriptRoot 'compatibility_check.py'),'--sha256',$sha,'--context',$context,'--timeout',$TimeoutSeconds,'--port',$LocalPort,'--alias-prefix',$identity.Mode)
$quick = Test-CompatEvidence
if ($quick) {
    Write-Host "Matching full API evidence found (client $claudeVersion); verifying runtime identity only. Use -FullCheck to rerun the suite."
    $checkArgs += '--identity-only'
}
if ($ReportPath) { $checkArgs += @('--report',$ReportPath) }
python @checkArgs
if ($LASTEXITCODE -ne 0) {
    if (Test-Path -LiteralPath $evidenceFile) { Remove-Item -LiteralPath $evidenceFile -Force }
    throw 'Local API compatibility failed; Claude Code will not launch.'
}
if (-not $quick -and -not $VerifyOnly) { Write-CompatEvidence }
if ($VerifyOnly) { return }
$limits = Get-ClaudeContextLimits ([int]$context)
if (-not $limits.Fits) {
    throw "Context $context is too small for Claude Code: it compacts no earlier than $($limits.MinCompact) tokens plus $($limits.MaxOutput) output. Use a profile with at least 131072."
}
$compactWindow = [string][int][Math]::Max($limits.MinCompact, [Math]::Floor([int]$context * 0.75))
$maxOutput = [string]$limits.MaxOutput
$settings = @{
    ANTHROPIC_BASE_URL = $baseUrl
    # --bare reads only ANTHROPIC_API_KEY (never OAuth or keychain). llama-server runs without
    # --api-key, so this is a placeholder, not a credential.
    ANTHROPIC_AUTH_TOKEN = 'local-session'
    ANTHROPIC_API_KEY = 'local-session'
    ANTHROPIC_MODEL = $alias
    ANTHROPIC_DEFAULT_OPUS_MODEL = $alias
    ANTHROPIC_DEFAULT_SONNET_MODEL = $alias
    ANTHROPIC_DEFAULT_HAIKU_MODEL = $alias
    ANTHROPIC_SMALL_FAST_MODEL = $alias
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1'
    CLAUDE_CODE_AUTO_COMPACT_WINDOW = $compactWindow
    CLAUDE_CODE_MAX_OUTPUT_TOKENS = $maxOutput
    NO_PROXY = (@($env:NO_PROXY,'127.0.0.1','localhost') | Where-Object { $_ }) -join ','
}
# With thinking off on the server, do not request an effort level or thinking: the Qwen4 chat template
# rejects the combination (HTTP 500 on every request, live 2026-12-23).
if ($reasoning -eq 'off') {
    $settings.CLAUDE_CODE_EFFORT_LEVEL = 'unset'
    $settings.MAX_THINKING_TOKENS = '0'
}
if ($ClaudeConfigDir) {
    # The settings folder has no sign-in; also drop credentials inherited from this shell.
    $settings.CLAUDE_CONFIG_DIR = $clientProfile
    $settings.ANTHROPIC_API_KEY = $null
    $settings.CLAUDE_CODE_OAUTH_TOKEN = $null
}
# Pure verdict (unit-tested): only loopback connections to the tunnel port are allowed, at least one
# must be observed, the reply must be exact and the self-hosted server must have processed tokens.
function Get-RoutingVerdict($Observed, [int]$Port, [bool]$ReplyOk, [double]$TokenDelta, [bool]$TimedOut = $false) {
    $endpoints = @($Observed | Where-Object { $_ })
    $allowed = @("127.0.0.1|$Port", "::1|$Port")
    $external = @($endpoints | Where-Object { $_ -notin $allowed })
    $sawTunnel = @($endpoints | Where-Object { $_ -in $allowed }).Count -gt 0
    $reasons = @()
    if ($TimedOut) { $reasons += 'Claude CLI timed out' }
    if ($external.Count) { $reasons += 'non-tunnel connection observed' }
    if (-not $sawTunnel) { $reasons += 'no tunnel connection observed' }
    if (-not $ReplyOk) { $reasons += 'synthetic reply mismatch' }
    if ($TokenDelta -le 0) { $reasons += 'self-hosted server processed no prompt tokens' }
    return [pscustomobject]@{ Status = $(if ($reasons.Count) { 'FAIL' } else { 'PASS' }); External = $external; Reasons = $reasons }
}
function Get-RoutingArguments([bool]$SeparateFolder, [string]$Alias, [string]$DebugLog) {
    # MCP servers are separate programs, which this evidence never covers; they are not started.
    $(if ($SeparateFolder) { '--strict-mcp-config' } else { '--bare' })
    '--model', $Alias, '--print', '--tools', '', '--max-turns', '1', '--debug-file', $DebugLog, 'Return exactly the word READY.'
}
function Get-PromptTokensTotal {
    $m = Invoke-WebRequest -Uri "http://127.0.0.1:$LocalPort/metrics" -TimeoutSec 10 -NoProxy
    $line = @($m.Content -split "`n" | Where-Object { $_ -match '^llamacpp:prompt_tokens_total\s' })[0]
    if (-not $line) { throw 'llama.cpp metrics unavailable through the tunnel' }
    return [double]::Parse(($line -split '\s+')[1], [Globalization.CultureInfo]::InvariantCulture)
}
function Get-ProcessTree([int]$RootId) {
    $all = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId
    $ids = [System.Collections.Generic.HashSet[int]]::new()
    $null = $ids.Add($RootId)
    do {
        $added = 0
        foreach ($p in $all) { if ($ids.Contains([int]$p.ParentProcessId) -and $ids.Add([int]$p.ProcessId)) { $added++ } }
    } while ($added)
    return [int[]]@($ids)
}
function Invoke-RoutingEvidence {
    $dir = Join-Path $PSScriptRoot 'private/routing-evidence'
    $work = Join-Path $dir ('workspace-' + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Force -Path $work
    $observed = [System.Collections.Generic.HashSet[string]]::new()
    # Includes TCP state, e.g. SynSent for attempts the firewall blocked.
    $attempts = [System.Collections.Generic.HashSet[string]]::new()
    $proc = $null
    $timedOut = $false
    $stderrTail = ''
    try {
        if ($EnforceOutboundBlock) { $null = Assert-ClaudeFirewall $claudeExe }
        $before = Get-PromptTokensTotal
        $psi = [Diagnostics.ProcessStartInfo]::new($claudeExe)
        # The debug log (private, per run) shows what the client waits on; blocked connects leave no TCP entry.
        $debugLog = Join-Path $work 'claude-debug.log'
        foreach ($a in Get-RoutingArguments ([bool]$ClaudeConfigDir) $alias $debugLog) { $psi.ArgumentList.Add($a) }
        $psi.WorkingDirectory = $work
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [Diagnostics.Process]::Start($psi)
        $stdout = $proc.StandardOutput.ReadToEndAsync()
        $stderr = $proc.StandardError.ReadToEndAsync()
        $deadline = [datetime]::UtcNow.AddSeconds($TimeoutSeconds)
        $samples = 0
        while (-not $proc.HasExited -and [datetime]::UtcNow -lt $deadline) {
            $tree = Get-ProcessTree $proc.Id
            Get-NetTCPConnection -OwningProcess $tree -ErrorAction SilentlyContinue | Where-Object { $_.State -notin 'Listen', 'Bound' } |
                ForEach-Object { $null = $observed.Add("$($_.RemoteAddress)|$($_.RemotePort)"); $null = $attempts.Add("$($_.RemoteAddress)|$($_.RemotePort)|$($_.State)") }
            $samples++
        }
        # A timeout is evidence too (e.g. the client waiting on a blocked endpoint): record it, do not discard it.
        if (-not $proc.HasExited) { $timedOut = $true; $proc.Kill($true) }
        $proc.WaitForExit()
        $replyOk = -not $timedOut -and $proc.ExitCode -eq 0 -and $stdout.Result.Trim() -ceq 'READY'
        # Bounded, ANSI-stripped stderr tail for diagnosis; synthetic prompt and placeholder token only.
        $err = [regex]::Replace([string]$stderr.Result, '\x1b\[[0-9;]*[A-Za-z]', '')
        $stderrTail = $err.Substring([Math]::Max(0, $err.Length - 800)).Trim()
        $delta = (Get-PromptTokensTotal) - $before
    } finally {
        if ($proc) {
            if (-not $proc.HasExited) { $proc.Kill($true); $proc.WaitForExit() }
            $proc.Dispose()
        }
        # Never remove the persistent rule here; only the administrator manages it.
    }
    if ($EnforceOutboundBlock) { $null = Assert-ClaudeFirewall $claudeExe }
    if ((Get-FileHash -LiteralPath $claudeExe -Algorithm SHA256).Hash.ToLowerInvariant() -cne $claudeHash) { throw 'Claude executable changed during routing check.' }
    $verdict = Get-RoutingVerdict @($observed) $LocalPort $replyOk $delta $timedOut
    $report = Join-Path $dir ([datetime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '.json')
    [ordered]@{
        schema_version = 2; kind = 'claude-routing-evidence'; status = $verdict.Status; reasons = $verdict.Reasons
        completed_utc = [datetime]::UtcNow.ToString('o'); claude_version = $claudeVersion
        claude_exe_sha256 = $claudeHash; claude_exe_path = $claudeExe; firewall_rule = $firewallRule
        alias = $alias; image = $image; reasoning = $reasoning; local_port = $LocalPort; client_profile = $clientProfile
        client_settings_sha256 = $(if ($ClaudeConfigDir) { Get-ClientSettingsHash $clientProfile } else { $null })
        outbound_block_enforced = [bool]$EnforceOutboundBlock; samples = $samples
        observed_endpoints = @($observed); external_endpoints = $verdict.External; connection_attempts = @($attempts)
        timed_out = $timedOut; timeout_seconds = $TimeoutSeconds; prompt_tokens_delta = $delta; stderr_tail = $stderrTail
        debug_log = $debugLog
        tools = 'none (--tools "")'
        limitations = 'TCP polling can miss connections and cannot attribute DNS lookups. The persistent rule covers this exact executable path, not other tools, processes, local proxies or remote hosts. Re-run after any client/runtime change.'
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $report -Encoding utf8
    Write-Host "Routing evidence $($verdict.Status): $report"
    if ($verdict.Status -ne 'PASS') { throw ('Routing evidence failed: ' + ($verdict.Reasons -join '; ')) }
    Write-Host 'Review the report, then set routingEvidenceRef in llm.config.json to its path.' -ForegroundColor Green
}
$old = @{}
$smokeDir = $null
$pushed = $false
try {
    foreach ($key in $settings.Keys) {
        $old[$key] = [Environment]::GetEnvironmentVariable($key,'Process')
        [Environment]::SetEnvironmentVariable($key,$settings[$key],'Process')
    }
    if ($RoutingEvidence) {
        Invoke-RoutingEvidence
    } elseif ($SyntheticSmoke) {
        $smokeDir = Join-Path ([IO.Path]::GetTempPath()) ("sec-ai-compat-" + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $smokeDir
        Push-Location $smokeDir
        $pushed = $true
        $null = Assert-ClaudeFirewall $claudeExe
        $reply = & $claudeExe @clientArgs --model $alias --print --tools "" --max-turns 1 'Return exactly the word READY.'
        if ($LASTEXITCODE -ne 0 -or ($reply -join [Environment]::NewLine).Trim() -cne 'READY') {
            throw 'Synthetic Claude CLI smoke test failed'
        }
        Write-Host 'Synthetic CLI smoke passed; confirm actual routing using approved network evidence.'
    } else {
        Write-Host "Starting Claude Code in $((Get-Location).Path) -> $baseUrl ($alias, context $context)."
        # --bare, the default (live finding 2026-12-01): no user/plugin hooks, OAuth/keychain reads, background
        # prefetches or CLAUDE.md auto-discovery. A user-level plugin SessionStart hook injected a
        # role=system message mid-conversation (HTTP 500 from the chat template) and user-level
        # context from unrelated projects reached the prompt. Pass assessment instructions explicitly,
        # e.g. -- --append-system-prompt '...'.
        $null = Assert-ClaudeFirewall $claudeExe
        if ($LocalState) { Assert-LocalServer $identity }
        if ((Get-FileHash -LiteralPath $claudeExe -Algorithm SHA256).Hash.ToLowerInvariant() -cne $claudeHash) { throw 'Claude executable changed before launch.' }
        & $claudeExe @clientArgs --model $alias @ClaudeArgs
        if ($LASTEXITCODE -ne 0) { throw 'Claude Code exited unsuccessfully; no alternate provider attempted by wrapper.' }
    }
} finally {
    if ($pushed) { Pop-Location }
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key,$old[$key],'Process') }
    # Keep smoke workspace for inspection. No recursive deletion of agent-created files.
    if ($smokeDir) { Write-Host "Synthetic workspace retained: $smokeDir" }
}
