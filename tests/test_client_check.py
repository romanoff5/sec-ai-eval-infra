"""client_check.py with a stand-in client: no model, no network."""
import contextlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import client_check as cc

FIXED = cc.BROKEN.replace("in intervals:", "in sorted(intervals):").replace("start < ", "start <= ").replace("= end\n", "= max(result[-1][1], end)\n")


def stream(answer, tools=(), compactions=0, error=False):
    lines = ["Starting Claude Code in C:\\x -> http://127.0.0.1:8081", "{ not json", '{"checks": []}']
    lines += [json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": n, "input": i}]}}) for n, i in tools]
    lines += [json.dumps({"type": "system", "subtype": "compact_boundary"})] * compactions
    return "\n".join([*lines, json.dumps({"type": "result", "result": answer, "is_error": error, "num_turns": 3})])


class ClientCheckTests(unittest.TestCase):
    def check(self, name, client, agent=None):
        return cc.run_checks(client, [name], agent)["checks"][0]

    def test_coding_result_is_verified_independently(self):
        def fixes(folder, arguments):
            (folder / "intervals.py").write_text(FIXED)
            return stream("5 tests passed", [("Edit", {}), ("Bash", {}), ("Bash", {})])

        def only_claims(folder, arguments):
            return stream("All tests pass now.")

        def changes_the_tests(folder, arguments):
            (folder / "test_intervals.py").write_text("import unittest\n")
            return stream("All tests pass now.")

        good = self.check("coding", fixes)
        self.assertEqual((good["status"], good["tools"], good["turns"]), ("PASS", {"Bash": 2, "Edit": 1}, 3))
        self.assertEqual(self.check("coding", only_claims)["problems"], ["the tests still fail"])
        self.assertIn("the tests were changed", self.check("coding", changes_the_tests)["problems"])

    def test_the_model_may_run_only_the_tests(self):
        def client(folder, arguments):
            self.assertEqual(arguments[arguments.index("--allowedTools") + 1], "Bash(python -m unittest:*)")
            self.assertNotIn("bypassPermissions", arguments)
            return stream("")
        self.check("coding", client)

    def compaction(self, compactions=1, lose=None):
        def client(folder, arguments):
            codes = [re.search(r"MARK-\d-\d+", (folder / f"part{n}.txt").read_text())[0] for n in range(1, 9)]
            return stream(" ".join(c for n, c in enumerate(codes, 1) if n != lose), compactions=compactions)
        return self.check("compaction", client)

    def test_compaction_must_happen_and_keep_the_facts(self):
        self.assertEqual(self.compaction()["status"], "PASS")
        self.assertEqual(self.compaction(lose=3)["problems"], ["wrong or missing code of part 3"])
        self.assertEqual(self.compaction(compactions=0)["problems"], ["no compaction happened, so it was not tested"])

    def test_exactly_the_named_agent_runs_once(self):
        name = "pentest:injection-tester"
        call = ("Agent", {"subagent_type": name})
        run = lambda *tools: self.check("agent", lambda f, a: stream("SQL injection in line 2", tools), name)
        self.assertEqual(run(call, ("Read", {}))["status"], "PASS")
        for wrong in ((), (call, call), (("Agent", {"subagent_type": "Explore"}),)):
            self.assertEqual(run(*wrong)["status"], "FAIL")

    def test_client_errors_and_timeouts_fail(self):
        def slow(folder, arguments):
            raise subprocess.TimeoutExpired("claude", 1)
        self.assertEqual(self.check("coding", slow)["problems"], ["timeout"])
        for output in ("", stream("x", error=True)):
            self.assertIn("Claude Code reported an error or no result", self.check("compaction", lambda f, a: output)["problems"])

    def test_launcher_commands(self):
        local = cc.launcher("local", None, ["-p", "a b"])
        self.assertEqual(local[1:], [str(ROOT / "llm_local.py"), "claude", "--", "-p", "a b"])
        aws = cc.launcher("aws", pathlib.Path("c.json"), ["-p", "it's"])
        self.assertTrue(aws[-1].endswith("claude -Config 'c.json' -- '-p' 'it''s'"), aws[-1])

    def test_report_has_no_answers_and_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "r.json"
            done = subprocess.CompletedProcess([], 1, stream("SECRET-ANSWER"), "launcher message")
            real = subprocess.run
            fake = lambda command, **k: real(command, **k) if command == cc.RUN_TESTS else (seen.append(k["env"]), done)[1]
            seen = []
            with patch.object(cc.subprocess, "run", fake), patch.dict(cc.os.environ, {"ANTHROPIC_BASE_URL": "https://example.invalid", "CLAUDECODE": "1"}), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cc.main(["local", "--only", "coding", "--report", str(path)]), 1)
                with self.assertRaises(FileExistsError):
                    cc.main(["local", "--only", "coding", "--report", str(path)])
            self.assertNotIn("SECRET-ANSWER", path.read_text())
            self.assertEqual(json.loads(path.read_text())["mode"], "local")
            # Settings of a surrounding Claude session must not redirect the test client.
            self.assertFalse([k for k in seen[0] if k.upper().startswith(("ANTHROPIC_", "CLAUDE"))])


if __name__ == "__main__":
    unittest.main()
