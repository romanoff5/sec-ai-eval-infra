#Requires -Version 7.0
[CmdletBinding()]
param(
    [ValidateRange(1,1800)][int]$TimeoutSeconds = 900,
    [ValidateRange(1024,65535)][int]$LocalPort = 8080,
    # Workstation mode: state file written by llm-local.ps1.
    [string]$LocalState
)
# PowerShell 7+. Read-only readiness and model identity check.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'runtime-identity.ps1')
$identity = Get-RuntimeIdentity $PSScriptRoot $LocalState
if ($LocalState) { $LocalPort = $identity.Port }
$sha, $context = $identity.Sha, $identity.Context
$clock = [Diagnostics.Stopwatch]::StartNew()
while ($clock.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
    if ($LocalState) { Assert-LocalServer $identity }  # Stop at once if the server exited.
    $ready = $false
    try {
        $remaining = [Math]::Max(1,[Math]::Ceiling($TimeoutSeconds - $clock.Elapsed.TotalSeconds))
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$LocalPort/health" -TimeoutSec ([Math]::Min(5,$remaining)) -NoProxy -MaximumRedirection 0
        $ready = $health.status -eq 'ok'
    } catch { }
    if ($ready) {
        # A healthy but wrong server is not ready for this deployment.
        python (Join-Path $PSScriptRoot 'compatibility_check.py') --sha256 $sha --context $context --identity-only --timeout 5 --port $LocalPort --alias-prefix $($identity.Mode)
        if ($LASTEXITCODE -ne 0) { throw 'Healthy endpoint did not pass runtime identity verification' }
        exit 0
    }
    Start-Sleep -Seconds ([Math]::Min(5,[Math]::Max(0,[Math]::Floor($TimeoutSeconds - $clock.Elapsed.TotalSeconds))))
}
Write-Error 'Inference readiness timeout; inspect the SSM tunnel and guest status, or llm-local.ps1 logs' -ErrorAction Continue
exit 1
