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
