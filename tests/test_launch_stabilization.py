"""Offline behavioral launch guard tests, no AWS or Terraform credentials."""
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def function(source, name):
    text = (ROOT / source).read_text(encoding="utf-8")
    return re.search(r"function " + name + r"[ (].*?\n}\n", text, re.S).group(0)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
class LaunchStabilizationTests(unittest.TestCase):
    def run_ps(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "test.ps1"
            path.write_bytes(("$ErrorActionPreference = 'Stop'\n" + script).encode("utf-8"))
            result = subprocess.run(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(path)],
                capture_output=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode().splitlines()

    def test_price_uses_exact_pool_and_latest_observation(self):
        rows = [
            dict(InstanceType="g6e.xlarge", AvailabilityZone="eu-north-1a", SpotPrice="0.50", Timestamp="2026-01-01T10:00:00Z"),
            dict(InstanceType="g6e.xlarge", AvailabilityZone="eu-north-1b", SpotPrice="0.20", Timestamp="2026-01-01T12:00:00Z"),
            dict(InstanceType="g6e.2xlarge", AvailabilityZone="eu-north-1a", SpotPrice="0.10", Timestamp="2026-01-01T12:00:00Z"),
            dict(InstanceType="g6e.xlarge", AvailabilityZone="eu-north-1a", SpotPrice="1.20", Timestamp="2026-01-01T11:00:00Z"),
        ]
        script = function("preflight.ps1", "Get-SpotPriceVerdict")
        script += "\n$rows = '" + json.dumps(rows) + "' | ConvertFrom-Json\n"
        script += """(Get-SpotPriceVerdict $rows 'g6e.xlarge' 'eu-north-1a' 0.8).Status
(Get-SpotPriceVerdict $rows 'g6e.xlarge' 'eu-north-1b' 0.8).Status
(Get-SpotPriceVerdict $rows 'g6e.xlarge' 'eu-north-1c' 0.8).Status
(Get-SpotPriceVerdict $rows 'g6e.xlarge' 'eu-north-1a' 1.2).Status
"""
        self.assertEqual(self.run_ps(script), ["FAIL", "PASS", "UNKNOWN", "PASS"])

    def test_auto_selection_picks_cheapest_eligible_candidate(self):
        script = function("llm.ps1", "Select-AutoCandidate") + """
function Row($p, $price, $max, $score, $vcpu) { [pscustomobject]@{ Profile=$p; Price=$price; MaxPrice=$max; Score=$score; VCpus=$vcpu; QuotaVCpus=8 } }
$rows = @(
  (Row 'g6e' 0.69 0.80 9 4),
  (Row 'g7'  0.48 0.60 8 8),
  (Row 'g7-tie' 0.48 0.60 9 8),
  (Row 'over-max' 0.30 0.25 10 4),
  (Row 'low-score' 0.20 0.60 4 4),
  (Row 'no-score' 0.10 0.60 $null 4),
  (Row 'no-quote' $null 0.60 10 4),
  (Row 'too-big' 0.15 0.60 10 16))
(Select-AutoCandidate $rows 5).Profile
($rows | ForEach-Object { $_.Profile + '=' + $_.Reason }) -join ';'
$none = @((Row 'x' 0.70 0.60 9 4))
if ($null -eq (Select-AutoCandidate $none 5)) { 'NONE' }
"""
        out = self.run_ps(script)
        self.assertEqual(out[0], "g7-tie")
        reasons = dict(item.split("=", 1) for item in out[1].split(";"))
        self.assertEqual(reasons["over-max"], "price above profile max")
        self.assertEqual(reasons["low-score"], "placement score below 5")
        self.assertEqual(reasons["no-score"], "placement score unavailable")
        self.assertEqual(reasons["no-quote"], "no Spot quote")
        self.assertEqual(reasons["too-big"], "vCPUs exceed Spot quota")
        self.assertEqual(out[2], "NONE")

    def test_routing_verdict(self):
        script = function("claude-local.ps1", "Get-RoutingVerdict") + """
(Get-RoutingVerdict @('127.0.0.1|8080') 8080 $true 12).Status
(Get-RoutingVerdict @('127.0.0.1|8080','::1|8080') 8080 $true 12).Status
$v = Get-RoutingVerdict @('127.0.0.1|8080','160.79.104.10|443') 8080 $true 12; $v.Status; $v.External -join ','
(Get-RoutingVerdict @('127.0.0.1|8081') 8080 $true 12).Reasons -join ';'
(Get-RoutingVerdict @() 8080 $true 12).Reasons -join ';'
(Get-RoutingVerdict @('127.0.0.1|8080') 8080 $false 12).Reasons -join ';'
(Get-RoutingVerdict @('127.0.0.1|8080') 8080 $true 0).Reasons -join ';'
(Get-RoutingVerdict @('127.0.0.1|8080') 8080 $false 100 $true).Reasons -join ';'
"""
        self.assertEqual(self.run_ps(script), [
            "PASS", "PASS", "FAIL", "160.79.104.10|443",
            "non-tunnel connection observed;no tunnel connection observed",
            "no tunnel connection observed",
            "synthetic reply mismatch",
            "self-hosted server processed no prompt tokens",
            "Claude CLI timed out;synthetic reply mismatch"])

    def test_api_evidence_covers_server_options(self):
        script = function("claude-local.ps1", "Test-CompatEvidence") + """
$FullCheck=$false; $VerifyOnly=$false; $EvidenceMaxAgeDays=7
$alias='a'; $image='i'; $reasoning='off'; $claudeVersion='2.1'; $evidenceFile=Join-Path $PSScriptRoot 'e.json'
$record=[ordered]@{schema_version=1;status='PASS';coverage='api';alias='a';image='i';reasoning='off';options_sha256='one';claude_version='2.1';completed_utc=[datetime]::UtcNow.ToString('o')}
foreach ($case in @(@('one','one'), @('one','two'), @('',''), @($null,'one'))) {
  $record.options_sha256=$case[0]; $record | ConvertTo-Json | Set-Content -LiteralPath $evidenceFile
  $identity=[pscustomobject]@{Options=$case[1]}
  [bool](Test-CompatEvidence)
}"""
        self.assertEqual(self.run_ps(script), ["True", "False", "False", "False"])

    def test_separate_claude_folder(self):
        script = function("routing-guard.ps1", "Resolve-ClaudeConfigDir") + """
$good=Join-Path $PSScriptRoot 'home'; $signedIn=Join-Path $PSScriptRoot 'signed-in'
$null=New-Item -ItemType Directory $good, $signedIn; Set-Content (Join-Path $signedIn '.credentials.json') '{}'
(Resolve-ClaudeConfigDir ($good + [IO.Path]::DirectorySeparatorChar)) -ceq (Resolve-Path $good).ProviderPath
foreach ($p in @($signedIn, (Join-Path $HOME '.claude'), 'relative', (Join-Path $PSScriptRoot 'absent'))) {
  try { $null=Resolve-ClaudeConfigDir $p; 'ACCEPTED' } catch { 'REFUSED' }
}"""
        self.assertEqual(self.run_ps(script), ["True"] + ["REFUSED"] * 4)

    def test_routing_capture_is_tool_less_and_cleans_up(self):
        local = (ROOT / "claude-local.ps1").read_text(encoding="utf-8")
        llm = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        self.assertIn("Get-RoutingArguments ([bool]$ClaudeConfigDir) $alias $debugLog", local)
        arguments = self.run_ps(function("claude-local.ps1", "Get-RoutingArguments") +
                                "foreach ($s in $false, $true) { ConvertTo-Json -Compress @(Get-RoutingArguments $s 'a' 'log') }")
        common = ["--model", "a", "--print", "--tools", "", "--max-turns", "1", "--debug-file", "log", "Return exactly the word READY."]
        self.assertEqual([json.loads(line) for line in arguments], [["--bare", *common], ["--strict-mcp-config", *common]])
        # Claude Code clamps auto-compaction to >= 100k tokens; smaller contexts must be refused.
        self.assertIn("$clientProfile, $clientArgs = 'bare', @('--bare')\nif ($ClaudeConfigDir) {", local)
        self.assertIn("& $claudeExe @clientArgs --model $alias @ClaudeArgs", local)
        self.assertIn("& $claudeExe @clientArgs --model $alias --print", local)
        self.assertIn("ANTHROPIC_API_KEY = 'local-session'", local)
        limits = (ROOT / "client-limits.ps1").read_text(encoding="utf-8")
        self.assertIn("$minCompact = 100000", limits)
        self.assertIn("Fits = ($Context -ge $minCompact + $maxOutput)", limits)
        refusal = 'if (-not $limits.Fits) {\n    throw "Context $context is too small for Claude Code'
        self.assertIn(refusal, local)
        self.assertLess(local.index(refusal), local.index("CLAUDE_CODE_AUTO_COMPACT_WINDOW = $compactWindow"))
        self.assertNotIn("Remove-NetFirewallRule", local)
        self.assertIn("Assert-ClaudeFirewall $claudeExe", local)
        self.assertNotIn("throw 'Claude CLI timed out", local)
        self.assertIn("connection_attempts = @($attempts)", local)
        self.assertIn("-not $RoutingEvidence -and (-not $ApprovedLocalRouting -or -not $NetworkIsolationVerified)", local)
        self.assertIn("Run Claude Code in a non-elevated PowerShell", local)
        self.assertLess(local.index("Assert-RoutingEvidence $evidence"), local.index("python @checkArgs"))
        self.assertIn("routingEvidenceRef must be an existing absolute local JSON file", llm)
        self.assertIn("Run llm.ps1 routing-check again.", llm)

    def test_on_demand_price_verdict(self):
        def product(price, unit="Hrs"):
            return json.dumps({"terms": {"OnDemand": {"X.Y": {"priceDimensions": {"X.Y.Z": {"unit": unit, "pricePerUnit": {"USD": price}}}}}}})
        cases = {"published_below": [product("1.2000000000")], "zero": [product("0.0000000000")],
                 "two_prices": [product("1.20"), product("1.30")], "none": []}
        script = function("preflight.ps1", "Get-OnDemandPriceVerdict")
        script += "$cases = '" + json.dumps(cases).replace("'", "''") + "' | ConvertFrom-Json\n"
        script += """(Get-OnDemandPriceVerdict $cases.published_below 1.2).Status
(Get-OnDemandPriceVerdict $cases.published_below 1.19).Status
(Get-OnDemandPriceVerdict $cases.zero 5).Status
(Get-OnDemandPriceVerdict $cases.two_prices 5).Status
(Get-OnDemandPriceVerdict $cases.none 5).Status
"""
        self.assertEqual(self.run_ps(script), ["PASS", "FAIL", "UNKNOWN", "UNKNOWN", "UNKNOWN"])

    def test_on_demand_is_opt_in_everywhere(self):
        pre = (ROOT / "preflight.ps1").read_text(encoding="utf-8")
        llm = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        main = (ROOT / "main.tf").read_text(encoding="utf-8")
        self.assertIn("[ValidateSet('spot','on-demand')][string]$PurchaseOption = 'spot'", pre)
        self.assertIn("if ($PurchaseOption -eq 'spot') {\n            $dry += @('--instance-market-options'", pre)
        self.assertIn("'L-DB2E81BA'", pre)
        self.assertIn("$mandatory += $(if ($PurchaseOption -eq 'spot') { 'spot_price' } else { 'on_demand_price' })", pre)
        self.assertIn("-not $AllowOnDemand) { Fail", llm)
        self.assertIn("'on-demand is never auto-selected'", llm)
        self.assertIn('for_each = var.purchase_option == "spot" ? [1] : []', main)

    def test_auto_selection_excludes_on_demand(self):
        script = function("llm.ps1", "Select-AutoCandidate") + """
$rows = @([pscustomobject]@{ Profile='od'; Market='on-demand'; Price=0.01; MaxPrice=9; Score=10; VCpus=4; QuotaVCpus=8 },
          [pscustomobject]@{ Profile='spot'; Market='spot'; Price=0.50; MaxPrice=0.60; Score=9; VCpus=8; QuotaVCpus=8 })
(Select-AutoCandidate $rows 5).Profile
$rows[0].Reason
"""
        self.assertEqual(self.run_ps(script), ["spot", "on-demand is never auto-selected"])

    def test_auto_selection_has_no_fallback_and_limited_commands(self):
        text = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        self.assertIn("-Model auto applies only to start, resume, preflight and plan", text)
        self.assertIn("It is not replaced by another candidate if the launch fails", text)

    def test_only_exact_aws_managed_ssm_policy_is_accepted(self):
        script = function("preflight.ps1", "Get-ProfileVerdict") + """
$ssm = [pscustomobject]@{PolicyArn='arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore'}
$extra = [pscustomobject]@{PolicyArn='arn:aws:iam::aws:policy/AdministratorAccess'}
$lookalike = [pscustomobject]@{PolicyArn='arn:aws:iam::123456789012:policy/AmazonSSMManagedInstanceCore'}
(Get-ProfileVerdict @($ssm) @()).Status
(Get-ProfileVerdict @($ssm,$extra) @()).Status
(Get-ProfileVerdict @($ssm) @('inline')).Status
(Get-ProfileVerdict @($lookalike) @()).Status
(Get-ProfileVerdict @() @()).Status
"""
        self.assertEqual(self.run_ps(script), ["PASS", "FAIL", "FAIL", "FAIL", "FAIL"])

    def test_retained_volume_must_be_available_encrypted_and_same_az(self):
        script = function("preflight.ps1", "Get-VolumeVerdict") + """
$v = [pscustomobject]@{AvailabilityZone='eu-north-1a';State='available';Encrypted=$true}
(Get-VolumeVerdict $v 'eu-north-1a').Status
(Get-VolumeVerdict $v 'eu-north-1b').Status
$v.State='in-use'
(Get-VolumeVerdict $v 'eu-north-1a').Status
$v.State='available'
$v.Encrypted=$false
(Get-VolumeVerdict $v 'eu-north-1a').Status
(Get-VolumeVerdict $null 'eu-north-1a').Status
"""
        self.assertEqual(self.run_ps(script), ["PASS", "FAIL", "FAIL", "FAIL", "FAIL"])

    def test_aws_failure_classification(self):
        script = function("llm.ps1", "Get-LaunchFailureClass") + """
Get-LaunchFailureClass 'Server.InsufficientInstanceCapacity'
Get-LaunchFailureClass 'SpotMaxPriceTooLow'
Get-LaunchFailureClass 'MaxSpotInstanceCountExceeded'
Get-LaunchFailureClass 'Client.UnauthorizedOperation'
Get-LaunchFailureClass 'RequestLimitExceeded'
Get-LaunchFailureClass 'another error'
"""
        self.assertEqual(self.run_ps(script), [
            "CAPACITY_UNAVAILABLE", "PRICE_ABOVE_LIMIT", "QUOTA_EXCEEDED",
            "AUTHORIZATION_DENIED", "THROTTLED", "UNKNOWN",
        ])

    def test_price_check_calls_read_only_aws_and_blocks_selected_pool(self):
        # Execute the actual spot_price Test-Check block with a fake AWS JSON response.
        script = function("preflight.ps1", "Get-SpotPriceVerdict") + """
$InstanceType = 'g6e.xlarge'
$AuthorizedAz = 'eu-north-1a'
$SpotMaxPrice = 0.80
function Invoke-AwsJson([string[]]$Arguments) {
    if ($Arguments[0] -ne 'ec2' -or $Arguments[1] -ne 'describe-spot-price-history') {
        throw 'Unexpected AWS operation'
    }
    if ($Arguments -notcontains 'g6e.xlarge' -or $Arguments -notcontains 'Linux/UNIX') {
        throw 'Missing required price arguments'
    }
    [pscustomobject]@{SpotPriceHistory=@(
        [pscustomobject]@{InstanceType='g6e.xlarge';AvailabilityZone='eu-north-1a';SpotPrice='1.20';Timestamp='2026-01-01T10:00:00Z'}
        [pscustomobject]@{InstanceType='g6e.xlarge';AvailabilityZone='eu-north-1b';SpotPrice='0.60';Timestamp='2026-01-01T10:00:00Z'}
    )}
}
function Add-Check($Name,$Status,$Detail) { Write-Output "$Name $Status" }
function Write-Host { param([Parameter(ValueFromRemainingArguments=$true)]$Ignored) }
"""
        script += "\n$path = '" + str(ROOT / "preflight.ps1").replace("'", "''") + "'\n"
        script += """
$tokens=$null; $errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($path,[ref]$tokens,[ref]$errors)
if ($errors.Count) { throw 'Preflight parse error' }
$cmd=$ast.Find({param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Test-Check' -and $n.CommandElements[1].Value -eq 'spot_price'},$true)
if (-not $cmd) { throw 'Price check missing' }
& ($cmd.CommandElements[2].ScriptBlock.GetScriptBlock())
"""
        self.assertEqual(self.run_ps(script), ["spot_price FAIL"])


if __name__ == "__main__":
    unittest.main()
