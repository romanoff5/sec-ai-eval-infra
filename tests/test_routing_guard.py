"""Offline behavioral tests for the routing boundary; no network or firewall changes."""
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")


@unittest.skipUnless(PWSH, "PowerShell 7 required")
class RoutingGuardTests(unittest.TestCase):
    def run_ps(self, body):
        guard = str(ROOT / "routing-guard.ps1").replace("'", "''")
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "test.ps1"
            script.write_bytes(("$ErrorActionPreference='Stop'\n. '" + guard + "'\n" + body).encode("utf-8"))
            result = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(script)],
                                    capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode().splitlines()

    def test_numeric_firewall_coverage(self):
        self.assertEqual(self.run_ps("""
$expected = (Get-FirewallCoverage (Get-ClaudeBlockedAddresses)) -join '|'
$equivalent = (Get-FirewallCoverage @('0.0.0.0-126.255.255.255','128.0.0.0/1','::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff')) -join '|'
if ($expected -ceq $equivalent) { 'EQUAL' }
$gap = (Get-FirewallCoverage @('0.0.0.0-126.255.255.254','128.0.0.0/1','::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff')) -join '|'
if ($expected -cne $gap) { 'GAP' }
$mask = (Get-FirewallCoverage @('128.0.0.0/128.0.0.0')) -join '|'
$prefix = (Get-FirewallCoverage @('128.0.0.0/1')) -join '|'
if ($mask -ceq $prefix) { 'MASK' }
"""), ["EQUAL", "GAP", "MASK"])

    def test_evidence_fail_closed(self):
        self.assertEqual(self.run_ps("""
$exe='C:\\approved\\claude.exe'
$hash='a'*64
$alias='local-'+('b'*64)+'-c131072'
$rule='test-rule'
$image='sha256:'+('c'*64)
$e=[pscustomobject]@{
  schema_version=2; kind='claude-routing-evidence'; status='PASS'
  outbound_block_enforced=$true; firewall_rule=$rule; claude_exe_path=$exe
  claude_version='2.1.311'; claude_exe_sha256=$hash; alias=$alias; image=$image
  reasoning='off'; local_port=8080; timed_out=$false; samples=1
  prompt_tokens_delta=136; tools='none (--tools "")'; external_endpoints=@()
  reasons=@(); observed_endpoints=@('127.0.0.1|8080')
  completed_utc=[datetimeoffset]::UtcNow.ToString('o')
}
function Check($obj) {
  try { Assert-RoutingEvidence $obj $exe '2.1.311' $hash $alias $image 'off' 8080 $rule; 'PASS' }
  catch { 'FAIL' }
}
Check $e
foreach ($change in @(
    @{k='schema_version';v=1}, @{k='status';v='FAIL'}, @{k='outbound_block_enforced';v=$false},
    @{k='outbound_block_enforced';v='true'}, @{k='claude_exe_sha256';v=('d'*64)},
    @{k='claude_exe_path';v='C:\\other\\claude.exe'}, @{k='claude_version';v='2.1.312'},
    @{k='alias';v='different'}, @{k='image';v='other'}, @{k='reasoning';v='auto'},
    @{k='local_port';v=8081}, @{k='firewall_rule';v='other'},
    @{k='observed_endpoints';v=@()}, @{k='observed_endpoints';v=@('192.0.2.1|443')},
    @{k='external_endpoints';v=@('192.0.2.1|443')}, @{k='prompt_tokens_delta';v=0},
    @{k='timed_out';v=$true}, @{k='samples';v=0}, @{k='tools';v='all'},
    @{k='completed_utc';v=[datetimeoffset]::UtcNow.AddDays(-8).ToString('o')},
    @{k='completed_utc';v=[datetimeoffset]::UtcNow.AddDays(1).ToString('o')}
)) {
    $copy=$e | ConvertTo-Json -Depth 5 | ConvertFrom-Json
    $copy.($change.k)=$change.v
    Check $copy
}
# Evidence taken with --bare does not cover a client with plugins, and the other way round.
$home1='C:\\claude-home'
function CheckProfile($obj, $wanted) {
  try { Assert-RoutingEvidence $obj $exe '2.1.311' $hash $alias $image 'off' 8080 $rule 7 $wanted; 'PASS' } catch { 'FAIL' }
}
CheckProfile $e $home1
$e | Add-Member client_profile $home1
CheckProfile $e $home1
CheckProfile $e 'bare'
"""), ["PASS"] + ["FAIL"] * 21 + ["FAIL", "PASS", "FAIL"])

    def test_changed_plugins_or_hooks_are_noticed(self):
        settings = {"permissions": {"allow": ["a"]}, "enabledPlugins": {"pentest@x": True}}
        state = {"mcpServers": {"web": {"command": "python"}}, "seenNotifications": 1, "projects": {"C:/a": {"mcpServers": {}, "history": 1}}}
        cases = [(settings, state, 1),
                 # Normal use: a saved permission rule and changed counters.
                 ({**settings, "permissions": {"allow": ["a", "b"]}}, {**state, "seenNotifications": 2, "projects": {"C:/a": {"mcpServers": {}, "history": 2}}}, 1),
                 ({**settings, "hooks": {"SessionStart": []}}, state, 1), ({**settings, "enabledPlugins": {}}, state, 1),
                 (settings, {**state, "mcpServers": {"web": {"command": "other"}}}, 1), (settings, state, 2),
                 (settings, {**state, "projects": {"C:/a": {"mcpServers": {"x": {"command": "y"}}}}}, 1)]
        with tempfile.TemporaryDirectory() as tmp:
            body = ""
            for n, (s, c, plugins) in enumerate(cases):
                folder = pathlib.Path(tmp) / str(n)
                (folder / "plugins").mkdir(parents=True)
                for name, data in (("settings.json", s), (".claude.json", c), ("plugins/installed_plugins.json", plugins)):
                    (folder / name).write_text(json.dumps(data), encoding="utf-8")
                body += f"Get-ClientSettingsHash '{folder}'\n"
            (pathlib.Path(tmp) / "empty").mkdir()
            hashes = self.run_ps(body + f"Get-ClientSettingsHash '{tmp}/empty'\n")
        self.assertEqual(hashes[0], hashes[1])
        self.assertEqual(len(set(hashes[1:])), len(cases))  # Every real change differs, an empty folder too.
        self.assertEqual(self.run_ps("""
Test-ClientSettingsChanged ([pscustomobject]@{ client_settings_sha256='a' }) 'a'
Test-ClientSettingsChanged ([pscustomobject]@{ client_settings_sha256='a' }) 'b'
Test-ClientSettingsChanged ([pscustomobject]@{ alias='x' }) 'b'
"""), ["False", "True", "False"])  # Older reports have no hash.

    def test_missing_and_nonlocal_report_rejected(self):
        self.assertEqual(self.run_ps("""
foreach ($p in @('', 'anything', 'missing.json', 'https://example.invalid/report.json', '\\\\server\\share\\report.json')) {
    try { Read-RoutingEvidence $p | Out-Null; 'PASS' } catch { 'FAIL' }
}
"""), ["FAIL"] * 5)

    def test_scope_and_lifecycle(self):
        firewall = (ROOT / "claude-firewall.ps1").read_text(encoding="utf-8")
        local = (ROOT / "claude-local.ps1").read_text(encoding="utf-8")
        self.assertIn("-Program $exe", firewall)
        self.assertIn("-PolicyStore PersistentStore", firewall)
        self.assertNotIn("New-NetFirewallRule", local)
        self.assertNotIn("Remove-NetFirewallRule", local)
        self.assertIn("& $claudeExe @clientArgs --model $alias @ClaudeArgs", local)
        self.assertIn("Assert-RoutingEvidence $evidence", local)
        self.assertIn("Run Claude Code in a non-elevated PowerShell", local)


if __name__ == "__main__":
    unittest.main()
