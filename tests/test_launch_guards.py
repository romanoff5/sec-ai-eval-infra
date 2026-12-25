"""Offline guards that run before any paid step. AWS and Terraform are replaced by stubs."""
import datetime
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
    if ($args[1] -like 'describe-*' -and $args[0] -ne $(if ($args[1] -eq 'describe-alarms') { 'cloudwatch' } else { 'ec2' })) { throw 'WRONG_SERVICE' }
    switch ($args[1]) {
        'get-caller-identity' { '{"Account":"123456789012"}' }
        'list-schedules' { '{"Schedules":[{"Name":"sec-ai-eval-deadline-i-1","GroupName":"default","State":"ENABLED"}]}' }
        'describe-alarms' { '{"MetricAlarms":[{"AlarmName":"sec-ai-eval-hung-guest-i-0","StateValue":"INSUFFICIENT_DATA"}]}' }
        'describe-instances' { '{"Reservations":[{"Instances":[{"InstanceId":"i-1","State":{"Name":"running"},"InstanceType":"g7.4xlarge","Placement":{"AvailabilityZone":"eu-north-1a"}}]}]}' }
        'describe-volumes' { '{"Volumes":[{"VolumeId":"vol-1","State":"in-use","Size":200},{"VolumeId":"vol-2","State":"available","Size":200}]}' }
        'describe-snapshots' { '{"Snapshots":[]}' }
        'describe-security-groups' { '{"SecurityGroups":[{"GroupId":"sg-1"}]}' }
        'describe-launch-templates' { '{"LaunchTemplates":[]}' }
    }
}
$found = @(Get-ProjectResources $c)
$found.Count
$managed = @('i-1','vol-1','sg-1','default/sec-ai-eval-deadline-i-1')
(Select-UnmanagedResources $found $managed).Id
@(Select-UnmanagedResources $found @($managed + 'vol-2' + 'sec-ai-eval-hung-guest-i-0')).Count
@(Select-UnmanagedResources $null @()).Count
"""
        self.assertEqual(self.run_ps(script), ["6", "vol-2", "sec-ai-eval-hung-guest-i-0", "0", "0"])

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

    def running(self, scheduler, alarms, show="$r.status; $r.external_deadline; $r.external_health", **more):
        """status.ps1 for a running instance; returns status and both outside controls."""
        volume = {"VolumeId": "vol-1", "State": "in-use", "Encrypted": True, "AvailabilityZone": "eu-north-1a",
                  "Attachments": [{"State": "attached", "InstanceId": "i-1"}], "Tags": [{"Key": "Project", "Value": "sec-ai-eval-infra"}]}
        instance = {"InstanceId": "i-1", "State": {"Name": "running"}, "Placement": {"AvailabilityZone": "eu-north-1a"}, "Tags": volume["Tags"],
                    "InstanceLifecycle": "spot", "InstanceType": "g7.2xlarge", "LaunchTime": more.pop("launched", "2026-01-01T00:00:00+00:00")}
        replies = {"get-caller-identity": {"Account": "123456789012"}, "describe-volumes": {"Volumes": [volume]},
                   "describe-instances": {"Reservations": [{"Instances": [instance]}]}, "list-schedules": scheduler, "describe-alarms": alarms,
                   "describe-instance-information": {"InstanceInformationList": [{"InstanceId": "i-1", "PingStatus": "Online"}]},
                   "get-schedule": None, "describe-spot-price-history": None, **more}
        script = """function terraform { $global:LASTEXITCODE = 0; if ($args[0] -eq 'state') { return @('aws_ebs_volume.models','aws_instance.llm[0]') }
  '{"expected_account_id":{"value":"123456789012"},"aws_profile":{"value":""},"models_volume_id":{"value":"vol-1"},"instance_id":{"value":"i-1"}}' }
function aws { $r = $replies[$args[1]]; $global:LASTEXITCODE = if ($r -eq 'null') { 254 } else { 0 }; if ($r -ne 'null') { $r } }
$replies = @{ """ + "; ".join(f"'{k}' = '{json.dumps(v)}'" for k, v in replies.items()) + " }\n"
        script += f"$r = & '{(ROOT / 'status.ps1').as_posix()}' -ExpectedAccountId 123456789012 -Json | ConvertFrom-Json\n"
        return self.run_ps(script + show + "\nexit 0\n")

    def test_status_shows_time_and_cost(self):
        launched = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=90, seconds=20)).isoformat(timespec="seconds")
        show = "$r.status; $r.running_minutes; $r.compute_usd_estimate; ([datetime]$r.outside_deadline_utc).ToString('HH:mm')"
        more = {"launched": launched, "get-schedule": {"ScheduleExpression": "at(2026-12-25T02:41:00)"}}
        price = {"SpotPriceHistory": [{"SpotPrice": "0.777800"}]}
        self.assertEqual(self.running(None, None, show, **more, **{"describe-spot-price-history": price}), ["SSM_READY", "90", "1.17", "02:41"])
        # A failed price query leaves only the cost empty.
        self.assertEqual(self.running(None, None, "$r.status; $r.running_minutes; \"[$($r.compute_usd_estimate)]\"", **more), ["SSM_READY", "90", "[]"])

    def test_status_says_when_the_session_ends(self):
        ends = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=75, seconds=20)).strftime("%Y-%m-%dT%H:%M:%S")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).as_posix()
            pathlib.Path(tmp, "status.ps1").write_text("param($ExpectedAccountId, $Profile, $AuthorizedAz, [switch]$Json)\n'"
                                                       + json.dumps({"status": "SSM_READY", "outside_deadline_utc": ends}) + "'", encoding="utf-8")
            out = self.run_ps(FAIL + CONFIG + f"$Root = '{root}'\nfunction Test-StatePresent {{ $true }}\nfunction Test-StateBackedUp {{ $true }}\n"
                              "function Read-TfVars { @{} }\nfunction Get-AuthorizedAz { 'eu-north-1a' }\n" + function("llm.ps1", "Invoke-Status") + "\nInvoke-Status $c\n")
        self.assertRegex("\n".join(out), r"ends by itself at about \d\d:\d\d local time, in 45 minutes")
        self.assertEqual(out[-1], "SSM_READY")

    def work(self, state, wait="$true", answer="", health="$false", evidence="C:/e.json", switches=""):
        """Invoke-Work with stand-ins; returns the steps in order."""
        script = FAIL + CONFIG + f"$c | Add-Member routingEvidenceRef '{evidence}'\n$LocalPort = 8080; $Root = '.'; $script:state = '{state}'\n$env:ANTHROPIC_BASE_URL = ''\n{switches}\n" + f"""
function Invoke-Status($c, [switch]$Quiet) {{ $script:state }}
function Invoke-Start($c) {{ Write-Host 'start'; $script:state = 'SSM_READY' }}
function Invoke-Stop($c) {{ Write-Host "stop $Yes" }}
function Invoke-Claude($c) {{ Write-Host 'claude'; throw 'client failed' }}
function Test-LocalHealth {{ {health} }}
function Start-Tunnel($c) {{ Write-Host 'tunnel'; $t = [pscustomobject]@{{ HasExited = $false }}; $t }}
function Close-Tunnel($Tunnel, $c) {{ Write-Host "closed $($Tunnel.HasExited)" }}
function Wait-Model($t) {{ Write-Host 'wait'; {wait} }}
function Read-Host($p) {{ '{answer}' }}
function Write-Warning($m) {{ Write-Host "WARNING $m" }}
""" + function("llm.ps1", "Assert-EvidenceRef") + "\n" + function("llm.ps1", "Invoke-Work") + "\ntry { Invoke-Work $c } catch { \"REFUSED $($_.Exception.Message)\" }\n"
        return self.run_ps(script)

    def test_work_runs_the_whole_session(self):
        out = self.work("STORAGE_ONLY", answer="STOP")
        # A client that fails must still close the tunnel and offer the stop.
        self.assertEqual(out, ["start", "tunnel", "wait", "claude", "WARNING client failed", "closed False", "stop True"])
        out = self.work("SSM_READY", answer="stop", health="$true")
        self.assertEqual(out[:3], ["wait", "claude", "WARNING client failed"])  # An open tunnel is used, and not closed.
        self.assertIn("still running and billable", out[-1])
        self.assertNotIn("claude", self.work("SSM_READY", wait="$false"))

    def test_closing_the_tunnel_ends_the_session_at_aws(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp) / "private/tunnel"
            folder.mkdir(parents=True)
            # A reconnect starts a second session. The last line is not a session of this tunnel.
            (folder / "output.txt").write_text("Starting session with SessionId: user-0a1\nPort 8080 opened for sessionId user-0a1.\n"
                                               "Starting session with SessionId: user-0b2\nsession [user-0c3]\n", encoding="utf-8")
            out = self.run_ps(CONFIG + f"$Root = '{pathlib.Path(tmp).as_posix()}'\n" + function("llm.ps1", "Close-Tunnel") + r"""
function Write-Warning($m) { "WARNING $m" }
function aws { Write-Host "$($args[1]) $($args[3])"; $global:LASTEXITCODE = [int]($args[3] -eq 'user-0b2') }
$t = [pscustomobject]@{ HasExited = $false }
$t | Add-Member ScriptMethod Kill { param($all) Write-Host "kill $all" }
$t | Add-Member ScriptMethod WaitForExit { param($ms) $true }
Close-Tunnel $t $c
""")
        self.assertEqual(out[:3], ["kill True", "terminate-session user-0a1", "terminate-session user-0b2"])
        self.assertEqual(len(out), 4)
        self.assertIn("could not be closed", out[3])

    def test_work_checks_the_client_before_paying(self):
        for blocked in (self.work("STORAGE_ONLY", evidence=""), self.work("STORAGE_ONLY", switches="$env:ANTHROPIC_BASE_URL = 'https://example.invalid'")):
            self.assertEqual(len(blocked), 1)
            self.assertIn("REFUSED", blocked[0])

    def test_guest_log_query_matches_either_source(self):
        text = (ROOT / "llm.ps1").read_text(encoding="utf-8")
        self.assertIn("_SYSTEMD_UNIT=local-llm.service + SYSLOG_IDENTIFIER=local-llm", text)

    def test_status_reports_the_outside_controls(self):
        schedule = {"Schedules": [{"Name": "sec-ai-eval-deadline-i-1", "State": "ENABLED"}]}
        alarm = {"MetricAlarms": [{"AlarmName": "sec-ai-eval-hung-guest-i-1", "ActionsEnabled": True}]}
        self.assertEqual(self.running(schedule, alarm), ["SSM_READY", "armed", "armed"])
        # An apply that failed halfway leaves an instance without them.
        self.assertEqual(self.running({"Schedules": []}, {"MetricAlarms": []}), ["SSM_READY", "MISSING", "MISSING"])
        # A denied query is not reported as missing, and does not hide the instance state.
        self.assertEqual(self.running(None, None), ["SSM_READY", "unknown", "unknown"])

    def review(self, compute, changes):
        """New-ReviewedPlan over synthetic Terraform changes; returns what stopped it, or OK."""
        plan = json.dumps({"resource_changes": [
            {"address": t + ".x", "type": t, "change": {"actions": a}} for t, a in changes]})
        with tempfile.TemporaryDirectory() as tmp:
            script = FAIL + CONFIG + f"$Root = '{pathlib.Path(tmp).as_posix()}'\nfunction Get-TerraformVarArgs {{ @() }}\n"
            script += f"function terraform {{ $global:LASTEXITCODE = 0; if ($args[1] -eq 'show') {{ '{plan}' }} }}\n"
            script += function("llm.ps1", "New-ReviewedPlan") + f"\ntry {{ $null = New-ReviewedPlan $c $null ${compute}; 'OK' }} catch {{ $_.Exception.Message }}\n"
            return self.run_ps(script)[-1]

    def test_plan_review_knows_the_outside_controls(self):
        controls = [("aws_scheduler_schedule", ["delete"]), ("aws_cloudwatch_metric_alarm", ["delete"])]
        self.assertEqual(self.review("false", controls + [("aws_instance", ["delete"])]), "OK")
        for unsafe in (("aws_ebs_volume", ["delete"]), ("aws_security_group", ["delete"]), ("aws_scheduler_schedule", ["create"])):
            self.assertIn("rejected by safety review", self.review("false", controls + [unsafe]))
        self.assertEqual(self.review("true", [("aws_scheduler_schedule", ["create"]), ("aws_cloudwatch_metric_alarm", ["create"])]), "OK")

    def test_model_disk_report_marks_unused_files(self):
        used, old = "a" * 64, "b" * 64
        lines = [f"MODEL-FILE 21474836480 {used}-00001-of-00002.gguf", f"MODEL-FILE 1 {old}.gguf",
                 f"MODEL-FILE 1 {used}.gguf.corrupt.20261224T000000Z.1", "Filesystem Size", f"note MODEL-FILE 1 {used}.gguf"]
        script = function("llm.ps1", "Get-ModelDiskReport") + "\n$text = @('" + "','".join(lines) + "') -join \"`n\"\n"
        script += f"Get-ModelDiskReport $text @('{used}') | ForEach-Object {{ \"$($_.GiB) $($_.Profile) $($_.File.Length)\" }}\n"
        self.assertEqual(self.run_ps(script), ["20 used 84", "0 NOT USED 69", "0 NOT USED 96"])

    def test_an_old_plan_is_not_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = pathlib.Path(tmp) / "p.tfplan"
            plan.write_text("x")
            script = FAIL + function("llm.ps1", "Assert-FreshPlan") + f"""
Assert-FreshPlan '{plan.as_posix()}'; 'FRESH'
(Get-Item '{plan.as_posix()}').LastWriteTimeUtc = [datetime]::UtcNow.AddMinutes(-16)
try {{ Assert-FreshPlan '{plan.as_posix()}' }} catch {{ $_.Exception.Message }}
"""
            out = self.run_ps(script)
        self.assertEqual(out[0], "FRESH")
        self.assertIn("nothing applied", out[1])
        text = function("llm.ps1", "Invoke-Start")
        self.assertLess(text.index("Assert-FreshPlan"), text.index("Invoke-Apply"))

    def test_termination_role_may_only_terminate_this_project(self):
        trust = json.loads((ROOT / "docs/iam/termination-trust.json").read_text(encoding="utf-8"))
        policy = json.loads((ROOT / "docs/iam/termination-policy.json").read_text(encoding="utf-8"))
        def changed(document, **keys):
            return {**document, "Statement": [{**document["Statement"][0], **keys}]}
        wider = [policy, changed(policy, Action="ec2:*")]
        cases = [(trust, [], [policy], "PASS"), (trust, [], wider[1:], "FAIL"), (trust, [], wider, "FAIL"), (trust, [], [], "FAIL"),
                 (trust, [], [changed(policy, Condition={})], "FAIL"), (trust, [{"PolicyArn": "x"}], [policy], "FAIL"),
                 (changed(trust, Condition={}), [], [policy], "FAIL"),
                 (changed(trust, Principal={"Service": "scheduler.amazonaws.com", "AWS": "*"}), [], [policy], "FAIL"),
                 (changed(trust, Principal="*"), [], [policy], "FAIL")]
        script = function("preflight.ps1", "Get-TerminationRoleVerdict")
        for t, attached, policies, _ in cases:
            script += "\n$i = '" + json.dumps([t, attached, policies]) + "' | ConvertFrom-Json -NoEnumerate\n"
            script += "(Get-TerminationRoleVerdict $i[0] $i[1] $i[2] '000000000000').Status"
        self.assertEqual(self.run_ps(script), [c[3] for c in cases])
        preflight = (ROOT / "preflight.ps1").read_text(encoding="utf-8")
        self.assertRegex(preflight, r"\$mandatory = @\([^)]*'termination_role'")
        # The schedule must name exactly the instance it was created for.
        self.assertIn("jsonencode({ InstanceIds = [aws_instance.llm[0].id] })", (ROOT / "main.tf").read_text(encoding="utf-8"))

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
        script = "function Show-EndCause($Instance) { Write-Host \"END $($Instance.InstanceId)\" }\n" + function("llm.ps1", "Show-GuestReason") + r"""
function aws { $global:LASTEXITCODE = 0
  if ($args[1] -eq 'describe-instances') { '{"Reservations":[{"Instances":[{"InstanceId":"i-old","LaunchTime":"2026-01-01T00:00:00Z","State":{"Name":"terminated"}}]},{"Instances":[{"InstanceId":"i-new","LaunchTime":"2026-01-02T00:00:00Z","State":{"Name":"terminated"}}]}]}' }
  elseif ($args -contains 'i-new' -and $env:PYTHONUTF8 -eq '1') { '{"Output":"boot noise\r\nLLM-REASON Insufficient free model disk space\r\n[ 12.3] LLM-REASON second\u001b[0m\r\n"}' }
  else { throw 'WRONG_INSTANCE' } }
Show-GuestReason @('--output','json')
"""
        self.assertEqual(self.run_ps(script), ["END i-new", "Guest reason for i-new (terminated):", "  Insufficient free model disk space", "  second"])
        empty = script.replace("LLM-REASON Insufficient", "Insufficient").replace("LLM-REASON second", "second").replace('{"Output"', '{"Timestamp":"2026-01-02T03:55:04+00:00","Output"')
        out = self.run_ps(empty)
        self.assertIn("made at 03:55:04Z", out[-2])
        self.assertIn("After the next start", out[-1])
        before = script.replace("boot noise", "LLM-PREVIOUS Spot interruption: terminate; stopping workload")
        self.assertEqual(self.run_ps(before)[1:4], ["Reason that the guest before it left on the model disk (UTC time first):",
                                                    "  Spot interruption: terminate; stopping workload", "Guest reason for i-new (terminated):"])
        # A running guest has nothing to explain yet, unless it has already written a reason.
        running = '"InstanceId":"i-new","LaunchTime":"2026-01-02T00:00:00Z","State":{"Name":"running"}'
        up = [s.replace(running.replace("running", "terminated"), running) for s in (empty, script)]
        self.assertEqual(self.run_ps(up[0]), ["END i-new", "i-new is running, so it has no shutdown reason."])
        self.assertEqual(self.run_ps(up[1])[1:3], ["Guest reason for i-new (running):", "  Insufficient free model disk space"])

    def connect(self, stable, sessions):
        """connect.ps1 with AWS replaced. The instance stops being 'running' after this many sessions."""
        out = self.run_ps(f"$sessions = {sessions}\n" + r"""
$global:opened = 0
function global:terraform { $global:LASTEXITCODE = 0; @{ instance_id = 'i-0a'; expected_account_id = '123456789012'; aws_profile = 'p' }[$args[-1]] }
function global:session-manager-plugin { }
function global:Start-Sleep { }
function global:aws { $global:LASTEXITCODE = 0
  if ($args[0] -eq 'sts') { '123456789012' }
  elseif ($args[0] -eq 'ssm') { $global:opened++; $global:LASTEXITCODE = 1 }
  elseif ($global:opened -lt $sessions) { 'running' } else { 'terminated' } }
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0); $listener.Start(); $port = $listener.LocalEndpoint.Port; $listener.Stop()
""" + f"try {{ & '{ROOT / 'connect.ps1'}' -LocalPort $port -KeepAliveSeconds 0 -StableMinutes {stable} 3>$null 6>$null }} catch {{ $_.Exception.Message }}\n$global:opened")
        return out[0], int(out[-1])

    def test_reconnects_are_limited_only_while_the_tunnel_keeps_failing(self):
        message, opened = self.connect(5, 9)
        self.assertEqual(opened, 4)
        self.assertIn("failed or disconnected", message)
        message, opened = self.connect(0, 9)  # Every session counts as stable; only the end of the instance stops it.
        self.assertEqual(opened, 9)
        self.assertIn("'terminated'", message)

    def test_end_cause_names_who_ended_the_instance(self):
        script = function("llm.ps1", "Get-EndCause") + function("llm.ps1", "Show-EndCause") + r"""
function aws { $global:LASTEXITCODE = 0
  if ($args[$args.IndexOf('--start-time') + 1] -ne '2026-01-02T00:00:00Z') { throw 'WRONG_START' }
  @{ Events = @($script:calls | ForEach-Object { @{ CloudTrailEvent = ($_ | ConvertTo-Json -Depth 9) } }) } | ConvertTo-Json -Depth 9 }
function Call($Role, $Id = 'i-new', $Failed, $Type = 'AssumedRole') {
  @{ eventTime = '2026-01-02T03:00:00Z'; errorCode = $Failed; requestParameters = @{ instancesSet = @{ items = @(@{ instanceId = $Id }) } }
     userIdentity = @{ type = $Type; userName = 'anna'; sessionContext = @{ sessionIssuer = @{ userName = $Role } } } } }
function End($Calls, $Code = 'Client.UserInitiatedShutdown', $State = 'terminated') {
  $script:calls = @($Calls)
  $i = @{ InstanceId = 'i-new'; LaunchTime = '2026-01-02T00:00:00Z'; State = @{ Name = $State }; StateReason = @{ Code = $Code } } | ConvertTo-Json | ConvertFrom-Json
  Show-EndCause $i 'end-role' @('--output','json') }
End (Call 'end-role')
End (Call 'AWSServiceRoleForCloudWatchEvents')
End (Call 'Admin')
End (Call $null -Type 'IAMUser')
End @((Call 'Admin' 'i-old'), (Call 'Admin' 'i-new' 'Client.UnauthorizedOperation'))
End @() 'Client.InstanceInitiatedShutdown'
End @() 'Server.SpotInstanceTermination'
End (Call 'Admin') '' 'running'
"""
        out = self.run_ps(script)
        self.assertEqual(len(out), 7)  # A running instance has no end.
        for line, text in zip(out, ("AWS schedule at 2026-01-02 03:00:00Z", "hung-guest alarm at", "role Admin at", "IAMUser anna at", "not yet visible", "shut itself down", "Spot capacity")):
            self.assertIn(text, line)

    def test_spot_interruption_is_named_although_the_guest_shut_itself_down(self):
        script = "".join(function("llm.ps1", n) + "\n" for n in ("Get-SpotCause", "Get-EndCause", "Show-EndCause")) + r"""
function aws { $global:LASTEXITCODE = 0
  if ($args[1] -ne 'describe-spot-instance-requests') { return '{"Events":[]}' }
  if ($args -notcontains 'sir-1') { throw 'WRONG_REQUEST' }
  if (-not $script:code) { $global:LASTEXITCODE = 254; return }
  ConvertTo-Json $script:code }
foreach ($c in 'instance-terminated-by-experiment', 'instance-terminated-no-capacity', 'marked-for-termination', 'instance-terminated-by-user', '') {
  $script:code = $c
  Show-EndCause ('{"InstanceId":"i-1","SpotInstanceRequestId":"sir-1","LaunchTime":"2026-01-02T00:00:00Z","State":{"Name":"terminated"},"StateReason":{"Code":"Client.InstanceInitiatedShutdown"}}' | ConvertFrom-Json) '' @('--output','json') 3>$null }
"""
        out = self.run_ps(script)
        self.assertEqual(len(out), 5)
        for line, text in zip(out, ("AWS FIS experiment", "(instance-terminated-no-capacity)", "(marked-for-termination)", "shut itself down", "shut itself down")):
            self.assertIn(text, line)


if __name__ == "__main__":
    unittest.main()
