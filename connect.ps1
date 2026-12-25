#Requires -Version 7.0
[CmdletBinding()]
param(
    [string]$Profile,
    [ValidateRange(1024,65535)][int]$LocalPort = 8080,
    # Tunnel-only reconnects after an SSM disconnect; never starts or replaces compute.
    # A session that worked for StableMinutes starts the count again: a working day has more than three
    # short network drops.
    [ValidateRange(0,10)][int]$MaxReconnects = 3,
    [ValidateRange(0,60)][double]$StableMinutes = 5,
    # Periodic loopback /health requests keep tunnel traffic flowing so the account's
    # Session Manager idle-session timeout does not drop it during long tool-only work.
    # /health does not change llama.cpp token counters, so the guest idle watchdog is unaffected.
    [ValidateRange(0,1800)][int]$KeepAliveSeconds = 240
)
$ErrorActionPreference = 'Stop'
function Get-StateOutput([string]$Name) {
    $value = terraform "-chdir=$PSScriptRoot" output -raw $Name
    if ($LASTEXITCODE -ne 0) { throw "Cannot read Terraform output: $Name" }
    return [string]$value
}
function Test-LoopbackPortFree([int]$Port) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    try { $listener.Start(); return $true } catch { return $false } finally { try { $listener.Stop() } catch { } }
}
$id = Get-StateOutput 'instance_id'
if ($id -notmatch '^i-[a-f0-9]+$') { throw 'No running Terraform-managed instance ID' }
$expected = Get-StateOutput 'expected_account_id'
if ($expected -notmatch '^[0-9]{12}$') { throw 'No approved account in Terraform state' }
if (-not $Profile) { $Profile = Get-StateOutput 'aws_profile' }
$authArgs = @('--region','eu-north-1','--no-cli-pager')
if ($Profile) { $authArgs += @('--profile',$Profile) }
if (-not (Get-Command session-manager-plugin -ErrorAction SilentlyContinue)) {
    throw 'AWS Session Manager plugin is not installed or not on PATH; install it before connecting.'
}
$keepAlive = $null
try {
    if ($KeepAliveSeconds -gt 0) {
        $keepAlive = Start-ThreadJob -ArgumentList $LocalPort,$KeepAliveSeconds -ScriptBlock {
            param($Port,$Interval)
            while ($true) {
                Start-Sleep -Seconds $Interval
                try { $null = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -NoProxy -TimeoutSec 10 -MaximumRedirection 0 } catch { }
            }
        }
    }
    $attempt = 0
    while ($true) {
        $actual = aws sts get-caller-identity @authArgs --query Account --output text
        if ($LASTEXITCODE -ne 0 -or $actual -ne $expected) { throw 'AWS account mismatch or identity unavailable; no SSM session opened' }
        if (-not (Test-LoopbackPortFree $LocalPort)) {
            throw "127.0.0.1:$LocalPort is already in use (a local proxy such as Burp, or another tunnel). Stop it or pass -LocalPort."
        }
        Write-Host "Opening SSM tunnel 127.0.0.1:$LocalPort -> ${id}:8080. Keep this window open; Ctrl+C to disconnect."
        $awsArgs = @('ssm','start-session','--target',$id,'--document-name','AWS-StartPortForwardingSession',
            '--parameters',"portNumber=8080,localPortNumber=$LocalPort") + $authArgs
        $opened = [datetime]::UtcNow
        aws @awsArgs
        $code = $LASTEXITCODE
        if (([datetime]::UtcNow - $opened).TotalMinutes -ge $StableMinutes) { $attempt = 0 }
        if ($attempt -ge $MaxReconnects) { break }
        $state = aws ec2 describe-instances --instance-ids $id @authArgs --query 'Reservations[0].Instances[0].State.Name' --output text
        if ($LASTEXITCODE -ne 0 -or $state -ne 'running') {
            throw "SSM session ended and instance state is '$state'; not reconnecting. Run llm.ps1 status, or llm.ps1 launch-diagnostics for the reason."
        }
        $attempt++
        Write-Warning "SSM session ended (exit $code); tunnel reconnect $attempt of $MaxReconnects in 5 seconds. Ctrl+C to stop."
        Start-Sleep -Seconds 5
    }
    if ($code -ne 0) { throw 'SSM session failed or disconnected; check EC2 state and credentials.' }
} finally {
    if ($keepAlive) { Stop-Job $keepAlive -ErrorAction SilentlyContinue; Remove-Job $keepAlive -Force -ErrorAction SilentlyContinue }
}
