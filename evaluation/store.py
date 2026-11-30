"""Versioned SQLite storage for verified benchmark snapshots."""
import hashlib
import json
import sqlite3

from evaluation.journal import canonical, require

VERSION = 1
APPLICATION_ID = 0x53414945  # SAIE
SCHEMA = """
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    cohort_sha256 TEXT NOT NULL,
    artifact_sha256 TEXT NOT NULL,
    started_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('complete','partial','interrupted')),
    reason TEXT,
    prefix_bytes INTEGER NOT NULL,
    prefix_sha256 TEXT NOT NULL,
    header_json TEXT NOT NULL,
    elapsed_seconds REAL,
    computed_json TEXT NOT NULL
);
CREATE TABLE trials (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    iteration INTEGER NOT NULL,
    case_id TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('scored','invalid_output','request_error')),
    trial_json TEXT NOT NULL,
    PRIMARY KEY(run_id, position),
    UNIQUE(run_id, iteration, case_id)
);
CREATE INDEX runs_cohort ON runs(cohort_sha256, started_utc);
CREATE INDEX runs_artifact ON runs(artifact_sha256);
CREATE INDEX trials_category ON trials(run_id, category);
"""


def open_db(path, readonly=False):
    if readonly:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    else:
        conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        application = conn.execute("PRAGMA application_id").fetchone()[0]
        if version == 0 and application == 0 and not readonly:
            require(not conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone(),
                    "refusing to initialize an unrelated SQLite database")
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + f"\nPRAGMA application_id={APPLICATION_ID};\nPRAGMA user_version={VERSION};\nCOMMIT;")
        else:
            require(version == VERSION and application == APPLICATION_ID, "unsupported results database schema")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")  # Stable read snapshot for multi-query inspection.
        return conn
    except Exception:
        conn.close()
        raise


def import_snapshot(conn, snapshot):
    h = snapshot["header"]
    run_id = h["run_id"]
    prefix = snapshot["prefix"]
    try:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT status,prefix_bytes,prefix_sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if old:
            if old["prefix_sha256"] == snapshot["prefix_sha256"] and old["prefix_bytes"] == len(prefix):
                conn.commit()
                return "unchanged"
            # Only an interrupted snapshot without summary can grow. Never rewrite history.
            require(old["status"] == "interrupted" and len(prefix) > old["prefix_bytes"]
                    and hashlib.sha256(prefix[:old["prefix_bytes"]]).hexdigest() == old["prefix_sha256"],
                    "run ID collision or non-append journal change")
            conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
        conn.execute("""INSERT INTO runs
            (run_id,cohort_sha256,artifact_sha256,started_utc,status,reason,prefix_bytes,prefix_sha256,
             header_json,elapsed_seconds,computed_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id, snapshot["cohort_sha256"], h["artifact_sha256"], h["started_utc"], snapshot["status"],
             snapshot["reason"], len(prefix), snapshot["prefix_sha256"], canonical(h), snapshot["elapsed_seconds"],
             canonical(snapshot["computed"])))
        conn.executemany("""INSERT INTO trials
            (run_id,position,iteration,case_id,category,status,trial_json) VALUES (?,?,?,?,?,?,?)""",
            [(run_id, pos, r["iteration"], r["case_id"], r["category"], r["status"], canonical(r))
             for pos, r in enumerate(snapshot["rows"], 1)])
        conn.commit()
        return "extended" if old else "imported"
    except Exception:
        conn.rollback()
        raise


def runs(conn, cohort=None):
    query = "SELECT * FROM runs"
    args = ()
    if cohort is not None:
        query += " WHERE cohort_sha256=?"
        args = (cohort,)
    query += " ORDER BY cohort_sha256,started_utc,run_id"
    return [dict(run_id=r["run_id"], cohort_sha256=r["cohort_sha256"], status=r["status"], reason=r["reason"],
                 prefix_sha256=r["prefix_sha256"], elapsed_seconds=r["elapsed_seconds"],
                 header=json.loads(r["header_json"]), **json.loads(r["computed_json"]))
            for r in conn.execute(query, args)]


def trials(conn, run_id):
    require(conn.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone(), "unknown run ID")
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT trial_json FROM trials WHERE run_id=? ORDER BY position", (run_id,))]
