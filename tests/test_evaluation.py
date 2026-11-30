"""Offline benchmark tests: mocked inference, no AWS or real network calls."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import evaluate
from evaluation.runner import build_plan, run
from evaluation.scoring import load_dataset, prompt, score, strict_json, summarize, validate_answer
from local_api import ContractError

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
                    "--limit", "1", "--report", str(dest)]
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
