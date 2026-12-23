#Requires -Version 7.0
# Shared Claude Code context limits. Dot-source only; no side effects on import.
# Used by claude-local.ps1 (refuses to start the client) and llm.ps1 (refuses to pay for
# compute that the client would then reject), so both always apply the same rule.
function Get-ClaudeContextLimits([int]$Context) {
    # Keep per-response output well inside the small self-hosted window.
    $maxOutput = [int][Math]::Min(16384, [Math]::Floor($Context / 4))
    # Claude Code 2.1.311 clamps CLAUDE_CODE_AUTO_COMPACT_WINDOW to at least 100k tokens (observed
    # live, 2026-12-01). A smaller server context would overflow before compaction.
    $minCompact = 100000
    return [pscustomobject]@{
        MaxOutput = $maxOutput; MinCompact = $minCompact
        Required = $minCompact + $maxOutput; Fits = ($Context -ge $minCompact + $maxOutput)
    }
}
