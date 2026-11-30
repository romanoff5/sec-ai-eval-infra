# PowerShell 7+. Run in a separate terminal while the approved SSM tunnel is active.
[CmdletBinding()]
param(
    [switch]$VerifyOnly,
    [switch]$SyntheticSmoke,
    [switch]$ApprovedLocalRouting,
    [switch]$NetworkIsolationVerified,
    # Run the full synthetic API suite even when matching recent evidence exists.
    [switch]$FullCheck,
    [ValidateRange(1024,65535)][int]$LocalPort = 8080,
    [ValidateRange(0,30)][int]$EvidenceMaxAgeDays = 7,
    [ValidateRange(1,600)][int]$TimeoutSeconds = 120,
    [string]$ReportPath,
    # Extra arguments passed to the interactive claude CLI (e.g. --continue).
    [string[]]$ClaudeArgs = @()
)
$ErrorActionPreference = 'Stop'
if ($VerifyOnly -and $SyntheticSmoke) { throw 'Choose VerifyOnly or SyntheticSmoke, not both.' }
if (-not $VerifyOnly -and (-not $ApprovedLocalRouting -or -not $NetworkIsolationVerified)) {
    throw 'Interactive/CLI smoke launch requires approved routing and independently verified outbound isolation. Read docs/claude-compatibility.md.'
}
function Get-StateOutput([string]$Name, [switch]$Optional) {
    $value = terraform "-chdir=$PSScriptRoot" output -raw $Name 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $value) {
        if ($Optional) { return '' }
        throw "Cannot read Terraform output: $Name (is compute enabled and state present?)"
    }
    return [string]$value
}
$sha = Get-StateOutput 'model_artifact_sha256'
$context = Get-StateOutput 'model_context_size'
$alias = Get-StateOutput 'model_api_alias'
$image = Get-StateOutput 'llama_image' -Optional
$reasoning = Get-StateOutput 'llama_reasoning' -Optional
if ($sha -cnotmatch '^[a-f0-9]{64}$' -or $context -notmatch '^[0-9]+$' -or
    [int]$context -lt 2048 -or [int]$context -gt 262144 -or
    $alias -cne ("local-{0}-c{1}" -f $sha,$context)) {
    throw 'Invalid or inconsistent Terraform model identity'
}
$baseUrl = "http://127.0.0.1:$LocalPort"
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
    $null = Get-Command claude -ErrorAction Stop
    $claudeVersion = ((& claude --version) -join ' ').Trim()
    if ($LASTEXITCODE -ne 0 -or -not $claudeVersion) { throw 'Cannot determine installed Claude Code version' }
}
# Evidence of a full synthetic API pass is bound to model hash+context (alias), runtime image
# digest, server reasoning mode and the exact client version. Any change requires the full suite again.
$evidenceDir = Join-Path $PSScriptRoot 'private/compat-state'
$evidenceFile = Join-Path $evidenceDir ($alias + '.json')
function Test-CompatEvidence {
    if ($FullCheck -or $VerifyOnly -or -not $image -or -not (Test-Path -LiteralPath $evidenceFile -PathType Leaf)) { return $false }
    try {
        $e = Get-Content -LiteralPath $evidenceFile -Raw | ConvertFrom-Json
        $age = [datetime]::UtcNow - ([datetime]::Parse($e.completed_utc, $null, [Globalization.DateTimeStyles]::RoundtripKind)).ToUniversalTime()
        return ($e.schema_version -eq 1 -and $e.status -eq 'PASS' -and $e.coverage -eq 'api' -and
            $e.alias -ceq $alias -and $e.image -ceq $image -and [string]$e.reasoning -ceq [string]$reasoning -and $e.claude_version -ceq $claudeVersion -and
            $age.TotalDays -ge 0 -and $age.TotalDays -le $EvidenceMaxAgeDays)
    } catch { return $false }
}
function Write-CompatEvidence {
    if (-not $image) { return }
    $null = New-Item -ItemType Directory -Force -Path $evidenceDir
    [ordered]@{
        schema_version = 1; status = 'PASS'; coverage = 'api'; alias = $alias; image = $image; reasoning = $reasoning
        claude_version = $claudeVersion; completed_utc = [datetime]::UtcNow.ToString('o')
    } | ConvertTo-Json | Set-Content -LiteralPath $evidenceFile -Encoding utf8
}
# All tests use synthetic prompts, fixed loopback, and never invoke model-generated tools.
$checkArgs = @((Join-Path $PSScriptRoot 'compatibility_check.py'),'--sha256',$sha,'--context',$context,'--timeout',$TimeoutSeconds,'--port',$LocalPort)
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
$compactWindow = [string][int][Math]::Floor([int]$context * 0.75)
# Keep per-response output well inside the small self-hosted window.
$maxOutput = [string][int][Math]::Min(16384, [Math]::Floor([int]$context / 4))
$settings = @{
    ANTHROPIC_BASE_URL = $baseUrl
    ANTHROPIC_AUTH_TOKEN = 'local-session'
    ANTHROPIC_API_KEY = $null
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
$old = @{}
$smokeDir = $null
$pushed = $false
try {
    foreach ($key in $settings.Keys) {
        $old[$key] = [Environment]::GetEnvironmentVariable($key,'Process')
        [Environment]::SetEnvironmentVariable($key,$settings[$key],'Process')
    }
    if ($SyntheticSmoke) {
        $smokeDir = Join-Path ([IO.Path]::GetTempPath()) ("sec-ai-compat-" + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $smokeDir
        Push-Location $smokeDir
        $pushed = $true
        $reply = & claude --model $alias --print --tools "" --max-turns 1 'Return exactly the word READY.'
        if ($LASTEXITCODE -ne 0 -or ($reply -join [Environment]::NewLine).Trim() -cne 'READY') {
            throw 'Synthetic Claude CLI smoke test failed'
        }
        Write-Host 'Synthetic CLI smoke passed; confirm actual routing using approved network evidence.'
    } else {
        Write-Host "Starting Claude Code in $((Get-Location).Path) -> $baseUrl ($alias, context $context)."
        & claude --model $alias @ClaudeArgs
        if ($LASTEXITCODE -ne 0) { throw 'Claude Code exited unsuccessfully; no alternate provider attempted by wrapper.' }
    }
} finally {
    if ($pushed) { Pop-Location }
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key,$old[$key],'Process') }
    # Keep smoke workspace for inspection. No recursive deletion of agent-created files.
    if ($smokeDir) { Write-Host "Synthetic workspace retained: $smokeDir" }
}
