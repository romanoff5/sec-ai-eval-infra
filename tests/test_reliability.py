"""Exercise the actual rendered guest handlers against fake commands, not AWS."""
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

from test_bootstrap import bash_path, render


def extract(marker):
    script = re.search(rf"<<'{marker}'\n(.*?)\n{marker}\n", render() + render("prepare.sh.tftpl"), re.S).group(1)
    return (script.replace("/run/local-llm-spot-notice", "./spot-notice")
            .replace("/run/local-llm-ready", "./ready")
            .replace("/var/lib/local-llm", "./state"))


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.bash = bash_path()
        self.assertIsNotNone(self.bash, "Git Bash/bash is required (set SEC_AI_BASH)")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        (self.root / "fake-bin").mkdir()
        (self.root / "state").mkdir()
        (self.root / "state/deadline").write_text("999999\n")
        self.env = os.environ.copy()
        self.env.update(HTTP_CODE="404", NOTICE_JSON='{"action":"terminate","time":"2030-01-01T00:00:00Z"}',
                        HEALTH='{"status":"ok"}', NOW="1000", UNIT_STATE="active", METRICS="")
        self.stub("curl", r"""#!/bin/bash
case "$*" in
  *api/token*) printf 'fake-token';;
  *instance-action*)
    while (( $# )); do
      if [[ "$1" == -o ]]; then shift; printf '%s' "$NOTICE_JSON" > "$1"; fi
      shift
    done
    printf '%s' "$HTTP_CODE";;
  */health*) printf '%s' "$HEALTH";;
  */metrics*) printf '%s' "$METRICS";;
  *) exit 99;;
esac
""")
        self.stub("python3", '#!/bin/bash\nexec python "$@"\n')
        self.stub("systemctl", """#!/bin/bash
if [[ "$1" == show ]]; then printf '%s\\n' "$UNIT_STATE"; exit 0; fi
printf '%s\\n' "$*" >> actions
""")
        self.stub("logger", "#!/bin/bash\nexit 0\n")
        self.stub("mountpoint", "#!/bin/bash\nexit 1\n")
        self.stub("date", '#!/bin/bash\nprintf "%s\\n" "$NOW"\n')
        self.stub("timeout", '#!/bin/bash\nshift\nexec "$@"\n')
        # Simulated SSM session worker presence; real pgrep is never consulted.
        self.stub("pgrep", '#!/bin/bash\n[[ "$SSM_SESSION" == 1 ]]\n')
        self.env["SSM_SESSION"] = "0"

    def stub(self, name, content):
        path = self.root / "fake-bin" / name
        path.write_bytes(content.encode("utf-8"))
        path.chmod(0o755)

    def invoke(self, marker, **updates):
        script = self.root / "handler.sh"
        script.write_bytes(extract(marker).encode("utf-8"))
        env = dict(self.env, **updates)
        return subprocess.run(
            [self.bash, "-c", 'export PATH="./fake-bin:$PATH"; exec bash ./handler.sh'],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=15)

    def actions(self):
        path = self.root / "actions"
        return path.read_text().splitlines() if path.exists() else []

    def test_no_spot_notice(self):
        self.assertEqual(self.invoke("SPOT").returncode, 0)
        self.assertEqual(self.actions(), [])

    def test_unknown_spot_response(self):
        self.assertNotEqual(self.invoke("SPOT", HTTP_CODE="503").returncode, 0)
        self.assertEqual(self.actions(), [])

    def test_malformed_spot_notice(self):
        self.assertNotEqual(self.invoke("SPOT", HTTP_CODE="200", NOTICE_JSON='{"action":"bogus"}').returncode, 0)
        self.assertEqual(self.actions(), [])

    def test_valid_spot_notice_and_retry(self):
        self.assertEqual(self.invoke("SPOT", HTTP_CODE="200").returncode, 0)
        self.assertEqual(self.invoke("SPOT", HTTP_CODE="200").returncode, 0)
        self.assertEqual(sum(a.startswith("stop ") for a in self.actions()), 1)
        self.assertEqual(sum("start local-llm-terminate.service" in a for a in self.actions()), 2)

    def test_ready_health(self):
        result = self.invoke("READY")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "ready").exists())

    def test_health_failure_threshold(self):
        for _ in range(4):
            self.assertEqual(self.invoke("WATCHDOG", HEALTH='{"status":"loading"}').returncode, 0)
        self.assertEqual(self.actions(), [])
        self.assertEqual(self.invoke("WATCHDOG", HEALTH='{"status":"loading"}').returncode, 0)
        self.assertIn("--no-block start local-llm-terminate.service", self.actions())

    def test_health_success_resets_failures(self):
        for _ in range(3):
            self.assertEqual(self.invoke("WATCHDOG", HEALTH='{"status":"loading"}').returncode, 0)
        self.assertEqual(self.invoke("WATCHDOG").returncode, 0)
        self.assertFalse((self.root / "state/health-failures").exists())
        self.assertEqual(self.actions(), [])

    def test_unknown_metrics_no_idle_shutdown(self):
        (self.root / "state/idle-since").write_text("1\n")
        self.assertEqual(self.invoke("WATCHDOG", NOW="9999").returncode, 0)
        self.assertFalse((self.root / "state/idle-since").exists())
        self.assertEqual(self.actions(), [])

    def test_expired_deadline_ignores_health(self):
        (self.root / "state/deadline").write_text("1\n")
        self.assertEqual(self.invoke("WATCHDOG", UNIT_STATE="activating").returncode, 0)
        self.assertIn("--no-block start local-llm-terminate.service", self.actions())

    def test_previously_ready_inactive(self):
        (self.root / "ready").touch()
        self.assertEqual(self.invoke("WATCHDOG", UNIT_STATE="inactive").returncode, 0)
        self.assertIn("--no-block start local-llm-terminate.service", self.actions())

    IDLE_METRICS = ("llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"
                    "llamacpp:prompt_tokens_total 100\nllamacpp:tokens_predicted_total 50\n")

    def idle_after(self, minutes, session):
        """Two identical idle samples `minutes` apart; returns whether termination was requested."""
        self.assertEqual(self.invoke("WATCHDOG", METRICS=self.IDLE_METRICS, NOW="1000",
                                     SSM_SESSION=session).returncode, 0)
        self.assertEqual(self.actions(), [])
        later = str(1000 + minutes * 60)
        self.assertEqual(self.invoke("WATCHDOG", METRICS=self.IDLE_METRICS, NOW=later,
                                     SSM_SESSION=session).returncode, 0)
        return "--no-block start local-llm-terminate.service" in self.actions()

    def test_idle_without_session_terminates_at_idle_limit(self):
        self.assertTrue(self.idle_after(30, "0"))

    def test_idle_below_limit_not_terminated(self):
        self.assertFalse(self.idle_after(29, "0"))

    def test_open_ssm_session_extends_idle_limit(self):
        # Long tool-only agent work with the tunnel open must not hit the 30-minute limit.
        self.assertFalse(self.idle_after(119, "1"))

    def test_open_ssm_session_still_bounded(self):
        self.assertTrue(self.idle_after(120, "1"))

    def test_token_activity_resets_idle(self):
        self.idle_after(10, "0")
        busy = self.IDLE_METRICS.replace("tokens_predicted_total 50", "tokens_predicted_total 51")
        self.assertEqual(self.invoke("WATCHDOG", METRICS=busy, NOW="99999").returncode, 0)
        self.assertEqual((self.root / "state/idle-since").read_text().strip(), "99999")
        self.assertEqual(self.actions(), [])

    def test_activating_not_terminated(self):
        self.assertEqual(self.invoke("WATCHDOG", UNIT_STATE="activating").returncode, 0)
        self.assertEqual(self.actions(), [])

    def report(self):
        self.stub("journalctl", r"""#!/bin/bash
case "$*" in
  *"-t local-llm"*) echo 'Idle timeout reached (30 min)';;
  *"-u local-llm-prepare"*) printf 'Insufficient free model disk space\033[0m\ncurl https://example.test/file?token=abc failed\n%0300d\n' 0;;
  *"-u local-llm"*) echo 'server line';;
esac
""")
        script = re.search(r"<<'REPORT'\n(.*?)\nREPORT\n", render("prepare.sh.tftpl"), re.S).group(1)
        (self.root / "state/versions").write_text("Driver 595.10; Docker version 29.1\n")
        script = script.replace("/run/local-llm-ready", "./ready").replace("/var/lib/local-llm", "./state").replace("/models", "./models")
        (self.root / "models").mkdir(exist_ok=True)
        (self.root / "report.sh").write_bytes(script.encode("utf-8"))
        done = subprocess.run([self.bash, "-c", 'export PATH="./fake-bin:$PATH"; exec bash ./report.sh ./console'],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode, 0, done.stderr)
        return (self.root / "console").read_text().splitlines()

    def test_failure_reason_is_short_and_sanitized(self):
        lines = self.report()
        self.assertIn("LLM-REASON Insufficient free model disk space[0m", lines)
        self.assertIn("LLM-REASON curl <url> failed", lines)
        self.assertIn("LLM-REASON server line", lines)
        self.assertTrue(all(line.startswith("LLM-REASON ") and len(line) <= 171 for line in lines))

    def test_no_server_output_on_the_console_after_readiness(self):
        # Later output could describe client requests; the console is readable in the AWS account.
        (self.root / "ready").touch()
        self.assertEqual(self.report(), ["LLM-REASON Driver 595.10; Docker version 29.1", "LLM-REASON Idle timeout reached (30 min)"])

    def test_reason_survives_on_the_verified_model_disk_only(self):
        (self.root / "ready").touch()
        kept = self.root / "models/last-shutdown"
        self.report()
        self.assertFalse(kept.exists())  # Not mounted: this would be the root disk.
        self.stub("mountpoint", "#!/bin/bash\nexit 0\n")
        self.report()
        self.assertFalse(kept.exists())  # Mounted, but prepare.sh has not verified the device.
        (self.root / "state/model-device").write_text("259:1\n")
        self.assertEqual(self.report()[-1], "LLM-REASON Idle timeout reached (30 min)")
        self.assertEqual(kept.read_text().splitlines(), ["1000", "Driver 595.10; Docker version 29.1", "Idle timeout reached (30 min)"])

    def next_guest(self):
        script = render("prepare.sh.tftpl")
        step = script[script.index("last=/models/last-shutdown"):script.index("\nnvidia-smi\n")]
        step = step.replace("/dev/console", "./console").replace("/var/lib/local-llm", "./state").replace("/models", "./models")
        (self.root / "step.sh").write_bytes(("set -euo pipefail\n" + step + "\necho went on\n").encode("utf-8"))
        done = subprocess.run([self.bash, "step.sh"], cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual((done.returncode, done.stdout), (0, "went on\n"), done.stderr)

    def test_next_guest_shows_the_reason_once(self):
        (self.root / "models").mkdir()
        kept = self.root / "models/last-shutdown"
        kept.write_bytes(b"2026-12-25T13:28:30Z\nSpot interruption: terminate; stopping workload\n")
        self.next_guest()
        shown = ["LLM-PREVIOUS 2026-12-25T13:28:30Z", "LLM-PREVIOUS Spot interruption: terminate; stopping workload"]
        self.assertEqual((self.root / "console").read_text().splitlines(), shown)
        self.assertFalse(kept.exists())
        self.assertTrue((self.root / "state/previous-shutdown").exists())
        (self.root / "console").write_text("")
        self.next_guest()
        self.assertEqual((self.root / "console").read_text(), "")

    def test_unwritable_console_does_not_end_the_launch(self):
        (self.root / "models").mkdir()
        (self.root / "models/last-shutdown").write_bytes(b"x\n")
        (self.root / "console").mkdir()
        self.next_guest()

    def test_automatic_upgrades_cannot_restart_the_model_server(self):
        script = render("prepare.sh.tftpl")
        step = script[script.index("mkdir -p /etc/needrestart"):script.index("volume='")]
        # The first two polls find an upgrade in progress: it is waited for, never stopped.
        self.stub("systemctl", '''#!/bin/bash
echo "$*" >> actions
if [[ "$1" == show ]]; then n=$(cat polls 2>/dev/null || echo 0); echo $((n + 1)) > polls; (( n < 2 )) && echo activating || echo inactive; fi
exit 0
''')
        self.stub("sleep", "#!/bin/bash\nexit 0\n")
        (self.root / "step.sh").write_bytes(("set -euo pipefail\n" + step.replace("/etc/needrestart", "./nr")).encode("utf-8"))
        done = subprocess.run([self.bash, "-c", 'export PATH="./fake-bin:$PATH"; exec bash ./step.sh'],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.root / "nr/conf.d/local-llm.conf").read_text(), "$nrconf{restart} = 'l';\n")
        actions = self.actions()
        self.assertEqual(actions[0], "mask --now apt-daily.timer apt-daily-upgrade.timer")
        self.assertEqual(sum(a.startswith("show") for a in actions), 3)
        self.assertEqual(actions[-1], "mask apt-daily.service apt-daily-upgrade.service")

    def test_reason_is_reported_before_every_poweroff(self):
        unit = re.search(r"local-llm-terminate.service <<'UNIT'\n(.*?)\nUNIT\n", render(), re.S).group(1)
        # "-" and the timeout: a stuck console must never keep a paid instance running.
        self.assertIn("ExecStartPre=-/usr/bin/timeout 10 /opt/local-llm/report.sh\nExecStart=/usr/bin/systemctl --no-block poweroff", unit)


if __name__ == "__main__":
    unittest.main()
