#!/usr/bin/env python3
"""Check commit-bound local CI and reviewed live acceptance records. Never deploys."""
import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CI_CHECKS = ("terraform_init", "terraform_fmt", "terraform_validate", "terraform_mock_tests",
             "powershell_parse", "python_tests")
LIVE_CHECKS = ("account_iam_network", "artifact_provenance", "budget_and_external_termination",
               "storage_preservation", "gpu_bootstrap_readiness", "api_compatibility",
               "spot_and_deadline_recovery", "cli_routing_compaction", "benchmark_reporting",
               "security_review")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def unique_pairs(items):
    out = {}
    for key, value in items:
        require(key not in out, "duplicate JSON key")
        out[key] = value
    return out


def load_record(path):
    with path.open("rb") as f:
        raw = f.read(131073)
    require(len(raw) <= 131072, "evidence record too large")
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_pairs)
    require(isinstance(value, dict), "evidence must be an object")
    return value


def validate_record(record, commit):
    require(isinstance(record, dict) and type(record.get("schema_version")) is int
            and record["schema_version"] == 1, "unsupported evidence schema")
    require(record.get("commit") == commit, "evidence commit mismatch")


def assess(commit, ci, live=None):
    require(isinstance(commit, str) and re.fullmatch(r"[a-f0-9]{40}", commit), "invalid commit")
    validate_record(ci, commit)
    require(ci.get("status") == "PASS" and ci.get("checks") == list(CI_CHECKS), "incomplete local CI")
    completed = dt.datetime.fromisoformat(ci["completed_utc"].replace("Z", "+00:00"))
    require(completed.utcoffset() == dt.timedelta(0), "CI timestamp must be UTC")
    pending = list(LIVE_CHECKS)
    if live is not None:
        validate_record(live, commit)
        checks = live.get("checks")
        require(isinstance(checks, dict) and set(checks) == set(LIVE_CHECKS), "incomplete acceptance checklist")
        pending = []
        for name in LIVE_CHECKS:
            item = checks[name]
            require(isinstance(item, dict) and item.get("status") in ("PASS", "FAIL", "PENDING"), "invalid acceptance status")
            if item["status"] == "PASS":
                evidence = item.get("evidence_ref")
                require(isinstance(evidence, str) and 0 < len(evidence.strip()) <= 500,
                        "PASS requires private evidence reference")
            else:
                pending.append(name)
    return {"commit": commit, "offline_ci": "PASS", "pending_live_checks": pending,
            "status": "RELEASE_REVIEW_READY" if not pending else "LIVE_ACCEPTANCE_REQUIRED",
            "note": "Records are operator assertions, not signed attestations or publication authorization."}


def private_path(path):
    root = ROOT / "private"
    require(root.resolve() == root and not root.is_symlink(), "invalid private directory")
    resolved = path.resolve()
    require(resolved.is_relative_to(root) and not path.is_symlink() and resolved.suffix.lower() == ".json",
            "evidence must be a private JSON file")
    return resolved


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci", required=True, type=Path)
    parser.add_argument("--acceptance", type=Path)
    args = parser.parse_args(argv)
    try:
        commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"], text=True)
        require(not dirty.strip(), "tracked working tree differs from commit")
        ci = load_record(private_path(args.ci))
        live = load_record(private_path(args.acceptance)) if args.acceptance else None
        result = assess(commit, ci, live)
        print(json.dumps(result, indent=2))
        return 2 if result["pending_live_checks"] else 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, subprocess.SubprocessError) as exc:
        print("Release gate rejected evidence: " + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
