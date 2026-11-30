"""Exercise the actual rendered guest handlers against fake commands, not AWS."""
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

from test_bootstrap import bash_path, render


def extract(marker):
    script = re.search(rf"<<'{marker}'\n(.*?)\n{marker}\n", render(), re.S).group(1)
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


if __name__ == "__main__":
    unittest.main()
