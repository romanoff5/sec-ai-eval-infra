[CmdletBinding()]
param([ValidateRange(1,1800)][int]$TimeoutSeconds = 900)
# Read-only local readiness check. Keep an authorized SSM tunnel open.
$ErrorActionPreference = 'Stop'
$clock = [Diagnostics.Stopwatch]::StartNew()
while ($clock.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
    try {
        $remaining = [Math]::Max(1,[Math]::Ceiling($TimeoutSeconds - $clock.Elapsed.TotalSeconds))
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/health' -TimeoutSec ([Math]::Min(5,$remaining)) -NoProxy
        if ($health.status -eq 'ok') { Write-Host 'Inference API ready (identity not verified)'; exit 0 }
    } catch { }
    Start-Sleep -Seconds ([Math]::Min(5,[Math]::Max(0,[Math]::Floor($TimeoutSeconds - $clock.Elapsed.TotalSeconds))))
}
Write-Error 'Inference readiness timeout; inspect SSM tunnel and guest status' -ErrorAction Continue
exit 1
