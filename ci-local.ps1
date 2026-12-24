#Requires -Version 7.0
# PowerShell 7+: isolated committed-tree checks only; no AWS deployment.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
foreach ($tool in @('git','terraform','python')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "Required local tool missing: $tool" }
}
# On Windows, 'bash' on PATH is often the WSL launcher (System32\bash.exe), which runs
# a different OS and does not inherit the test environment. Require Git Bash there.
$bashPath = $env:SEC_AI_BASH
if (-not $bashPath) {
    if ($IsWindows) {
        $gitExec = git --exec-path
        if ($LASTEXITCODE -eq 0 -and $gitExec) {
            $gitRoot = Split-Path (Split-Path (Split-Path $gitExec -Parent) -Parent) -Parent
            $candidate = Join-Path $gitRoot 'bin\bash.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { $bashPath = $candidate }
        }
    } else {
        $bashPath = (Get-Command bash -ErrorAction SilentlyContinue).Source
    }
}
if (-not $bashPath -or -not (Test-Path -LiteralPath $bashPath -PathType Leaf)) {
    throw 'Git Bash (Windows) or bash (Linux/macOS) is required; set SEC_AI_BASH to its full path.'
}
if ($IsWindows -and $bashPath -match '\\(System32|SysWOW64)\\bash\.exe$') {
    throw 'WSL bash is not supported for offline tests; set SEC_AI_BASH to Git Bash.'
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
$suites = [ordered]@{}
$containers = @()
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
        SEC_AI_BASH = $bashPath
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
    # Same interpreters as the GitHub workflow matrix, plus the default python. The suites do not
    # depend on each other or on Terraform, so they run in the background from here.
    $supported = @('3.13','3.14')
    $candidates = @(@{ File = 'python'; Prefix = @() })
    foreach ($v in $supported) { $candidates += @{ File = "python$v"; Prefix = @() }, @{ File = 'py'; Prefix = @("-$v") } }
    foreach ($c in $candidates) {
        if (-not (Get-Command $c.File -CommandType Application -ErrorAction SilentlyContinue)) { continue }
        $version = & $c.File @($c.Prefix) -c 'import sys; print(sys.version_info[0], sys.version_info[1], sep=chr(46))' 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $version -or $suites.Contains([string]$version)) { continue }
        $log = Join-Path $temp "python-$version"
        $suites[[string]$version] = @{ Log = $log; Process = Start-Process -FilePath $c.File -WorkingDirectory $source -NoNewWindow -PassThru `
            -ArgumentList ($c.Prefix + @('-m','unittest','discover','-s','tests','-p','test_*.py','-v')) `
            -RedirectStandardOutput "$log.out" -RedirectStandardError "$log.err" }
        $null = $suites[[string]$version].Process.Handle  # Keeps ExitCode readable after exit.
    }
    # The same suite on Linux, which the guest scripts and local mode also support. The container has no
    # network and gets only the committed tree, with the line endings of a Linux checkout.
    $linuxImages = [ordered]@{
        '3.13' = 'python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7'
        '3.14' = 'python:3.14-slim-bookworm@sha256:4d84f2ac464feeb211ba2fdc3e8766446938404b01ab71b16171404119d20b85'
    }
    $docker = $null
    if (Get-Command docker -CommandType Application -ErrorAction SilentlyContinue) {
        $docker = docker version --format '{{.Server.Os}}' 2>$null
        if ($LASTEXITCODE -ne 0) { $docker = $null }
    }
    if ($docker -eq 'linux') {
        $linuxArchive = Join-Path $temp 'source-linux.zip'
        git -C $root -c core.autocrlf=false archive --format=zip "--output=$linuxArchive" $commit
        if ($LASTEXITCODE -ne 0) { throw 'Git archive for Linux failed' }
        foreach ($v in $linuxImages.Keys) {
            $log = Join-Path $temp "linux-$v"
            $name = 'sec-ai-ci-' + [guid]::NewGuid().ToString('N')
            $containers += $name
            $suites["linux-$v"] = @{ Log = $log; Process = Start-Process -FilePath 'docker' -NoNewWindow -PassThru -ArgumentList @(
                'run','--rm','--init','--name',$name,'--network','none','--user','1000:1000','--read-only','--tmpfs','/tmp:exec,mode=1777',
                '--cap-drop','ALL','--security-opt','no-new-privileges','-e','HOME=/tmp','-v',"`"${linuxArchive}:/source.zip:ro`"",$linuxImages[$v],
                'sh','-c','"python -m zipfile -e /source.zip /tmp/work && cd /tmp/work && exec python -m unittest discover -s tests -p ''test_*.py'' -v"') `
                -RedirectStandardOutput "$log.out" -RedirectStandardError "$log.err" }
            $null = $suites["linux-$v"].Process.Handle
        }
    }
    terraform init -backend=false -input=false -lockfile=readonly
    if ($LASTEXITCODE -ne 0) { throw 'Terraform init failed' }
    $checks.Add('terraform_init')
    terraform fmt -check -recursive
    if ($LASTEXITCODE -ne 0) { throw 'Terraform formatting failed; fix in repository, commit and rerun' }
    $checks.Add('terraform_fmt')
    terraform validate
    if ($LASTEXITCODE -ne 0) { throw 'Terraform validate failed' }
    $checks.Add('terraform_validate')
    # Terraform matches -filter against OS-native paths; a forward slash on Windows
    # silently selects zero files and still exits 0. Count executed runs explicitly.
    $mockFile = Join-Path 'tests' 'guardrails.tftest.hcl'
    $expectedRuns = @(Select-String -LiteralPath $mockFile -Pattern '^run\s+"' -CaseSensitive).Count
    if ($expectedRuns -lt 1) { throw 'No mocked Terraform run blocks found' }
    $testOutput = @(terraform test "-filter=$mockFile" -no-color 2>&1 | ForEach-Object { "$_" })
    $testExit = $LASTEXITCODE
    $testOutput | Out-Host
    if ($testExit -ne 0) { throw 'Mocked Terraform tests failed' }
    $summary = $testOutput | Select-String -Pattern '(\d+) passed, (\d+) failed' | Select-Object -Last 1
    if (-not $summary -or [int]$summary.Matches[0].Groups[1].Value -ne $expectedRuns -or
        [int]$summary.Matches[0].Groups[2].Value -ne 0) {
        throw "Mocked Terraform tests did not execute all $expectedRuns run blocks"
    }
    $checks.Add('terraform_mock_tests')
    foreach ($script in (Get-ChildItem -LiteralPath $source -Filter '*.ps1' -File -Recurse)) {
        $tokens = $null
        $errors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile($script.FullName,[ref]$tokens,[ref]$errors)
        if ($errors.Count -gt 0) { throw "PowerShell parse errors in $($script.Name)" }
    }
    $checks.Add('powershell_parse')
    foreach ($s in $suites.Values) { $s.Process.WaitForExit() }
    $failed = @()
    foreach ($version in $suites.Keys) {
        $s = $suites[$version]
        Write-Host "--- Python $version (exit $($s.Process.ExitCode))"
        Get-Content -LiteralPath "$($s.Log).err" | Out-Host
        if ($s.Process.ExitCode -ne 0) { $failed += $version }
        # A run that finds no tests must not count as a pass.
        elseif (-not (Select-String -LiteralPath "$($s.Log).err" -Pattern '^Ran [1-9][0-9]* tests? in')) { $failed += "$version (no tests ran)" }
    }
    $native = @($suites.Keys | Where-Object { $_ -notlike 'linux-*' })
    $linux = @($suites.Keys | Where-Object { $_ -like 'linux-*' } | ForEach-Object { $_.Substring(6) })
    if ($native.Count -eq 0) { throw 'No usable Python interpreter' }
    if ($failed) { throw "Offline Python tests failed on: $($failed -join ', ')" }
    $missing = @($supported | Where-Object { $_ -notin $native })
    if ($missing) { Write-Warning "Not tested: Python $($missing -join ', ') is not installed; the GitHub workflow covers it." }
    $skipped = 0
    if ($linux) {
        $counts = foreach ($v in $linux) { Select-String -LiteralPath "$($suites["linux-$v"].Log).err" -Pattern '^OK \(skipped=(\d+)\)' | ForEach-Object { [int]$_.Matches[0].Groups[1].Value } }
        $skipped = [int]($counts | Measure-Object -Maximum).Maximum
        Write-Host "Linux: Python $($linux -join ', ') passed; $skipped tests skipped, mostly because the image has no PowerShell."
    } else { Write-Warning 'Not tested on Linux: Docker with Linux containers is not available.' }
    $checks.Add('python_tests')
    $record = [ordered]@{
        schema_version = 1
        commit = $commit
        status = 'PASS'
        checks = $checks.ToArray()
        python_versions = $native
        linux_python_versions = $linux
        linux_tests_skipped = $skipped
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
    # Ending the docker command does not end its container.
    foreach ($name in $containers) { docker rm --force $name 2>$null | Out-Null }
    foreach ($s in $suites.Values) { if (-not $s.Process.HasExited) { $s.Process.Kill($true); $s.Process.WaitForExit() } }
    if ($pushed) { Pop-Location }
    foreach ($key in $old.Keys) { [Environment]::SetEnvironmentVariable($key,$old[$key],'Process') }
    Remove-Item -LiteralPath $temp -Recurse -Force
}
