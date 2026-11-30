#!/usr/bin/env python3
"""Offline import, inspection and comparison of private evaluation results."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from evaluation.journal import hash_ok, parse_journal, require
from evaluation.reporting import comparison_rows, dashboard
from evaluation.store import import_snapshot, open_db, runs, trials

ROOT = Path(__file__).resolve().parent


def private_path(path, suffix):
    root = ROOT / "private"
    require(not root.is_symlink() and root.resolve() == root, "private directory must not be a symlink")
    resolved = path.resolve()
    require(resolved.is_relative_to(root) and resolved.suffix.lower() == suffix, "invalid private path or extension")
    require(not path.is_symlink(), "symlink path not allowed")
    return resolved


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, default=ROOT / "private/results.sqlite3")
    sub = p.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Validate and import one journal, transactionally")
    imp.add_argument("journal", type=Path)
    imp.add_argument("--allow-partial", action="store_true")
    sub.add_parser("list", help="List run summaries")
    show = sub.add_parser("show", help="Inspect normalized trial records for one run")
    show.add_argument("run_id")
    for cmd in ("compare", "dashboard"):
        s = sub.add_parser(cmd)
        s.add_argument("--cohort", help="Exact cohort SHA256; omit to group all cohorts")
        if cmd == "dashboard":
            s.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)
    conn = None
    try:
        db = private_path(args.db, ".sqlite3")
        if args.command == "import":
            journal = private_path(args.journal, ".jsonl")
            snap = parse_journal(journal, args.allow_partial)
            conn = open_db(db)
            result = import_snapshot(conn, snap)
            print(json.dumps({"result": result, "run_id": snap["header"]["run_id"],
                              "status": snap["status"], "cohort_sha256": snap["cohort_sha256"]}, indent=2))
        else:
            cohort = getattr(args, "cohort", None)
            require(cohort is None or hash_ok(cohort), "invalid cohort hash")
            conn = open_db(db, readonly=True)
            if args.command == "show":
                selected = [r for r in runs(conn) if r["run_id"] == args.run_id]
                require(len(selected) == 1, "unknown run ID")
                print(json.dumps(dict(run=selected[0], trials=trials(conn, args.run_id)), indent=2, allow_nan=False))
            else:
                selected = runs(conn, cohort)
                if args.command == "dashboard":
                    out = private_path(args.out, ".html")
                    with out.open("x", encoding="utf-8", newline="\n") as f:
                        f.write(dashboard(selected))
                    print("Offline dashboard written to private HTML file.")
                else:
                    rows = comparison_rows(selected)
                    groups = {}
                    for row in rows:
                        groups.setdefault(row["cohort_sha256"], []).append(row)
                    print(json.dumps({"cohorts": groups}, indent=2, allow_nan=False))
        return 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        # Journal content and raw errors from SQLite are not printed.
        print("Results operation failed: " + type(exc).__name__ +
              ". Review private paths, journal schema, completion status and database version.", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
