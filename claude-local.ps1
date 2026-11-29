# Run in a separate PowerShell while connect.ps1 is active.
$settings = @{
    ANTHROPIC_BASE_URL = 'http://127.0.0.1:8080'
    ANTHROPIC_AUTH_TOKEN = 'local-session'
    ANTHROPIC_API_KEY = $null
    ANTHROPIC_MODEL = 'local-model'
    ANTHROPIC_DEFAULT_OPUS_MODEL = 'local-model'
    ANTHROPIC_DEFAULT_SONNET_MODEL = 'local-model'
    ANTHROPIC_DEFAULT_HAIKU_MODEL = 'local-model'
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1'
    CLAUDE_CODE_AUTO_COMPACT_WINDOW = '24576'
    CLAUDE_CODE_USE_BEDROCK = $null
    CLAUDE_CODE_USE_VERTEX = $null
    CLAUDE_CODE_USE_FOUNDRY = $null
}
$old = @{}
try {
    $health = Invoke-RestMethod 'http://127.0.0.1:8080/health' -TimeoutSec 10
    if ($health.status -ne 'ok') { throw 'Local inference is not ready' }
    foreach ($key in $settings.Keys) {
        $old[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $settings[$key], 'Process')
    }
    claude --model local-model @args
} finally {
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key, $old[$key], 'Process') }
}
