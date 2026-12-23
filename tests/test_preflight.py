"""Offline preflight guard tests: no AWS calls (the classifier is evaluated in isolation)."""
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PREFLIGHT = (ROOT / "preflight.ps1").read_text(encoding="utf-8")


class PreflightTests(unittest.TestCase):
    def test_launch_dry_run_is_mandatory(self):
        # A live apply once failed on an SCP DenySpotMarket only after the EBS volume was created.
        mandatory = re.search(r"\$mandatory = @\(([^)]*)\)", PREFLIGHT).group(1)
        self.assertIn("'launch_dry_run'", mandatory)

    def test_dry_run_mirrors_planned_launch(self):
        for fragment in ("'run-instances','--dry-run'", "MarketType=spot,SpotOptions={SpotInstanceType=one-time",
                         "HttpTokens=required,HttpPutResponseHopLimit=1", "Encrypted=true",
                         "'--iam-instance-profile',\"Name=$InstanceProfile\"", "--associate-public-ip-address"):
            self.assertIn(fragment, PREFLIGHT)

    def test_provider_fails_fast_on_rejected_launch(self):
        # The instance create timeout does not bound SDK retries of RunInstances 5xx errors
        # (InsufficientInstanceCapacity); a live launch retried for over 30 minutes.
        provider = re.search(r'provider "aws" \{(.*?)\n\}', (ROOT / "main.tf").read_text(encoding="utf-8"), re.S).group(1)
        retries = re.search(r"^\s*max_retries\s*=\s*(\d+)\s*$", provider, re.M)
        self.assertIsNotNone(retries, "provider max_retries must be explicit")
        self.assertTrue(1 <= int(retries.group(1)) <= 5)

    def test_spot_shutdown_behavior_only_via_launch_template(self):
        # Provider 6.74 follows RunInstances with ModifyInstanceAttribute when the instance
        # sets this argument; EC2 rejects that for Spot and leaves a tainted running instance.
        main = (ROOT / "main.tf").read_text(encoding="utf-8")
        instance = re.search(r'resource "aws_instance" "llm" \{(.*?)\n\}', main, re.S).group(1)
        self.assertNotRegex(instance, r"(?m)^\s*instance_initiated_shutdown_behavior\s*=")
        self.assertIn("aws_launch_template.llm[0].id", instance)
        self.assertIn('self.instance_initiated_shutdown_behavior == "terminate"', instance)
        template = re.search(r'resource "aws_launch_template" "llm" \{(.*?)\n\}', main, re.S).group(1)
        self.assertRegex(template, r'instance_initiated_shutdown_behavior\s*=\s*"terminate"')
        # The stop/start plan review must treat the template as compute, not as unexpected deletion.
        self.assertIn("'aws_launch_template'", (ROOT / "llm.ps1").read_text(encoding="utf-8"))

    def test_remote_diagnostics_output_is_ascii_filtered(self):
        llm = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        self.assertIn("LC_ALL=C tr -cd '\\11\\12\\40-\\176'", llm)

    def test_operator_scripts_require_powershell_7(self):
        # Windows PowerShell 5.1 (the default "Run as administrator" shell) lacks Start-ThreadJob,
        # ProcessStartInfo.ArgumentList and -NoProxy; fail at parse time with a clear message.
        for name in ['llm.ps1', 'claude-local.ps1', 'connect.ps1', 'wait-ready.ps1', 'status.ps1', 'preflight.ps1', 'watch-spot-quota.ps1', 'ci-local.ps1', 'client-limits.ps1']:
            first = (ROOT / name).read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(first, "#Requires -Version 7.0", name)

    def test_dry_run_classifier(self):
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("PowerShell 7 (pwsh) not installed")
        function = re.search(r"function Get-DryRunVerdict\(.*?\n}\n", PREFLIGHT, re.S).group(0)
        cases = {
            "An error occurred (DryRunOperation) when calling the RunInstances operation: Request would have succeeded": "PASS",
            "An error occurred (UnauthorizedOperation) ... with an explicit deny in a service control policy: arn": "FAIL",
            "An error occurred (UnauthorizedOperation) ... not authorized to perform: iam:PassRole": "FAIL",
            "Unable to locate credentials": "UNKNOWN",
        }
        script = function + "".join(f"(Get-DryRunVerdict '{text}').Status\n" for text in cases)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "classifier.ps1"
            path.write_bytes(script.encode("utf-8"))
            result = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(path)],
                                    capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(result.stdout.decode().split(), list(cases.values()))


if __name__ == "__main__":
    unittest.main()
