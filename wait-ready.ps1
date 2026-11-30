#Requires -Version 7.0
[CmdletBinding()]
param(
    [ValidateRange(1,1800)][int]$TimeoutSeconds = 900,
    [ValidateRange(1024,65535)][int]$LocalPort = 8080
)
# PowerShell 7+. Read-only readiness and model identity check.
$ErrorActionPreference = 'Stop'
function Get-StateOutput([string]$Name) {
    $value = terraform "-chdir=$PSScriptRoot" output -raw $Name
    if ($LASTEXITCODE -ne 0 -or -not $value) { throw "Cannot read Terraform output: $Name" }
    return [string]$value
}
$sha = Get-StateOutput 'model_artifact_sha256'
$context = Get-StateOutput 'model_context_size'
if ($sha -cnotmatch '^[a-f0-9]{64}$' -or $context -notmatch '^[0-9]+$' -or
    [int]$context -lt 2048 -or [int]$context -gt 262144) { throw 'Invalid expected model identity in state' }
$clock = [Diagnostics.Stopwatch]::StartNew()
while ($clock.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
    $ready = $false
    try {
        $remaining = [Math]::Max(1,[Math]::Ceiling($TimeoutSeconds - $clock.Elapsed.TotalSeconds))
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$LocalPort/health" -TimeoutSec ([Math]::Min(5,$remaining)) -NoProxy -MaximumRedirection 0
        $ready = $health.status -eq 'ok'
    } catch { }
    if ($ready) {
        # A healthy but wrong server is not ready for this deployment.
        python (Join-Path $PSScriptRoot 'compatibility_check.py') --sha256 $sha --context $context --identity-only --timeout 5 --port $LocalPort
        if ($LASTEXITCODE -ne 0) { throw 'Healthy endpoint did not pass runtime identity verification' }
        exit 0
    }
    Start-Sleep -Seconds ([Math]::Min(5,[Math]::Max(0,[Math]::Floor($TimeoutSeconds - $clock.Elapsed.TotalSeconds))))
}
Write-Error 'Inference readiness timeout; inspect SSM tunnel and guest status' -ErrorAction Continue
exit 1
