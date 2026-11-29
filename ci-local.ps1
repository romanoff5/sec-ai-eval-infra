# Local checks only. No AWS credentials, apply, deployment or remote CI.
$ErrorActionPreference = 'Stop'
foreach ($tool in @('terraform','python','bash')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "Required local tool missing: $tool" }
}
Push-Location $PSScriptRoot
try {
    terraform init -backend=false -input=false -lockfile=readonly
    if ($LASTEXITCODE -ne 0) { throw 'Terraform init failed' }
    terraform fmt -check -recursive
    if ($LASTEXITCODE -ne 0) { throw 'Terraform formatting check failed; run terraform fmt -recursive and review' }
    terraform validate
    if ($LASTEXITCODE -ne 0) { throw 'Terraform validate failed' }
    terraform test -filter=tests/guardrails.tftest.hcl
    if ($LASTEXITCODE -ne 0) { throw 'Mocked Terraform tests failed' }
    foreach ($script in (Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.ps1' -File)) {
        $tokens = $null
        $errors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($script.FullName,[ref]$tokens,[ref]$errors)
        if ($errors.Count -gt 0) { throw "PowerShell parse errors in $($script.Name): $errors" }
    }
    python -m unittest discover -s tests -p 'test_*.py' -v
    if ($LASTEXITCODE -ne 0) { throw 'Offline bootstrap checks failed' }
} finally { Pop-Location }
