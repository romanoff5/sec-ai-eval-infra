#Requires -Version 7.0
# Explicit administrator operation. No automatic elevation, firewall reset or policy override.
[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateSet('Status','Install','Remove')][string]$Action = 'Status',
    [string]$ClaudeExe
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'routing-guard.ps1')
if (-not $IsWindows) { throw 'Windows is required.' }
$exe = Resolve-LocalClaudeExe $ClaudeExe
$name = Get-ClaudeFirewallName $exe
if ($Action -eq 'Status') {
    $null = Assert-ClaudeFirewall $exe
    Write-Host "PASS: active outbound block for $exe ($name)."
    return
}
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Install/Remove must be performed separately by an authorized administrator. Do not elevate the agent.'
}
$existing = @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop | Where-Object Name -eq $name)
if ($Action -eq 'Install') {
    if ($existing.Count) {
        $null = Assert-ClaudeFirewall $exe
        Write-Host "Already installed and active: $name"
        return
    }
    if ($PSCmdlet.ShouldProcess($exe, 'Install persistent program-specific outbound block')) {
        New-NetFirewallRule -Name $name -DisplayName $name -Description 'sec-ai-eval: block direct non-loopback inference client traffic' -PolicyStore PersistentStore -Direction Outbound -Action Block -Profile Any -Program $exe -RemoteAddress (Get-ClaudeBlockedAddresses) -Protocol Any -Enabled True -ErrorAction Stop | Out-Null
        $null = Assert-ClaudeFirewall $exe
        Write-Host "Installed active block: $name. It remains installed after the session."
    }
} elseif ($Action -eq 'Remove') {
    if ($existing.Count -ne 1 -or ($existing[0] | Get-NetFirewallApplicationFilter -ErrorAction Stop).Program -ine $exe -or $existing[0].Description -cne 'sec-ai-eval: block direct non-loopback inference client traffic') {
        throw 'No uniquely matching project-owned local rule to remove. Inspect manually.'
    }
    if ($PSCmdlet.ShouldProcess($name, 'Remove project-owned local outbound block after all local sessions have stopped')) {
        if ((Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($exe)) -ErrorAction SilentlyContinue | Where-Object Path -eq $exe)) {
            throw 'Stop all sessions using this executable first.'
        }
        Remove-NetFirewallRule -Name $name -PolicyStore PersistentStore -ErrorAction Stop
    }
}
