#Requires -Version 7.0
# Shared runtime identity. Dot-source only; no side effects on import.
# AWS mode reads Terraform outputs. Workstation mode reads the state file written by llm_local.py
# and never calls Terraform or AWS. The alias prefix differs, so a server of one mode never passes
# the identity check of the other, even with the same model on the same port.
function Get-RuntimeIdentity([string]$Root, [string]$LocalState) {
    if ($LocalState) {
        if (-not (Test-Path -LiteralPath $LocalState -PathType Leaf)) { throw 'No local runtime state; run llm_local.py start' }
        $s = Get-Content -LiteralPath $LocalState -Raw | ConvertFrom-Json
        if ($s.schema_version -ne 1 -or $s.mode -cne 'workstation') { throw 'Unsupported local runtime state' }
        $id = [pscustomobject]@{ Mode = 'workstation'; Sha = [string]$s.sha256; Context = [string]$s.context; Alias = [string]$s.alias
            Image = [string]$s.build; Options = [string]$s.options_sha256; Reasoning = [string]$s.reasoning; Port = [int]$s.port; ProcessId = [int]$s.process_id
            # ConvertFrom-Json turns ISO dates into DateTime; compare the round-trip text.
            StartedUtc = $(if ($s.started_utc -is [datetime]) { $s.started_utc.ToUniversalTime().ToString('o') } else { [string]$s.started_utc }) }
    } else {
        $read = {
            param([string]$Name, [bool]$Optional)
            $value = terraform "-chdir=$Root" output -raw $Name 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $value) {
                if ($Optional) { return '' }
                throw "Cannot read Terraform output: $Name (is compute enabled and state present?)"
            }
            return [string]$value
        }
        $id = [pscustomobject]@{ Mode = 'local'; Sha = (& $read 'model_artifact_sha256' $false); Context = (& $read 'model_context_size' $false)
            Alias = (& $read 'model_api_alias' $false); Image = (& $read 'llama_image' $true); Reasoning = (& $read 'llama_reasoning' $true)
            Options = (& $read 'server_options_sha256' $true)
            Port = 0; ProcessId = 0; StartedUtc = '' }
    }
    if ($id.Sha -cnotmatch '^[a-f0-9]{64}$' -or $id.Context -notmatch '^[0-9]+$' -or
        [int]$id.Context -lt 2048 -or [int]$id.Context -gt 262144 -or
        $id.Alias -cne ('{0}-{1}-c{2}' -f $id.Mode, $id.Sha, $id.Context)) {
        throw 'Invalid or inconsistent model identity'
    }
    return $id
}

# Workstation mode only: the loopback port must belong to the server this tool started, not to a
# tunnel or another program that would otherwise receive the prompts.
function Assert-LocalServer($Identity) {
    $p = Get-Process -Id $Identity.ProcessId -ErrorAction SilentlyContinue
    if (-not $p -or $p.ProcessName -ne 'llama-server' -or $p.StartTime.ToUniversalTime().ToString('o') -cne $Identity.StartedUtc) {
        throw 'The local model server is not running; run llm_local.py start'
    }
    # No listener yet means the model is still loading.
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Identity.Port -ErrorAction SilentlyContinue)
    if (@($listeners | Where-Object { $_.OwningProcess -ne $Identity.ProcessId -or $_.LocalAddress -ne '127.0.0.1' }).Count) {
        throw "Port $($Identity.Port) is used by another program"
    }
}
