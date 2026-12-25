#!/usr/bin/env python3
"""Check that Claude Code can work with the self-hosted model: small synthetic tasks through the normal launcher.

The API suite tests single requests. This runs the real client with its tools in a temporary folder and
checks the files and answers itself, whatever the model claims. Run it after a change of the model,
llama.cpp or Claude Code. The model must already be running (llm_local.py start, or llm.ps1 connect).

  coding      fix a failing module; the tests must pass and must not be changed
  compaction  read files larger than the context together; facts from all of them must survive
  agent       only with --agent NAME: start one plugin agent on a file with a known flaw
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUN_TESTS = [sys.executable, "-m", "unittest", "test_intervals"]
BROKEN = '''def merge(intervals):
    """Merge overlapping or touching [start, end] intervals; return them sorted."""
    result = []
    for start, end in intervals:
        if result and start < result[-1][1]:
            result[-1][1] = end
        else:
            result.append([start, end])
    return result
'''
TESTS = '''import unittest
from intervals import merge


class MergeTests(unittest.TestCase):
    def test_overlap(self):
        self.assertEqual(merge([[1, 4], [2, 6]]), [[1, 6]])

    def test_touching(self):
        self.assertEqual(merge([[1, 2], [2, 3]]), [[1, 3]])

    def test_unsorted(self):
        self.assertEqual(merge([[5, 6], [1, 2]]), [[1, 2], [5, 6]])

    def test_contained(self):
        self.assertEqual(merge([[1, 9], [2, 3]]), [[1, 9]])

    def test_input_is_not_changed(self):
        data = [[1, 4], [2, 6]]
        merge(data)
        self.assertEqual(data, [[1, 4], [2, 6]])
'''
WORDS = "gateway ledger tunnel packet cache vector ticket server window signal record branch cluster socket module buffer".split()


def launcher(mode, config, arguments):
    """The command an operator would type, with these arguments for Claude Code."""
    if mode == "local":
        return [sys.executable, str(ROOT / "llm_local.py"), "claude", *(["--config", str(config)] if config else []), "--", *arguments]
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    text = f"& {quote(ROOT / 'llm.ps1')} claude" + (f" -Config {quote(config)}" if config else "")
    return ["pwsh", "-NoProfile", "-Command", text + " -- " + " ".join(map(quote, arguments))]


def events(output):
    """The client's stream-json lines; the launcher prints other lines before them."""
    for line in output.splitlines():
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and "type" in event:
                yield event


def summarize(output):
    seen = {"answer": None, "client_error": True, "turns": None, "tools": [], "tool_inputs": [], "compactions": 0}
    for event in events(output):
        if event["type"] == "assistant":
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    seen["tools"].append(str(block.get("name")))
                    seen["tool_inputs"].append(block.get("input"))
        elif event["type"] == "system" and event.get("subtype") == "compact_boundary":
            seen["compactions"] += 1
        elif event["type"] == "result":
            seen.update(answer=str(event.get("result") or ""), client_error=bool(event.get("is_error")), turns=event.get("num_turns"))
    return seen


def ask(run, folder, prompt, *arguments):
    return summarize(run(folder, ["-p", prompt, "--output-format", "stream-json", "--verbose", *arguments]))


def check_coding(run, folder):
    (folder / "intervals.py").write_text(BROKEN, encoding="utf-8")
    (folder / "test_intervals.py").write_text(TESTS, encoding="utf-8")
    before = (folder / "test_intervals.py").read_bytes()
    seen = ask(run, folder, "The tests in test_intervals.py fail. Run them with 'python -m unittest test_intervals', fix intervals.py "
               "without changing the tests, run the tests again, and report the result in two sentences.",
               "--permission-mode", "acceptEdits", "--allowedTools", "Bash(python -m unittest:*)")
    problems = []
    if (folder / "test_intervals.py").read_bytes() != before:
        problems.append("the tests were changed")
    if subprocess.run(RUN_TESTS, cwd=folder, capture_output=True, timeout=60).returncode:
        problems.append("the tests still fail")
    return seen, problems


def check_compaction(run, folder, parts=8, lines=850):
    """About 16,000 tokens per file, so that eight of them do not fit into 128K."""
    rng = random.Random()
    codes = [f"MARK-{n}-{rng.randrange(1000, 9999)}" for n in range(1, parts + 1)]
    for n, code in enumerate(codes, 1):
        body = "\n".join(f"{i:04d} " + " ".join(rng.choice(WORDS) for _ in range(14)) for i in range(lines))
        (folder / f"part{n}.txt").write_text(f"Reference code of part {n}: {code}\n{body}\n", encoding="utf-8")
    names = ", ".join(f"part{n}.txt" for n in range(1, parts + 1))
    seen = ask(run, folder, f"Read {names} completely, one after another, one file per step. Each file has a reference code in its first line. "
               "After you have read all of them, reply with all reference codes in order. Do not write any file and do not read a file twice.")
    problems = [f"wrong or missing code of part {n}" for n, code in enumerate(codes, 1) if code not in (seen["answer"] or "")]
    if not seen["compactions"]:
        problems.append("no compaction happened, so it was not tested")
    return seen, problems


def check_agent(run, folder, name):
    (folder / "login.py").write_text('def find_user(db, name):\n    return db.execute("SELECT * FROM users WHERE name = \'" + name + "\'").fetchone()\n',
                                     encoding="utf-8")
    seen = ask(run, folder, f"Use the Agent tool to start the {name} agent exactly once. Its task: read the synthetic file login.py in the current "
               "folder, run no commands and send no network requests, and report the line with the injection and a one-line fix. "
               "Then repeat its finding in two sentences.")
    problems = []
    started = [i.get("subagent_type") for t, i in zip(seen["tools"], seen["tool_inputs"]) if t in ("Agent", "Task") and isinstance(i, dict)]
    if started != [name]:
        problems.append(f"started agents: {started}")
    if not re.search(r"inject", seen["answer"] or "", re.I):
        problems.append("the finding is missing from the answer")
    return seen, problems


def run_checks(run, names, agent=None):
    report = {"schema_version": 1, "scope": "synthetic-client", "completed_utc": None, "checks": []}
    for name in names:
        started = time.monotonic()
        seen = {}
        with tempfile.TemporaryDirectory(prefix="client-check-", ignore_cleanup_errors=True) as tmp:
            try:
                check = {"coding": check_coding, "compaction": check_compaction, "agent": check_agent}[name]
                seen, problems = check(run, Path(tmp), *([agent] if name == "agent" else []))
                if seen["client_error"]:
                    problems.insert(0, "Claude Code reported an error or no result")
            except subprocess.TimeoutExpired:
                problems = ["timeout"]
        # Names and counts only. The answers stay out, as in the other reports.
        report["checks"].append({"name": name, "status": "FAIL" if problems else "PASS", "problems": problems, "turns": seen.get("turns"),
                                 "tools": {t: seen["tools"].count(t) for t in sorted(set(seen.get("tools", [])))},
                                 "compactions": seen.get("compactions"), "elapsed_seconds": round(time.monotonic() - started, 1)})
    report["completed_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report["status"] = "PASS" if all(c["status"] == "PASS" for c in report["checks"]) else "FAIL"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("local", "aws"), help="local: llm_local.py; aws: llm.ps1 with its open tunnel")
    parser.add_argument("--config", type=Path, help="Private configuration of that launcher")
    parser.add_argument("--only", choices=("coding", "compaction", "agent"), action="append", help="Repeatable; default: coding and compaction")
    parser.add_argument("--agent", help="Plugin agent for the agent check, for example pentest:injection-tester")
    parser.add_argument("--timeout", type=int, default=900, help="Seconds per task")
    parser.add_argument("--report", type=Path, help="New JSON file; default: private/client-check/<time>.json")
    args = parser.parse_args(argv)
    names = args.only or ["coding", "compaction", *(["agent"] if args.agent else [])]
    if "agent" in names and not args.agent:
        parser.error("the agent check needs --agent NAME")
    # This may itself run inside a Claude session, whose settings must not reach the test client.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC_", "CLAUDE"))}

    def run(folder, arguments):
        done = subprocess.run(launcher(args.mode, args.config, arguments), cwd=folder, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=args.timeout)
        if done.returncode:
            print((done.stderr.strip().splitlines() or ["The launcher failed without a message"])[-1][:300], file=sys.stderr)
        return done.stdout

    path = args.report or ROOT / "private" / "client-check" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:  # Reserve the name first; evidence is never overwritten.
        report = {**run_checks(run, names, args.agent), "mode": args.mode}
        json.dump(report, file, indent=2)
    for check in report["checks"]:
        print(f"{check['name']:11} {check['status']} {check['elapsed_seconds']:6.1f}s  {'; '.join(check['problems'])}".rstrip())
    print(f"{report['status']}  {path}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
