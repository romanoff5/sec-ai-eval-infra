"""Offline guards that run before any paid step. AWS and Terraform are replaced by stubs."""
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from test_launch_stabilization import ROOT, function

LIMITS = (ROOT / "client-limits.ps1").as_posix()
CONFIG = "$c = [pscustomobject]@{ expectedAccountId='123456789012'; profile='mock'; infraVarFile='mock' }\n"
# Fail exits the process in llm.ps1; throw keeps the reason observable here.
FAIL = "function Fail([string]$Text) { throw $Text }\nfunction Write-Step($t) { }\n"


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
class LaunchGuardTests(unittest.TestCase):
    def run_ps(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "test.ps1"
            path.write_bytes(("$ErrorActionPreference = 'Stop'\n" + script).encode("utf-8"))
            result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(path)],
                                    capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode().splitlines()

    def test_client_context_boundary(self):
        out = self.run_ps(f". '{LIMITS}'\n" + """
foreach ($n in 32768, 65536, 116383, 116384, 131072) { (Get-ClaudeContextLimits $n).Fits }
(Get-ClaudeContextLimits 131072).MaxOutput
""")
        self.assertEqual(out, ["False", "False", "False", "True", "True", "16384"])

    def test_launcher_and_operator_cli_share_the_limit(self):
        for name in ("claude-local.ps1", "llm.ps1"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("'client-limits.ps1')", text)
            self.assertNotIn("100000", text)

    def test_example_config_default_is_usable_by_the_client(self):
        config = json.loads((ROOT / "docs/llm.config.example.json").read_text(encoding="utf-8"))
        for name in [config["defaultModel"], *config["autoCandidates"]]:
            self.assertTrue(name.endswith("-128k"), name)

    def test_auto_selection_can_require_client_context(self):
        script = f". '{LIMITS}'\n" + function("llm.ps1", "Select-AutoCandidate") + """
function Row($p, $price, $ctx) { [pscustomobject]@{ Profile=$p; Price=$price; MaxPrice=1; Score=9; VCpus=4; QuotaVCpus=8; Context=$ctx } }
$rows = @((Row 'cheap-64k' 0.1 65536), (Row 'usable-128k' 0.5 131072))
(Select-AutoCandidate $rows 5 $true).Profile
$rows[0].Reason
(Select-AutoCandidate $rows 5 $false).Profile
"""
        self.assertEqual(self.run_ps(script), ["usable-128k", "context too small for Claude Code", "cheap-64k"])

    def start(self, context, state="NO_STATE", existing="", switches=""):
        """Run Invoke-Start up to preflight; report which guard stopped it."""
        with tempfile.TemporaryDirectory() as tmp:
            model = pathlib.Path(tmp) / "m.tfvars.json"
            model.write_text(json.dumps({"context_size": context}), encoding="utf-8")
            script = FAIL + CONFIG + f". '{LIMITS}'\n" + switches + f"""
function Get-ModelVarFile($c) {{ '{model.as_posix()}' }}
function Invoke-Status($c) {{ '{state}' }}
function Get-ProjectResources($c, $Types) {{ {existing} }}
function Invoke-Preflight($c, $m) {{ throw 'REACHED_PREFLIGHT' }}
""" + function("llm.ps1", "Invoke-Start") + "\ntry { Invoke-Start $c } catch { $_.Exception.Message }\n"
            return self.run_ps(script)[-1]

    def test_start_refuses_context_the_client_rejects(self):
        self.assertIn("below the 116384 tokens", self.start(65536))
        self.assertEqual(self.start(65536, switches="$AllowSmallContext = $true\n"), "REACHED_PREFLIGHT")
        self.assertEqual(self.start(131072), "REACHED_PREFLIGHT")

    def test_start_without_state_refuses_a_second_deployment(self):
        found = "[pscustomobject]@{ Type='volume'; Id='vol-1'; State='available'; Detail='' }"
        self.assertIn("project resources already exist", self.start(131072, existing=found))
        self.assertEqual(self.start(131072, existing=found, switches="$AllowSecondDeployment = $true\n"), "REACHED_PREFLIGHT")
        # With state present the volume is the managed one; the inventory must not block resume.
        self.assertEqual(self.start(131072, state="STORAGE_ONLY", existing=found), "REACHED_PREFLIGHT")

    def test_inventory_reports_only_resources_outside_state(self):
        script = FAIL + CONFIG + "\n".join(function("llm.ps1", n) for n in (
            "Get-ProjectResources", "Select-UnmanagedResources")) + """
function aws {
    $global:LASTEXITCODE = 0
    switch ($args[1]) {
        'get-caller-identity' { '{"Account":"123456789012"}' }
        'describe-instances' { '{"Reservations":[{"Instances":[{"InstanceId":"i-1","State":{"Name":"running"},"InstanceType":"g7.4xlarge","Placement":{"AvailabilityZone":"eu-north-1a"}}]}]}' }
        'describe-volumes' { '{"Volumes":[{"VolumeId":"vol-1","State":"in-use","Size":200},{"VolumeId":"vol-2","State":"available","Size":200}]}' }
        'describe-snapshots' { '{"Snapshots":[]}' }
        'describe-security-groups' { '{"SecurityGroups":[{"GroupId":"sg-1"}]}' }
        'describe-launch-templates' { '{"LaunchTemplates":[]}' }
    }
}
$found = @(Get-ProjectResources $c)
$found.Count
(Select-UnmanagedResources $found @('i-1','vol-1','sg-1')).Id
@(Select-UnmanagedResources $found @('i-1','vol-1','vol-2','sg-1')).Count
@(Select-UnmanagedResources $null @()).Count
"""
        self.assertEqual(self.run_ps(script), ["4", "vol-2", "0", "0"])

    def test_inventory_fails_closed(self):
        base = FAIL + CONFIG + function("llm.ps1", "Get-ProjectResources")
        denied = base + """
function aws { if ($args[1] -eq 'get-caller-identity') { $global:LASTEXITCODE = 0; '{"Account":"123456789012"}' } else { $global:LASTEXITCODE = 254 } }
try { Get-ProjectResources $c @('volume') } catch { $_.Exception.Message }
"""
        self.assertIn("inventory incomplete", self.run_ps(denied)[-1])
        wrong = base + """
function aws { $global:LASTEXITCODE = 0; if ($args[1] -ne 'get-caller-identity') { throw 'RESOURCE_QUERY' }; '{"Account":"999999999999"}' }
try { Get-ProjectResources $c } catch { $_.Exception.Message }
"""
        self.assertEqual(self.run_ps(wrong)[-1], "Cannot verify approved AWS account")

    def status(self, volume_az, extra="", managed="'aws_ebs_volume.models'"):
        script = f"function terraform {{ $global:LASTEXITCODE = 0; if ($args[0] -eq 'state') {{ return @({managed}) }}" + """
  '{"expected_account_id":{"value":"123456789012"},"aws_profile":{"value":""},"models_volume_id":{"value":"vol-1"},"instance_id":{"value":null}}' }
function aws { $global:LASTEXITCODE = 0
  if ($args[1] -eq 'get-caller-identity') { '{"Account":"123456789012"}' }
  else { '{"Volumes":[{"VolumeId":"vol-1","State":"available","Encrypted":true,"AvailabilityZone":"@AZ@","Attachments":[],"Tags":[{"Key":"Project","Value":"sec-ai-eval-infra"}]}]}' } }
""".replace("@AZ@", volume_az)
        script += f"$r = & '{(ROOT / 'status.ps1').as_posix()}' -ExpectedAccountId 123456789012 -Json {extra}\n($r | ConvertFrom-Json).status\nexit 0\n"
        return self.run_ps(script)[-1]

    def test_status_uses_the_authorized_az(self):
        self.assertEqual(self.status("eu-north-1b", "-AuthorizedAz eu-north-1b"), "STORAGE_ONLY")
        self.assertEqual(self.status("eu-north-1a"), "STORAGE_ONLY")
        self.assertEqual(self.status("eu-north-1b"), "UNSAFE")
        self.assertIn("-AuthorizedAz (Get-AuthorizedAz", (ROOT / "llm.ps1").read_text(encoding="utf-8"))

    def test_status_without_a_disk_in_state(self):
        # The old disk ID stays in the outputs after the disk leaves the state.
        self.assertEqual(self.status("eu-north-1a", managed="'aws_security_group.llm'"), "NO_STORAGE")
        self.assertEqual(self.status("eu-north-1a", managed="'aws_instance.llm[0]'"), "RECONCILE_REQUIRED")

    def test_start_without_a_disk_still_checks_for_other_deployments(self):
        found = "[pscustomobject]@{ Type='volume'; Id='vol-1'; State='available'; Detail='' }"
        self.assertEqual(self.start(131072, state="NO_STORAGE"), "REACHED_PREFLIGHT")
        self.assertIn("already exist", self.start(131072, state="NO_STORAGE", existing=found))

    def test_stop_without_a_disk_plans_nothing(self):
        script = FAIL + CONFIG + """
function Test-StatePresent { $true }
function Invoke-Status($c, [switch]$Quiet) { 'NO_STORAGE' }
function New-ReviewedPlan { throw 'PLANNED' }
""" + function("llm.ps1", "Invoke-Stop") + "\ntry { Invoke-Stop $c } catch { $_.Exception.Message }\n"
        self.assertIn("nothing to stop", self.run_ps(script)[-1])

    def apply(self, setup):
        """Run Invoke-Apply against a synthetic state file; terraform appends to it."""
        names = ("Test-StatePresent", "Get-StateBackupDir", "Test-StateBackedUp", "Backup-State", "Get-LaunchFailureClass", "Invoke-Apply")
        text = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        present = next(line for line in text.splitlines() if line.startswith("function Test-StatePresent"))
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).as_posix()
            pathlib.Path(tmp, "terraform.tfstate").write_text("one", encoding="utf-8")
            script = FAIL + f"$Root = '{root}'\n$c = [pscustomobject]@{{ stateBackupDir = '{root}/copies' }}\n" + present + "\n"
            script += "\n".join(function("llm.ps1", n) for n in names[1:])
            script += "\nfunction terraform { Add-Content \"$Root/terraform.tfstate\" 'two' -NoNewline; Write-Host 'APPLIED'; $global:LASTEXITCODE = $code }\n$code = 0\n"
            script += setup + "\ntry { Invoke-Apply $c 'plan' } catch { $_.Exception.Message }\n"
            script += "Get-ChildItem \"$Root/copies\" -File -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object { 'copy:' + (Get-Content $_.FullName -Raw) }\n"
            return self.run_ps(script)

    def test_state_is_copied_before_and_after_every_apply(self):
        out = self.apply("")
        self.assertEqual([x for x in out if x.startswith("copy:")], ["copy:one", "copy:onetwo"])
        # A failed apply can still have created billable resources.
        out = self.apply("$code = 1")
        self.assertEqual([x for x in out if x.startswith("copy:")], ["copy:one", "copy:onetwo"])
        self.assertTrue(any("terraform apply failed" in x for x in out))

    def test_nothing_is_applied_when_the_backup_fails(self):
        out = self.apply("function Copy-Item { throw 'disk full' }")
        self.assertNotIn("APPLIED", out)
        self.assertTrue(any("nothing applied" in x for x in out))

    def test_guest_reason_comes_from_the_newest_instance(self):
        script = function("llm.ps1", "Show-GuestReason") + r"""
function aws { $global:LASTEXITCODE = 0
  if ($args[1] -eq 'describe-instances') { '{"Reservations":[{"Instances":[{"InstanceId":"i-old","LaunchTime":"2026-01-01T00:00:00Z","State":{"Name":"terminated"}}]},{"Instances":[{"InstanceId":"i-new","LaunchTime":"2026-01-02T00:00:00Z","State":{"Name":"terminated"}}]}]}' }
  elseif ($args -contains 'i-new' -and $env:PYTHONUTF8 -eq '1') { '{"Output":"boot noise\r\nLLM-REASON Insufficient free model disk space\r\n[ 12.3] LLM-REASON second\u001b[0m\r\n"}' }
  else { throw 'WRONG_INSTANCE' } }
Show-GuestReason @('--output','json')
"""
        self.assertEqual(self.run_ps(script), ["Guest reason for i-new (terminated):", "  Insufficient free model disk space", "  second"])


if __name__ == "__main__":
    unittest.main()
