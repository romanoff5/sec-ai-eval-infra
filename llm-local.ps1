#Requires -Version 7.0
# PowerShell 7+. Workstation mode: a pinned llama.cpp build runs on this computer and Claude Code
# uses it, with optional web search and page-fetch tools. Separate from llm.ps1: no AWS or Terraform.
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Position = 0)]
    [ValidateSet('help','models','check','fetch','start','status','wait','verify','claude','routing-check','logs','stop','desktop-config')]
    [string]$Command = 'help',
    # Private configuration (never in Git). See docs/local-mode.md.
    [string]$Config = (Join-Path $HOME '.sec-ai-eval/local.config.json'),
    [string]$Model,
    # Accept a context that Claude Code refuses (API or evaluation use only).
    [switch]$AllowSmallContext,
    [switch]$FullCheck,
    # claude: no web tools, and require the firewall rule and routing evidence as in AWS mode.
    [switch]$Isolated,
    [switch]$EnforceOutboundBlock,
    [switch]$Yes,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
. (Join-Path $Root 'client-limits.ps1')
. (Join-Path $Root 'runtime-identity.ps1')
$Store = Join-Path $Root 'model_store.py'
$Build = [string](Get-Content -LiteralPath (Join-Path $Root 'models/local-runtime.json') -Raw | ConvertFrom-Json).build

function Fail([string]$Text) { Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

function Show-Help {
@"
Usage: llm-local.ps1 <command> [-Model NAME] [-Config PATH]

  check     GPU, memory, files and port against the model profile (read-only)
  fetch     Download the pinned llama.cpp build and missing model files (asks first)
  start     Check, verify every SHA256, then start the server on 127.0.0.1
  wait      Wait until the model is loaded and its identity matches
  claude    Start Claude Code on the local model, with web search and fetch [-- claude args]
            -Isolated: no web tools; needs the firewall rule and routing evidence
  desktop-config   Write a file that Claude Desktop can import to use this server
  verify    Full synthetic API suite, without Claude Code
  status, logs, stop, models
  routing-check [-EnforceOutboundBlock]   Routing evidence for claude -Isolated

After fetch, the model works offline. No command uses AWS or Terraform.
"@ | Write-Host
}

function Get-LocalConfig {
    if (-not $IsWindows) { Fail 'Workstation mode currently supports Windows only' }
    if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
        Fail "Private config not found: $Config. Copy docs/local.config.example.json there and adjust it."
    }
    $c = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
    if (-not $c.homeDir -or -not [IO.Path]::IsPathFullyQualified([string]$c.homeDir)) { Fail "Config field 'homeDir' must be an absolute path" }
    $port = if ($c.localPort) { [int]$c.localPort } else { 8081 }
    if ($port -lt 1024 -or $port -gt 65535) { Fail 'localPort must be 1024-65535' }
    return [pscustomobject]@{ Home = [string]$c.homeDir; Profiles = (Join-Path $c.homeDir 'profiles'); Cache = (Join-Path $c.homeDir 'models')
        Exe = (Join-Path $c.homeDir "runtime-$Build/llama-server.exe"); Output = (Join-Path $c.homeDir 'server-output.txt')
        State = (Join-Path $c.homeDir 'runtime-state.json'); Port = $port; DefaultModel = [string]$c.defaultModel
        SearchUrl = [string]$c.searchUrl; ServerArgs = @($c.extraServerArgs | Where-Object { $_ } | ForEach-Object { [string]$_ })
        ClaudeExe = [string]$c.localClaudeExe; Evidence = [string]$c.routingEvidenceRef }
}

function Get-ProfilePath($c) {
    $name = if ($Model) { $Model } else { $c.DefaultModel }
    if (-not $name -or $name -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$') { Fail 'Pass -Model or set defaultModel to a valid profile name' }
    $path = Join-Path $c.Profiles ($name + '.tfvars.json')
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Fail "Model profile not found: $path" }
    return $path
}

# Pure decision over observed facts (unit-tested offline). WARN does not stop a start.
function Get-LocalVerdicts($Profile, $Facts, [bool]$SmallContextAllowed) {
    $row = { param($Name, $Ok, $Detail, $Bad = 'FAIL') [pscustomobject]@{ Check = $Name; Status = $(if ($Ok) { 'PASS' } else { $Bad }); Detail = $Detail } }
    $limits = Get-ClaudeContextLimits ([int]$Profile.context_size)
    $weights = [long]$Profile.model_size_bytes / 1MB
    & $row 'profile' ($Profile.local_only -eq $true) 'Exported from a local_only manifest'
    & $row 'context' ($limits.Fits -or $SmallContextAllowed) "Context $($Profile.context_size); Claude Code needs $($limits.Required)"
    & $row 'gpu' ($Facts.GpuCount -eq 1 -and $Facts.GpuFreeMib -ge [int]$Profile.min_gpu_vram_mib) "$($Facts.GpuCount) NVIDIA GPU; $($Facts.GpuFreeMib) MiB free, profile needs $($Profile.min_gpu_vram_mib)"
    & $row 'memory' ($Facts.RamTotalMib -ge [int]$Profile.min_host_ram_mib) "$($Facts.RamTotalMib) MiB installed, profile needs $($Profile.min_host_ram_mib)"
    & $row 'memory_free' ($Facts.RamFreeMib + $Facts.GpuFreeMib -ge $weights * 0.7) "$($Facts.RamFreeMib) MiB free now; too little makes the model read from disk and run slowly" 'WARN'
    & $row 'runtime' ([bool]$Facts.RuntimePresent) "llama.cpp $Build is installed (llm-local.ps1 fetch)"
    & $row 'model_files' ($Facts.MissingFiles -eq 0) "$($Facts.MissingFiles) model file(s) missing (llm-local.ps1 fetch)"
    & $row 'port' ([bool]$Facts.PortFree) 'Local port is free'
}

function Get-LocalFacts($c, [string]$ProfilePath) {
    $gpus = @()
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        $gpus = @(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | Where-Object { $_ -match '^\s*[0-9]+\s*$' })
    }
    $os = Get-CimInstance Win32_OperatingSystem
    $files = python $Store list --profile $ProfilePath --cache $c.Cache | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Fail 'The model profile is invalid' }
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $c.Port)
    $free = try { $listener.Start(); $true } catch { $false } finally { $listener.Stop() }
    return [pscustomobject]@{ GpuCount = $gpus.Count; GpuFreeMib = $(if ($gpus.Count) { [int]$gpus[0] } else { 0 })
        RamTotalMib = [int]($os.TotalVisibleMemorySize / 1KB); RamFreeMib = [int]($os.FreePhysicalMemory / 1KB)
        RuntimePresent = (Test-Path -LiteralPath $c.Exe -PathType Leaf); MissingFiles = [int]$files.missing
        MissingBytes = [long]$files.missing_bytes; FirstFile = [string]$files.first; PortFree = $free }
}

# Thinking is off unless the profile sets "reasoning": with it on, build b13645 still sends stream
# blocks in an order that breaks the Anthropic protocol (live, 2026-12-23), which Claude Code needs.
function Get-LocalReasoning($Profile) { if ($Profile.reasoning) { [string]$Profile.reasoning } else { 'off' } }

function Get-LocalServerArgs($Profile, [string]$ModelPath, [int]$Port, [string]$Alias, [string[]]$Extra) {
    return @('-m',$ModelPath,'--alias',$Alias,'--host','127.0.0.1','--port',[string]$Port,
        '--cors-origins','localhost','--no-ui','--no-slots','--ctx-size',[string]$Profile.context_size,'--parallel','1',
        '--n-gpu-layers',[string]$Profile.gpu_layers,'--metrics','--flash-attn','on','--cache-type-k','q8_0','--cache-type-v','q8_0',
        '--jinja','--reasoning',(Get-LocalReasoning $Profile),'--offline') + @($Extra | Where-Object { $_ })
}

function Invoke-Check($c, $m, [string]$ProfilePath) {
    $facts = Get-LocalFacts $c $ProfilePath
    $verdicts = @(Get-LocalVerdicts $m $facts ([bool]$AllowSmallContext))
    $verdicts | Format-Table -AutoSize -Wrap | Out-Host
    return [pscustomobject]@{ Facts = $facts; Passed = 'FAIL' -notin $verdicts.Status }
}

function Invoke-Fetch($c, $m, [string]$ProfilePath) {
    $facts = Get-LocalFacts $c $ProfilePath
    if ($facts.RuntimePresent -and $facts.MissingFiles -eq 0) { Write-Host 'Everything is already downloaded.'; return }
    if ($facts.MissingFiles) { Write-Host ("Model: {0} file(s), {1:N1} GiB from {2}" -f $facts.MissingFiles, ($facts.MissingBytes / 1GB), $m.model_url) }
    if (-not $facts.RuntimePresent) { Write-Host "Runtime: llama.cpp $Build for Windows CUDA, about 0.6 GiB from github.com/ggml-org/llama.cpp" }
    if (-not $Yes -and (Read-Host 'Type FETCH to download') -cne 'FETCH') { Fail 'Not confirmed; nothing downloaded' }
    python $Store runtime --home $c.Home | Out-Host
    if ($LASTEXITCODE -ne 0) { Fail 'Runtime download failed' }
    python $Store fetch --profile $ProfilePath --cache $c.Cache | Out-Host
    if ($LASTEXITCODE -ne 0) { Fail 'Model download failed; run fetch again to resume' }
}

function Invoke-Start($c, $m, [string]$ProfilePath) {
    $running = try { Assert-LocalServer (Get-RuntimeIdentity $Root $c.State); $true } catch { $false }
    if ($running) { Fail 'The local server is already running; use llm-local.ps1 stop first' }
    $check = Invoke-Check $c $m $ProfilePath
    if (-not $check.Passed) { Fail 'Resolve the failed checks first; nothing started' }
    Write-Host 'Verifying model checksums (reads every file)...'
    python $Store verify --profile $ProfilePath --cache $c.Cache | Out-Host
    if ($LASTEXITCODE -ne 0) { Fail 'Model verification failed; nothing started' }
    # Claude clients send settings that some model templates reject; see chat_template.py.
    $template = python (Join-Path $Root 'chat_template.py') --profile $ProfilePath --cache $c.Cache --out (Join-Path $c.Home 'chat-template.jinja') | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { Fail 'Could not read the chat template from the model; nothing started' }
    $templateArgs = if ($template.template) { @('--chat-template-file', [string]$template.template) } else { @() }
    $alias = 'workstation-{0}-c{1}' -f $m.model_sha256, $m.context_size
    # extraServerArgs come last, so a --chat-template-file set there wins.
    $serverArgs = @(Get-LocalServerArgs $m (Join-Path $c.Cache $check.Facts.FirstFile) $c.Port $alias ($templateArgs + $c.ServerArgs)) + @('--log-file', $c.Output, '--log-colors', 'off')
    if (Test-Path -LiteralPath $c.Output -PathType Leaf) { Clear-Content -LiteralPath $c.Output }
    # Start-Process joins arguments with spaces, so quote any that contain one.
    $quoted = $serverArgs | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
    # No output redirection: it would make the server inherit this shell's pipes and block callers.
    $p = Start-Process -FilePath $c.Exe -ArgumentList $quoted -WindowStyle Hidden -PassThru
    [ordered]@{ schema_version = 1; mode = 'workstation'; process_id = $p.Id; started_utc = $p.StartTime.ToUniversalTime().ToString('o')
        sha256 = $m.model_sha256; context = [int]$m.context_size; alias = $alias; build = "llama.cpp-$Build"
        reasoning = (Get-LocalReasoning $m); port = $c.Port
    } | ConvertTo-Json | Set-Content -LiteralPath $c.State -Encoding utf8
    Write-Host "Server starting on 127.0.0.1:$($c.Port). Next: llm-local.ps1 wait" -ForegroundColor Green
}

function Invoke-Stop($c) {
    $id = try { $i = Get-RuntimeIdentity $Root $c.State; Assert-LocalServer $i; $i } catch { $null }
    if (-not $id) { Write-Host 'The local server is not running.'; return }
    Stop-Process -Id $id.ProcessId
    Wait-Process -Id $id.ProcessId -Timeout 30 -ErrorAction SilentlyContinue
    Write-Host 'Local server stopped. Model files kept.'
}

# Arguments that give Claude Code the web tools. --strict-mcp-config comes last because the other
# two flags accept several values and would otherwise swallow a prompt that follows.
function Get-WebToolArgs($c) {
    $server = @((Join-Path $Root 'web_tools.py'))
    if ($c.SearchUrl) { $server += @('--search-url', $c.SearchUrl) }
    $file = Join-Path $c.Home 'web-tools.mcp.json'
    @{ mcpServers = @{ web = @{ type = 'stdio'; command = (Get-PythonPath); args = $server } } } |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $file -Encoding utf8
    return @('--allowedTools', 'mcp__web__search,mcp__web__fetch', '--mcp-config', $file, '--strict-mcp-config')
}

function Get-PythonPath { (Get-Command python -CommandType Application | Select-Object -First 1).Source }

# Settings for Claude Desktop's third-party inference mode. The app only offers models it recognises
# as Claude, so this one is listed by name. The server has no key; the app needs one to be filled in.
function Get-DesktopConfig($Profile, [string]$Name, [int]$Port, [string]$Python, [string]$WebTools, [string]$SearchUrl) {
    $tools = @($WebTools) + $(if ($SearchUrl) { @('--search-url', $SearchUrl) } else { @() })
    return [ordered]@{
        inferenceProvider = 'gateway'; inferenceCredentialKind = 'static'
        inferenceGatewayBaseUrl = "http://127.0.0.1:$Port"; inferenceGatewayApiKey = 'local'; inferenceGatewayAuthScheme = 'x-api-key'
        inferenceModels = @([ordered]@{ name = ('workstation-{0}-c{1}' -f $Profile.model_sha256, $Profile.context_size); labelOverride = "Local $Name" })
        modelDiscoveryEnabled = $false; toolSearchEnabled = $false
        managedMcpServers = @([ordered]@{ name = 'web'; transport = 'stdio'; command = $Python; args = $tools })
    }
}

if ($Command -eq 'help') { Show-Help; exit 0 }
$cfg = Get-LocalConfig
if ($Command -in 'check','fetch','start','desktop-config') {
    $profilePath = Get-ProfilePath $cfg
    $spec = Get-Content -LiteralPath $profilePath -Raw | ConvertFrom-Json
}
$launch = @{ LocalState = $cfg.State }
if ($cfg.ClaudeExe) { $launch.ClaudeExe = $cfg.ClaudeExe }
$launcher = Join-Path $Root 'claude-local.ps1'
switch ($Command) {
    'models' { Get-ChildItem -LiteralPath $cfg.Profiles -Filter '*.tfvars.json' -File | ForEach-Object {
        $p = Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json
        Write-Host ("  {0,-34} ctx {1,-7} {2:N1} GiB" -f ($_.Name -replace '\.tfvars\.json$',''), $p.context_size, ($p.model_size_bytes / 1GB)) } }
    'check'  { exit $(if ((Invoke-Check $cfg $spec $profilePath).Passed) { 0 } else { 1 }) }
    'fetch'  { Invoke-Fetch $cfg $spec $profilePath }
    'start'  { Invoke-Start $cfg $spec $profilePath }
    'stop'   { Invoke-Stop $cfg }
    'logs'   { Get-Content -LiteralPath $cfg.Output -Tail 60 }
    'status' {
        try { $id = Get-RuntimeIdentity $Root $cfg.State; Assert-LocalServer $id } catch { Write-Host "status: STOPPED ($($_.Exception.Message))"; exit 1 }
        Write-Host "status: RUNNING  $($id.Alias)  127.0.0.1:$($id.Port)"
    }
    'desktop-config' {
        $file = Join-Path $cfg.Home 'claude-desktop.json'
        $name = [IO.Path]::GetFileName($profilePath) -replace '\.tfvars\.json$',''
        Get-DesktopConfig $spec $name $cfg.Port (Get-PythonPath) (Join-Path $Root 'web_tools.py') $cfg.SearchUrl |
            ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $file -Encoding utf8
        Write-Host "Written: $file"
        Write-Host 'Import it in Claude Desktop: see "Claude Desktop" in docs/local-mode.md. Start the server first.'
    }
    'wait'   { & (Join-Path $Root 'wait-ready.ps1') -LocalState $cfg.State; exit $LASTEXITCODE }
    'verify' { & $launcher -VerifyOnly -LocalState $cfg.State -TimeoutSeconds 600 }
    'routing-check' { & $launcher @launch -RoutingEvidence -EnforceOutboundBlock:$EnforceOutboundBlock -TimeoutSeconds 600 }
    'claude' {
        if ($Isolated) {
            if (-not $cfg.Evidence) { Fail 'Set routingEvidenceRef from llm-local.ps1 routing-check -EnforceOutboundBlock first' }
            & $launcher @launch -Isolated -ApprovedLocalRouting -NetworkIsolationVerified -RoutingEvidencePath $cfg.Evidence -ClaudeArgs $Rest -FullCheck:$FullCheck -TimeoutSeconds 600
        } else {
            & $launcher @launch -ClaudeArgs (@(Get-WebToolArgs $cfg) + $Rest) -FullCheck:$FullCheck -TimeoutSeconds 600
        }
    }
}
