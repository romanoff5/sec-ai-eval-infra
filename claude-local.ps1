# PowerShell 7+. Run in a separate terminal while the approved SSM tunnel is active.
[CmdletBinding()]
param(
    [switch]$VerifyOnly,
    [switch]$SyntheticSmoke,
    [switch]$ApprovedLocalRouting,
    [switch]$NetworkIsolationVerified,
    [ValidateRange(1,600)][int]$TimeoutSeconds = 120,
    [string]$ReportPath
)
$ErrorActionPreference = 'Stop'
if ($VerifyOnly -and $SyntheticSmoke) { throw 'Choose VerifyOnly or SyntheticSmoke, not both.' }
if (-not $VerifyOnly -and (-not $ApprovedLocalRouting -or -not $NetworkIsolationVerified)) {
    throw 'Interactive/CLI smoke launch requires approved routing and independently verified outbound isolation. Read docs/claude-compatibility.md.'
}
function Get-StateOutput([string]$Name) {
    $value = terraform "-chdir=$PSScriptRoot" output -raw $Name
    if ($LASTEXITCODE -ne 0 -or -not $value) { throw "Cannot read Terraform output: $Name" }
    return [string]$value
}
$sha = Get-StateOutput 'model_artifact_sha256'
$context = Get-StateOutput 'model_context_size'
$alias = Get-StateOutput 'model_api_alias'
if ($sha -cnotmatch '^[a-f0-9]{64}$' -or $context -notmatch '^[0-9]+$' -or
    [int]$context -lt 2048 -or [int]$context -gt 262144 -or
    $alias -cne ("local-{0}-c{1}" -f $sha,$context)) {
    throw 'Invalid or inconsistent Terraform model identity'
}
if (-not $VerifyOnly) {
    # Never override host-managed routing or an explicitly configured cloud provider.
    foreach ($key in @('CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST','CLAUDE_CODE_USE_BEDROCK',
        'CLAUDE_CODE_USE_VERTEX','CLAUDE_CODE_USE_FOUNDRY')) {
        if ([Environment]::GetEnvironmentVariable($key,'Process')) {
            throw "Conflicting or host-managed provider setting: $key. Consult administrator."
        }
    }
    if ($env:ANTHROPIC_BASE_URL -and $env:ANTHROPIC_BASE_URL.TrimEnd('/') -ne 'http://127.0.0.1:8080') {
        throw 'Existing nonlocal ANTHROPIC_BASE_URL; review approved configuration first.'
    }
    $null = Get-Command claude -ErrorAction Stop
}
# All tests use synthetic prompts, fixed loopback, and never invoke model-generated tools.
$checkArgs = @((Join-Path $PSScriptRoot 'compatibility_check.py'),'--sha256',$sha,'--context',$context,'--timeout',$TimeoutSeconds)
if ($ReportPath) { $checkArgs += @('--report',$ReportPath) }
python @checkArgs
if ($LASTEXITCODE -ne 0) { throw 'Local API compatibility failed; Claude Code will not launch.' }
if ($VerifyOnly) { return }
$compactWindow = [string][int][Math]::Floor([int]$context * 0.75)
$settings = @{
    ANTHROPIC_BASE_URL = 'http://127.0.0.1:8080'
    ANTHROPIC_AUTH_TOKEN = 'local-session'
    ANTHROPIC_API_KEY = $null
    ANTHROPIC_MODEL = $alias
    ANTHROPIC_DEFAULT_OPUS_MODEL = $alias
    ANTHROPIC_DEFAULT_SONNET_MODEL = $alias
    ANTHROPIC_DEFAULT_HAIKU_MODEL = $alias
    ANTHROPIC_SMALL_FAST_MODEL = $alias
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1'
    CLAUDE_CODE_AUTO_COMPACT_WINDOW = $compactWindow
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
        & claude --model $alias
        if ($LASTEXITCODE -ne 0) { throw 'Claude Code exited unsuccessfully; no alternate provider attempted by wrapper.' }
    }
} finally {
    if ($pushed) { Pop-Location }
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key,$old[$key],'Process') }
    # Keep smoke workspace for inspection. No recursive deletion of agent-created files.
    if ($smokeDir) { Write-Host "Synthetic workspace retained: $smokeDir" }
}
