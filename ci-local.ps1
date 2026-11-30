# PowerShell 7+: isolated committed-tree checks only; no AWS deployment.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
foreach ($tool in @('git','terraform','python','bash')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "Required local tool missing: $tool" }
}
$root = $PSScriptRoot
$commit = git -C $root rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[a-f0-9]{40}$') { throw 'Cannot resolve Git HEAD' }
$dirty = git -C $root status --porcelain --untracked-files=no
if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Commit or discard tracked changes before running release CI' }
$tracked = @(git -C $root ls-tree -r --name-only HEAD)
if ($LASTEXITCODE -ne 0) { throw 'Cannot enumerate committed files' }
foreach ($name in $tracked) {
    if ($name -match '(^|/)(private|\.aws|\.terraform)(/|$)|(^|/)\.env($|\.)|\.tfstate($|\.)|\.tfplan$|\.tfvars(\.json)?$|\.sqlite3($|-)|\.(pem|key|gguf|jsonl)$|(^|/)credentials' -and
        $name -notmatch '(^|/)credentials\.example$') { throw 'Private or sensitive artifact is tracked; review repository before CI' }
}
$tree = @(git -C $root ls-tree -r HEAD)
if ($LASTEXITCODE -ne 0 -or ($tree | Where-Object { $_ -match '^(120000|160000) ' })) {
    throw 'Symlinks/submodules are not supported in isolated release CI'
}
$private = Join-Path $root 'private'
$null = New-Item -ItemType Directory -Force -Path $private
if ((Get-Item -LiteralPath $private -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Private output directory must not be a symlink/junction'
}
$temp = Join-Path ([IO.Path]::GetTempPath()) ("sec-ai-ci-" + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temp
$old = @{}
$pushed = $false
$checks = [System.Collections.Generic.List[string]]::new()
try {
    $archive = Join-Path $temp 'source.zip'
    $source = Join-Path $temp 'source'
    git -C $root archive --format=zip "--output=$archive" $commit
    if ($LASTEXITCODE -ne 0) { throw 'Git archive failed' }
    Expand-Archive -LiteralPath $archive -DestinationPath $source
    # Prevent inherited CLI arguments, provider caches, profiles and TF_VAR overrides.
    foreach ($item in Get-ChildItem Env:) {
        if ($item.Name -match '^(AWS_|TF_|PYTHONPATH$|PYTHONHOME$|PYTHONSTARTUP$|BASH_ENV$)') {
            $old[$item.Name] = $item.Value
            [Environment]::SetEnvironmentVariable($item.Name,$null,'Process')
        }
    }
    $isolated = @{
        AWS_EC2_METADATA_DISABLED = 'true'
        AWS_CONFIG_FILE = (Join-Path $temp 'aws-config')
        AWS_SHARED_CREDENTIALS_FILE = (Join-Path $temp 'aws-credentials')
        TF_CLI_CONFIG_FILE = (Join-Path $temp 'terraform.rc')
        TF_IN_AUTOMATION = '1'
    }
    foreach ($key in $isolated.Keys) {
        if (-not $old.ContainsKey($key)) { $old[$key] = [Environment]::GetEnvironmentVariable($key,'Process') }
        [Environment]::SetEnvironmentVariable($key,$isolated[$key],'Process')
    }
    [IO.File]::WriteAllText($isolated.AWS_CONFIG_FILE,'')
    [IO.File]::WriteAllText($isolated.AWS_SHARED_CREDENTIALS_FILE,'')
    [IO.File]::WriteAllText($isolated.TF_CLI_CONFIG_FILE,"provider_installation {`n  direct {}`n}`n")
    Push-Location $source
    $pushed = $true
    terraform init -backend=false -input=false -lockfile=readonly
    if ($LASTEXITCODE -ne 0) { throw 'Terraform init failed' }
    $checks.Add('terraform_init')
    terraform fmt -check -recursive
    if ($LASTEXITCODE -ne 0) { throw 'Terraform formatting failed; fix in repository, commit and rerun' }
    $checks.Add('terraform_fmt')
    terraform validate
    if ($LASTEXITCODE -ne 0) { throw 'Terraform validate failed' }
    $checks.Add('terraform_validate')
    terraform test -filter=tests/guardrails.tftest.hcl
    if ($LASTEXITCODE -ne 0) { throw 'Mocked Terraform tests failed' }
    $checks.Add('terraform_mock_tests')
    foreach ($script in (Get-ChildItem -LiteralPath $source -Filter '*.ps1' -File -Recurse)) {
        $tokens = $null
        $errors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($script.FullName,[ref]$tokens,[ref]$errors)
        if ($errors.Count -gt 0) { throw "PowerShell parse errors in $($script.Name)" }
    }
    $checks.Add('powershell_parse')
    python -m unittest discover -s tests -p 'test_*.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Offline Python tests failed' }
    $checks.Add('python_tests')
    $record = [ordered]@{
        schema_version = 1
        commit = $commit
        status = 'PASS'
        checks = $checks.ToArray()
        completed_utc = [datetime]::UtcNow.ToString('o')
    }
    $report = Join-Path $private ("ci-" + $commit.Substring(0,12) + "-" + [guid]::NewGuid().ToString('N') + ".json")
    $stream = [IO.File]::Open($report,[IO.FileMode]::CreateNew)
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json -Depth 4))
        $stream.Write($bytes,0,$bytes.Length)
    } finally { $stream.Dispose() }
    Write-Host "Local CI passed for $commit; evidence: $report"
} finally {
    if ($pushed) { Pop-Location }
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key,$old[$key],'Process') }
    Remove-Item -LiteralPath $temp -Recurse -Force
}
