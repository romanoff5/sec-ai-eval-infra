"""Offline SQLite and reporting tests using real v0.6 journal output."""
import copy
import hashlib
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import evaluate
import results
from evaluation.journal import canonical, latency_summary, parse_journal
from evaluation.reporting import comparison_rows, dashboard, f1, unit_cost
from evaluation.runner import build_plan
from evaluation.scoring import dataset, load_dataset
from evaluation.store import import_snapshot, open_db, runs, trials
from test_evaluation import SHA, CTX, fake_api, perfect, reply, streamed

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class ResultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "private").mkdir()
        self.journal = self.root / "private/run.jsonl"
        self.db = self.root / "private/results.sqlite3"
        data, _ = load_dataset()
        case = build_plan(data, 42, 1, limit=1)[0][1]
        api = fake_api()
        api.post.side_effect = [{"input_tokens": 100}, reply(case["expected"])]
        with patch.object(evaluate, "ROOT", self.root), patch.object(evaluate, "LocalAPI", return_value=api):
            self.assertEqual(evaluate.main([
                "run", "--approved-live", "--sha256", SHA, "--context", str(CTX),
                "--runtime-image", "ghcr.io/ggml-org/llama.cpp@sha256:" + "b" * 64,
                "--instance-type", "g7.4xlarge", "--gpu-layers", "auto", "--limit", "1",
                "--hourly-usd", "0.60", "--no-stream", "--report", str(self.journal)]), 0)
        self.raw = self.journal.read_bytes()
        self.records = [json.loads(line) for line in self.raw.splitlines()]

    def write(self, records):
        self.journal.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in records), encoding="utf-8")

    def snapshot(self, partial=False):
        return parse_journal(self.journal, partial)

    def test_roundtrip_real_v06_journal(self):
        s = self.snapshot()
        self.assertEqual(s["status"], "complete")
        self.assertEqual(s["computed"]["metrics"]["passed"], 1)
        self.assertEqual(s["computed"]["observed_usage"]["output_tokens"], 30)

    def test_schema_1_journal_gives_the_same_results(self):
        """The fixture and the expected hashes were made with the code before schema 2 (commit 3b74757)."""
        s = parse_journal(FIXTURES / "journal-v1.txt")
        expected = json.loads((FIXTURES / "journal-v1.expected.json").read_text(encoding="utf-8"))
        for part in ("computed", "rows", "header"):
            self.assertEqual(hashlib.sha256(canonical(s[part]).encode()).hexdigest(), expected[part + "_sha256"], part)
        self.assertEqual(s["cohort_sha256"], expected["cohort_sha256"])

    def local_run(self):
        """A run against the model on this PC, streamed, with the new dataset."""
        plan = build_plan(dataset("security-tasks-v1")[0], 42, 1)
        api, journal = fake_api(), self.root / "private/local.jsonl"
        alias = f"workstation-{SHA}-c{CTX}"
        get = api.get.side_effect
        api.get.side_effect = lambda path: {"data": [{"id": alias}]} if path == "/v1/models" else get(path)
        api.first_token_seconds = 0.0
        api.post.side_effect = [x for _, c in plan for x in ({"input_tokens": 9}, streamed({**perfect(c), "model": alias}))]
        state = {"sha256": SHA, "context": CTX, "port": 8081, "build": "llama.cpp-b13645", "process_id": 1, "gpu_layers": "auto"}
        with patch.object(evaluate, "ROOT", self.root), patch.object(evaluate, "LocalAPI", return_value=api) as factory, \
                patch("llm_local.Config"), patch("llm_local.running_server", return_value=state), \
                patch("llm_local.gpu_used_mib", return_value=6000), patch("local_process.resident_mib", return_value=None):
            self.assertEqual(evaluate.main(["run", "--approved-live", "--local", "--dataset", "security-tasks-v1", "--report", str(journal)]), 0)
        self.assertEqual(factory.call_args.args[1], 8081)
        return journal

    def test_old_and_local_journals_share_a_database_and_report(self):
        journal = self.local_run()
        with closing(open_db(self.db)) as c:
            for path in (FIXTURES / "journal-v1.txt", self.journal, journal):
                self.assertEqual(import_snapshot(c, parse_journal(path)), "imported")
            selected = runs(c)
        rows = {r["instance_type_declared"]: r for r in comparison_rows(selected)}
        local = rows["workstation"]
        self.assertEqual((local["passed"], local["runtime_image_declared"]), (21, "llama.cpp-b13645"))
        self.assertEqual(local["measured_peak_memory_mib"], {"gpu_all_programs": 6000})
        self.assertEqual(local["latency"]["time_to_first_token"]["samples"], 21)
        self.assertEqual(len({r["cohort_sha256"] for r in selected}), 3)
        html = dashboard(selected)
        self.assertIn("6000 / N/A", html)
        self.assertIn("workstation / auto", html)

    def test_schema_2_fields_are_checked(self):
        records = [json.loads(line) for line in self.local_run().read_text(encoding="utf-8").splitlines()]
        for change in (lambda r: r[0].update(mode="cloud"), lambda r: r[0].update(stream="yes"), lambda r: r[0].pop("mode"),
                       lambda r: r[0].update(mode="aws"), lambda r: r[0].update(instance_type_declared="g7.4xlarge"),
                       lambda r: r[-1].update(measured_peak_memory_mib={"prompt": 1}),
                       lambda r: r[-1].update(measured_peak_memory_mib={"server_resident": "PRIVATE"}),
                       lambda r: r[1].update(time_to_first_token_seconds=10 ** 6)):
            altered = copy.deepcopy(records)
            change(altered)
            self.write(altered)
            with self.assertRaises(ValueError):
                self.snapshot()
        self.write(records)
        self.assertEqual(self.snapshot()["computed"]["metrics"]["passed"], 21)

    def test_import_idempotent(self):
        with closing(open_db(self.db)) as c:
            s = self.snapshot()
            self.assertEqual(import_snapshot(c, s), "imported")
            self.assertEqual(import_snapshot(c, s), "unchanged")
            self.assertEqual(len(runs(c)), 1)
            self.assertEqual(len(trials(c, s["header"]["run_id"])), 1)

    def test_interrupted_requires_opt_in(self):
        self.write(self.records[:2])
        with self.assertRaises(ValueError):
            self.snapshot()
        s = self.snapshot(True)
        self.assertEqual(s["status"], "interrupted")
        self.assertIsNone(s["computed"]["estimated_benchmark_compute_usd"])

    def test_torn_tail_and_append(self):
        prefix = b"".join(self.raw.splitlines(keepends=True)[:2])
        self.journal.write_bytes(prefix + b'{"type":')
        s = self.snapshot(True)
        self.assertEqual(s["prefix"], prefix)
        with closing(open_db(self.db)) as c:
            self.assertEqual(import_snapshot(c, s), "imported")
            self.journal.write_bytes(self.raw)
            self.assertEqual(import_snapshot(c, self.snapshot()), "extended")
            self.assertEqual(runs(c)[0]["status"], "complete")
            self.assertEqual(len(trials(c, s["header"]["run_id"])), 1)

    def test_modified_run_rejected(self):
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot())
            altered = copy.deepcopy(self.records)
            altered[0]["artifact_sha256"] = "c" * 64
            self.write(altered)
            with self.assertRaises(ValueError):
                import_snapshot(c, self.snapshot())
            self.assertEqual(runs(c)[0]["header"]["artifact_sha256"], SHA)

    def test_score_tampering(self):
        self.records[1]["score"]["passed"] = False
        self.write(self.records)
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_summary_tampering(self):
        self.records[2]["metrics"]["passed"] = 0
        self.write(self.records)
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_dataset_hash_mismatch(self):
        self.records[0]["dataset_sha256"] = "c" * 64
        self.write(self.records)
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_duplicate_trial_rejected(self):
        self.write(self.records[:2] + self.records[1:])
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_unknown_fields_not_stored(self):
        self.records[0]["raw_prompt"] = "PRIVATE_SENTINEL"
        self.records[1]["raw_response"] = "PRIVATE_SENTINEL"
        self.write(self.records)
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot())
            row = runs(c)[0]
            self.assertNotIn("PRIVATE_SENTINEL", json.dumps(row))
            self.assertNotIn("PRIVATE_SENTINEL", json.dumps(trials(c, row["run_id"])))

    def test_cohort_changes_with_generation_settings(self):
        original = self.snapshot()["cohort_sha256"]
        self.records[0]["max_tokens"] += 1
        self.write(self.records)
        self.assertNotEqual(self.snapshot()["cohort_sha256"], original)

    def test_cohort_same_for_other_model(self):
        original = self.snapshot()["cohort_sha256"]
        self.records[0]["artifact_sha256"] = "c" * 64
        self.write(self.records)
        self.assertEqual(self.snapshot()["cohort_sha256"], original)

    def test_readonly_report_and_dashboard(self):
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot())
        c = open_db(self.db, readonly=True)
        self.addCleanup(c.close)
        selected = runs(c)
        r = comparison_rows(selected)[0]
        self.assertTrue(r["eligible_for_complete_comparison"])
        self.assertEqual(r["end_to_end_pass_rate"], 1)
        html = dashboard(selected)
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("Confusion matrix", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("https://", html)

    def test_unit_costs_and_f1(self):
        self.assertAlmostEqual(f1(0.5, 1.0), 2 / 3)
        self.assertEqual(f1(0.0, 0.0), 0.0)
        self.assertIsNone(f1(None, 1.0))
        self.assertAlmostEqual(unit_cost(0.5, 250_000, 1_000_000), 2.0)
        self.assertIsNone(unit_cost(0.5, 0))
        self.assertIsNone(unit_cost(None, 10))
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot())
            row = runs(c)[0]
        row["estimated_benchmark_compute_usd"] = 0.5
        row["observed_usage"]["output_tokens"] = 1000
        row["metrics"]["binary_counts"]["tp"] = 2
        r = comparison_rows([row])[0]
        self.assertEqual(r["estimated_usd_per_million_output_tokens"], 500)
        self.assertEqual(r["estimated_usd_per_confirmed_detection"], 0.25)
        self.assertIn("USD/M output tok est.", dashboard([row]))

    def test_partial_not_eligible(self):
        self.write(self.records[:2])
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot(True))
            r = comparison_rows(runs(c))[0]
            self.assertFalse(r["eligible_for_complete_comparison"])
            self.assertIsNone(r["output_tokens_per_benchmark_second"])
            self.assertIsNone(r["estimated_compute_usd_per_pass"])

    def test_html_escapes(self):
        with closing(open_db(self.db)) as c:
            import_snapshot(c, self.snapshot())
            row = runs(c)[0]
            row["header"]["instance_type_declared"] = "<script>alert(1)</script>"
            html = dashboard([row])
            self.assertNotIn("<script>", html)
            self.assertIn("&lt;script&gt;", html)

    def test_cli_private_paths_and_no_overwrite(self):
        with patch.object(results, "ROOT", self.root):
            self.assertEqual(results.main(["--db", str(self.db), "import", str(self.journal)]), 0)
            out = self.root / "private/dashboard.html"
            self.assertEqual(results.main(["--db", str(self.db), "dashboard", "--out", str(out)]), 0)
            original = out.read_bytes()
            self.assertEqual(results.main(["--db", str(self.db), "dashboard", "--out", str(out)]), 1)
            self.assertEqual(out.read_bytes(), original)
            self.assertEqual(results.main(["--db", str(self.db), "dashboard", "--out",
                                          str(self.root / "outside.html")]), 1)
            self.assertFalse((self.root / "outside.html").exists())

    def test_latency_nearest_rank_and_missing(self):
        self.assertEqual(latency_summary([4, 1, 3, 2])["p50_seconds"], 2)
        self.assertEqual(latency_summary([4, 1, 3, 2])["p95_seconds"], 4)
        self.assertIsNone(latency_summary([])["p95_seconds"])
        latency = self.snapshot()["computed"]["latency"]
        self.assertEqual(latency["generation_requests_with_usage"]["samples"], 1)

    def test_foreign_database_rejected(self):
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("PRAGMA user_version=1")
            c.commit()
        with self.assertRaises(ValueError):
            open_db(self.db)

    def test_readonly_missing_db_no_creation(self):
        with patch.object(results, "ROOT", self.root):
            self.assertEqual(results.main(["--db", str(self.db), "list"]), 1)
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
