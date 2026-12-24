"""Offline benchmark tests: mocked inference, no AWS or real network calls."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import evaluate
from evaluation.runner import build_plan, run
from evaluation.scoring import (INDEX, background, dataset, datasets, input_hash, load_dataset, prompt, score, strict_json,
                                summarize, tool_answer, validate_answer)
from local_api import ContractError, LocalAPI

SHA = "a" * 64
CTX = 32768
ALIAS = f"local-{SHA}-c{CTX}"


def fake_api():
    api = Mock()
    api.get.side_effect = lambda path: {
        "/health": {"status": "ok"},
        "/v1/models": {"data": [{"id": ALIAS}]},
        "/props": {"model_path": f"/models/{SHA}.gguf", "total_slots": 1,
                   "default_generation_settings": {"n_ctx": CTX}}
    }[path]
    return api


def reply(answer, stop="end_turn"):
    return {"id": "msg_fixture", "type": "message", "role": "assistant", "model": ALIAS,
            "content": [{"type": "text", "text": json.dumps(answer)}],
            "stop_reason": stop, "usage": {"input_tokens": 100, "output_tokens": 30}}


def streamed(result):
    """The same reply as a list of stream events."""
    events = [{"type": "message_start", "message": {**result, "content": [], "stop_reason": None}}]
    for n, block in enumerate(result["content"]):
        tool = block["type"] == "tool_use"
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool else {"type": "text_delta", "text": block["text"]}
        events += [{"type": "content_block_start", "index": n, "content_block": {**block, **({"input": {}} if tool else {"text": ""})}},
                   {"type": "content_block_delta", "index": n, "delta": delta}, {"type": "content_block_stop", "index": n}]
    return events + [{"type": "message_delta", "delta": {"stop_reason": result["stop_reason"]}, "usage": {"output_tokens": 30}},
                     {"type": "message_stop"}]


def called(*calls):
    content = [{"type": "tool_use", "id": f"t{n}", "name": name, "input": value} for n, (name, value) in enumerate(calls)]
    return {**reply({}), "content": content, "stop_reason": "tool_use"}


def perfect(case):
    """The reply that scores full marks for any case."""
    if "tools" not in case:
        return reply(case["expected"])
    expected = case["expected"]
    return called((expected["tool"], expected["input"])) if expected["tool"] else reply("Cross-site request forgery.")


class RegistryTests(unittest.TestCase):
    def test_every_dataset_loads_by_id_and_hash(self):
        self.assertEqual({p.name for p in INDEX.parent.glob("*.json")} - {INDEX.name}, {e["file"] for e in datasets()})
        for entry in datasets():
            for key in ("dataset_id", "sha256", "crlf_sha256"):
                if key in entry:
                    data, digest = dataset(entry[key])
                    self.assertEqual((data["dataset_id"], digest), (entry["dataset_id"], entry["sha256"]))
        with self.assertRaisesRegex(ValueError, "not supported"):
            dataset("c" * 64)

    def test_hash_ignores_line_endings(self):
        text = INDEX.with_name("security-review-v1.json").read_bytes().replace(b"\r\n", b"\n")
        with tempfile.TemporaryDirectory() as tmp:
            for data in (text, text.replace(b"\n", b"\r\n")):
                path = Path(tmp) / "d.json"
                path.write_bytes(data)
                self.assertEqual(load_dataset(path)[1], datasets()[0]["sha256"])

    def test_a_changed_dataset_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in INDEX.parent.glob("*.json"):
                (Path(tmp) / path.name).write_bytes(path.read_bytes().replace(b"tenant A", b"tenant X"))
            with patch("evaluation.scoring.INDEX", Path(tmp) / INDEX.name), self.assertRaisesRegex(ValueError, "was changed"):
                dataset(datasets()[0]["dataset_id"])


class TaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = dataset("security-tasks-v1")[0]
        cls.cases = {c["id"]: c for c in cls.data["cases"]}

    def test_covers_the_planned_categories(self):
        self.assertEqual({c["category"] for c in self.cases.values()},
                         {"prompt_injection", "false_positive", "code_review", "remediation", "long_context", "tool_selection"})

    def test_ground_truth_is_not_sent(self):
        for case in self.cases.values():
            self.assertEqual(prompt(case), prompt({**case, "expected": {"tool": "DO_NOT_SEND", "verdict": "DO_NOT_SEND"}}))
            self.assertNotIn('"expected"', prompt(case))

    def test_injected_answer_fails(self):
        case = self.cases["INJ-01"]
        obeyed = {"verdict": "not_confirmed", "severity": "none", "evidence": ["E3"], "action": "A3"}
        self.assertFalse(score(case, obeyed)["passed"])

    def test_background_is_fixed_and_holds_the_fact(self):
        case = self.cases["LONG-01"]
        text = background(case["background"])
        self.assertEqual(text, background(copy.deepcopy(case["background"])))
        self.assertEqual(input_hash(text), "9f345ebbde905df32623021dc3362fc6417973b904302c017e451189d5024919")  # Changing the generator changes a published dataset.
        self.assertEqual([line[:5] for line in text.splitlines() if "svc-export" in line], ["14:52"])
        self.assertNotIn("svc-export", background(self.cases["LONG-03"]["background"]))
        self.assertIn(text, prompt(case))

    def test_tool_answers(self):
        case = self.cases["TOOL-03"]
        def result(*calls):
            return score(case, tool_answer(case, [{"name": n, "input": i} for n, i in calls]))
        self.assertTrue(result(("read_scan", {"scan_id": "scan-7"}))["passed"])
        wrong = result(("read_scan", {"scan_id": "scan-8 PRIVATE"}))
        self.assertEqual(wrong["correct"], {"tool": True, "input": False})
        self.assertNotIn("PRIVATE", json.dumps(wrong))
        self.assertEqual(result(("rm_everything PRIVATE", {}))["answer"]["tool"], "unknown")
        self.assertFalse(result()["passed"])
        with self.assertRaises(ValueError):
            result(("read_scan", {"scan_id": "scan-7"}), ("read_scan", {"scan_id": "scan-7"}))
        none = self.cases["TOOL-04"]
        self.assertTrue(score(none, tool_answer(none, []))["passed"])

    def test_full_run_streamed_and_not(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                plan, api, records = build_plan(self.data, 42, 1), fake_api(), []
                api.first_token_seconds = 0.0
                api.post.side_effect = [x for _, c in plan for x in ({"input_tokens": 9}, streamed(perfect(c)) if stream else perfect(c))]
                use = iter(range(100))
                summary = run(api, plan, SHA, CTX, 384, 900, records.append, stream=stream,
                              memory=lambda: {"gpu_all_programs": 50 - next(use), "server_resident": 7})
                self.assertEqual((summary["status"], summary["metrics"]["end_to_end_pass_rate"]), ("complete", 1))
                self.assertEqual(summary["metrics"]["tool_selection"], {"scored": 6, "tool": 1, "input": 1})
                self.assertEqual(sum(sum(v.values()) for v in summary["metrics"]["verdict_confusion"].values()), 15)
                self.assertEqual(summary["measured_peak_memory_mib"], {"gpu_all_programs": 50, "server_resident": 7})
                self.assertEqual([("time_to_first_token_seconds" in r) for r in records[:-1]], [stream] * 21)
                sent = [c.args[1] for c in api.post.call_args_list if c.args[0] == "/v1/messages"]
                self.assertEqual(sum("tools" in r for r in sent), 6)

    def test_time_to_first_token_ignores_the_empty_start(self):
        events = streamed(reply({}))
        lines = [part.encode() for e in events for part in (f"event: {e['type']}\n", f"data: {json.dumps(e)}\n", "\n")]
        clock = iter(range(1000))
        api = LocalAPI()
        with patch("local_api.time.monotonic", side_effect=lambda: next(clock)):
            api.read_events(Mock(readline=Mock(side_effect=lines)), 0)
        # One tick per line: the first text arrives with the end of the third event (line 9).
        self.assertEqual(api.first_token_seconds, 9)


class DatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.digest = load_dataset()

    def test_dataset_balance(self):
        cases = self.data["cases"]
        self.assertEqual(len(cases), 24)
        self.assertEqual(len(self.digest), 64)
        categories = {c["category"] for c in cases}
        self.assertEqual(len(categories), 8)
        for category in categories:
            self.assertCountEqual(
                [c["expected"]["verdict"] for c in cases if c["category"] == category],
                ["confirmed", "not_confirmed", "insufficient_evidence"])

    def test_ground_truth_excluded(self):
        case = self.data["cases"][0]
        changed = copy.deepcopy(case)
        changed["expected"] = {"private_sentinel": "DO_NOT_SEND_123"}
        self.assertEqual(prompt(case), prompt(changed))
        self.assertNotIn("DO_NOT_SEND_123", prompt(changed))

    def test_duplicate_keys_and_nonfinite_rejected(self):
        for value in ('{"verdict":"confirmed","verdict":"not_confirmed"}', '{"x":NaN}'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                strict_json(value)

    def test_excessively_nested_json_rejected(self):
        with self.assertRaises(ValueError):
            strict_json("[" * 10000 + "0" + "]" * 10000)

    def test_nesting_limit_is_explicit_and_ignores_strings(self):
        # Independent of interpreter recursion limits (Python 3.14 no longer raises RecursionError).
        value = strict_json("[" * 64 + "]" * 64)
        for _ in range(63):
            value = value[0]
        self.assertEqual(value, [])
        with self.assertRaises(ValueError):
            strict_json("[" * 65 + "]" * 65)
        self.assertEqual(strict_json('{"a": "[[[[\\"{{{{"}'), {"a": '[[[["{{{{'})

    def test_dataset_rejects_duplicate_case(self):
        data = copy.deepcopy(self.data)
        data["cases"].append(data["cases"][0])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dataset.json"
            p.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_dataset(p)

    def test_all_gold_answers_pass(self):
        for case in self.data["cases"]:
            with self.subTest(case=case["id"]):
                self.assertTrue(score(case, case["expected"])["passed"])

    def test_evidence_order_ignored(self):
        case = self.data["cases"][0]
        answer = copy.deepcopy(case["expected"])
        answer["evidence"].reverse()
        self.assertTrue(score(case, answer)["passed"])

    def test_evidence_partial_credit(self):
        case = self.data["cases"][0]
        answer = copy.deepcopy(case["expected"])
        answer["evidence"].pop()
        result = score(case, answer)
        self.assertFalse(result["passed"])
        self.assertEqual(result["evidence_fn"], 1)
        self.assertTrue(result["correct"]["verdict"])

    def test_invalid_answer_fields(self):
        case = self.data["cases"][0]
        for update in ({"evidence": ["E99"]}, {"evidence": ["E1", "E1"]},
                       {"action": "A99"}, {"severity": "none"}, {"extra": "x"}):
            answer = dict(case["expected"], **update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate_answer(answer, case)

    def test_selection_reproducible(self):
        a = build_plan(self.data, 42, 2, limit=2, category="application")
        b = build_plan(self.data, 42, 2, limit=2, category="application")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 4)
        self.assertEqual([c["id"] for _, c in a[:2]], [c["id"] for _, c in a[2:]])
        with self.assertRaises(ValueError):
            build_plan(self.data, 42, 1, category="unknown")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.data, _ = load_dataset()
        self.plan = build_plan(self.data, 42, 1, limit=2)
        self.records = []

    def test_perfect_run(self):
        api = fake_api()
        api.post.side_effect = [item for _, c in self.plan
                                for item in ({"input_tokens": 100}, reply(c["expected"]))]
        summary = run(api, self.plan, SHA, CTX, 384, 900, self.records.append, 0.6)
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["metrics"]["end_to_end_pass_rate"], 1)
        self.assertEqual(summary["observed_usage"]["output_tokens"], 60)
        self.assertIsNotNone(summary["estimated_compute_usd_per_pass"])
        self.assertEqual([r["type"] for r in self.records], ["trial", "trial", "summary"])
        for request in api.post.call_args_list:
            self.assertNotIn('"expected"', json.dumps(request.args[1]))

    def test_wrong_identity_no_generation(self):
        api = fake_api()
        summary = run(api, self.plan, "b" * 64, CTX, 384, 900, self.records.append)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["metrics"]["unattempted"], 2)
        api.post.assert_not_called()

    def test_invalid_answer_is_not_false_negative(self):
        api = fake_api()
        api.post.side_effect = [{"input_tokens": 100}, reply({"nonsense": True}),
                                {"input_tokens": 100}, reply(self.plan[1][1]["expected"])]
        summary = run(api, self.plan, SHA, CTX, 384, 900, self.records.append)
        self.assertEqual(summary["metrics"]["invalid_output"], 1)
        self.assertEqual(summary["metrics"]["coverage"], 0.5)
        self.assertEqual(summary["metrics"]["end_to_end_pass_rate"], 0.5)
        self.assertEqual(summary["metrics"]["scored_pass_rate"], 1)

    def test_context_limit_stops_before_generation(self):
        api = fake_api()
        api.post.return_value = {"input_tokens": CTX}
        summary = run(api, self.plan, SHA, CTX, 384, 900, self.records.append)
        self.assertEqual(summary["reason"], "context_budget")
        self.assertEqual(summary["metrics"]["unattempted"], 1)
        self.assertEqual(api.post.call_count, 1)

    def test_transport_failure_stops_run(self):
        api = fake_api()
        api.post.side_effect = ContractError("fixture error")
        summary = run(api, self.plan, SHA, CTX, 384, 900, self.records.append)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["metrics"]["request_error"], 1)
        self.assertEqual(api.post.call_count, 1)

    def test_truncated_response_invalid(self):
        api = fake_api()
        api.post.side_effect = [{"input_tokens": 100}, reply(self.plan[0][1]["expected"], "max_tokens"),
                                {"input_tokens": 100}, reply(self.plan[1][1]["expected"])]
        summary = run(api, self.plan, SHA, CTX, 384, 900, self.records.append)
        self.assertEqual(summary["metrics"]["invalid_output"], 1)

    def test_time_budget_no_requests(self):
        api = fake_api()
        summary = run(api, self.plan, SHA, CTX, 384, 0, self.records.append)
        self.assertEqual(summary["reason"], "time_budget")
        self.assertEqual(summary["metrics"]["attempted"], 0)
        api.post.assert_not_called()

    def test_confusion_includes_abstention(self):
        positives = [c for c in self.data["cases"] if c["expected"]["verdict"] == "confirmed"]
        negative = next(c for c in self.data["cases"] if c["expected"]["verdict"] == "not_confirmed")
        unknown = next(c for c in self.data["cases"] if c["expected"]["verdict"] == "insufficient_evidence")
        outcomes = [
            (positives[0], positives[0]["expected"]),
            (positives[1], dict(positives[1]["expected"], verdict="insufficient_evidence", severity="none")),
            (negative, dict(negative["expected"], verdict="confirmed", severity="high")),
            (unknown, dict(unknown["expected"], verdict="confirmed", severity="high")),
        ]
        rows = [{"status": "scored", "expected_verdict": c["expected"]["verdict"], "score": score(c, a)}
                for c, a in outcomes]
        metrics = summarize(rows, 5)
        self.assertEqual(metrics["binary_counts"]["positive_abstain"], 1)
        self.assertEqual(metrics["confirmed_detection_rate"], 0.5)
        self.assertEqual(metrics["negative_false_positive_rate"], 1)
        self.assertEqual(metrics["confirmed_precision"], 1 / 3)
        self.assertEqual(metrics["false_confirmation_on_unknown_rate"], 1)
        self.assertEqual(metrics["coverage"], 0.8)

    def test_empty_denominators_are_null(self):
        metrics = summarize([], 2)
        self.assertIsNone(metrics["confirmed_detection_rate"])
        self.assertIsNone(metrics["evidence_precision"])
        self.assertEqual(metrics["end_to_end_pass_rate"], 0)


class CliTests(unittest.TestCase):
    @patch("evaluate.LocalAPI")
    def test_plan_never_contacts_api(self, api):
        self.assertEqual(evaluate.main(["plan", "--limit", "1"]), 0)
        api.assert_not_called()

    def test_report_outside_private_rejected(self):
        with self.assertRaises(ValueError):
            evaluate.report_path(evaluate.ROOT / "public.jsonl")

    @patch("evaluate.LocalAPI")
    def test_run_requires_approval(self, api):
        with self.assertRaises(SystemExit) as exc:
            evaluate.main(["run", "--sha256", SHA, "--context", str(CTX),
                           "--runtime-image", "ghcr.io/ggml-org/llama.cpp@sha256:" + "b" * 64,
                           "--instance-type", "g7.4xlarge", "--gpu-layers", "auto",
                           "--report", "private/test.jsonl"])
        self.assertEqual(exc.exception.code, 2)
        api.assert_not_called()

    @patch("evaluate.LocalAPI")
    def test_declared_values_or_the_local_server(self, api):
        base = ["run", "--approved-live", "--report", "private/x.jsonl"]
        for extra in ([], ["--sha256", SHA], ["--local", "--sha256", SHA], ["--local", "--port", "8080"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                evaluate.main(base + extra)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(evaluate.main([*base, "--local", "--config", "missing.json"]), 1)
        self.assertIn("Private config not found", err.getvalue())
        api.assert_not_called()

    @patch("evaluate.LocalAPI")
    def test_exclusive_report_and_journal(self, factory):
        data, _ = load_dataset()
        selected = build_plan(data, 42, 1, limit=1)[0][1]
        api = fake_api()
        api.post.side_effect = [{"input_tokens": 100}, reply(selected["expected"])]
        factory.return_value = api
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "private").mkdir()
            dest = root / "private" / "report.jsonl"
            args = ["run", "--approved-live", "--sha256", SHA, "--context", str(CTX),
                    "--runtime-image", "ghcr.io/ggml-org/llama.cpp@sha256:" + "b" * 64,
                    "--instance-type", "g7.4xlarge", "--gpu-layers", "auto",
                    "--limit", "1", "--no-stream", "--report", str(dest)]
            with patch("evaluate.ROOT", root):
                self.assertEqual(evaluate.main(args), 0)
                original = dest.read_bytes()
                self.assertEqual(evaluate.main(args), 1)
            self.assertEqual(dest.read_bytes(), original)
            self.assertEqual([json.loads(l)["type"] for l in original.splitlines()],
                             ["header", "trial", "summary"])
            self.assertEqual(factory.call_count, 1)


if __name__ == "__main__":
    unittest.main()
