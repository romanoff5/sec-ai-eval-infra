"""Release-gate tests use synthetic evidence, never actual AWS or CI records."""
import tempfile
import unittest
from pathlib import Path

from release_gate import CI_CHECKS, LIVE_CHECKS, assess, load_record

SHA = "a" * 40


def ci():
    return {"schema_version": 1, "commit": SHA, "status": "PASS",
            "checks": list(CI_CHECKS), "completed_utc": "2026-01-01T00:00:00Z"}


def live():
    return {"schema_version": 1, "commit": SHA,
            "checks": {name: {"status": "PASS", "evidence_ref": "synthetic fixture"} for name in LIVE_CHECKS}}


class ReleaseGateTests(unittest.TestCase):
    def test_offline_not_release_ready(self):
        result = assess(SHA, ci())
        self.assertEqual(result["status"], "LIVE_ACCEPTANCE_REQUIRED")
        self.assertEqual(result["pending_live_checks"], list(LIVE_CHECKS))

    def test_review_ready_only_when_all_checks_pass(self):
        result = assess(SHA, ci(), live())
        self.assertEqual(result["status"], "RELEASE_REVIEW_READY")
        self.assertEqual(result["pending_live_checks"], [])

    def test_wrong_commit(self):
        with self.assertRaises(ValueError):
            assess("b" * 40, ci())
        record = live()
        record["commit"] = "b" * 40
        with self.assertRaises(ValueError):
            assess(SHA, ci(), record)

    def test_incomplete_ci(self):
        record = ci()
        record["checks"].pop()
        with self.assertRaises(ValueError):
            assess(SHA, record)

    def test_pending_or_failed_live_check(self):
        record = live()
        record["checks"][LIVE_CHECKS[0]]["status"] = "FAIL"
        record["checks"][LIVE_CHECKS[1]]["status"] = "PENDING"
        self.assertEqual(assess(SHA, ci(), record)["pending_live_checks"], list(LIVE_CHECKS[:2]))

    def test_pass_requires_evidence(self):
        record = live()
        record["checks"][LIVE_CHECKS[0]]["evidence_ref"] = " "
        with self.assertRaises(ValueError):
            assess(SHA, ci(), record)

    def test_missing_check(self):
        record = live()
        del record["checks"][LIVE_CHECKS[0]]
        with self.assertRaises(ValueError):
            assess(SHA, ci(), record)

    def test_reject_non_utc_timestamp(self):
        record = ci()
        record["completed_utc"] = "2026-01-01T01:00:00+01:00"
        with self.assertRaises(ValueError):
            assess(SHA, record)

    def test_duplicate_keys_and_large_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "record.json"
            path.write_text('{"status":"PASS","status":"FAIL"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_record(path)
            path.write_bytes(b" " * 131073)
            with self.assertRaises(ValueError):
                load_record(path)


if __name__ == "__main__":
    unittest.main()
