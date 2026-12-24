"""Validate benchmark journals (schema 1 and 2) and rebuild metrics from normalized trials."""
import datetime
import hashlib
import json
import math
import re
import uuid

from evaluation.scoring import dataset, score, strict_json, summarize

MAX_FILE = 8 * 1024 * 1024
MAX_LINE = 512 * 1024
CODE_FILES = {"evaluate.py", "evaluation/runner.py", "evaluation/scoring.py",
              "local_api.py", "api_contract.py"}
ERRORS = {
    "request_error": {"context_budget", "time_budget_before_generation", "api_contract_or_transport"},
    "invalid_output": {"incomplete_or_tool_response", "answer_contract"},
}
MEMORY = {"gpu_all_programs", "server_resident"}
REASONS = {"time_budget", "interrupted", "identity_or_runtime_error"} | ERRORS["request_error"]


def require(ok, label):
    if not ok:
        raise ValueError(label)


def integer(value, low=0, high=2**31-1):
    return type(value) is int and low <= value <= high


def number(value, low=0, high=1e9):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def hash_ok(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def validate_header(h, data):
    require(h.get("type") == "header" and type(h.get("schema_version")) is int
            and h["schema_version"] in (1, 2), "unsupported journal header")
    # Schema 2 adds where the model ran and whether replies were streamed. Schema 1 was AWS only.
    mode = h.get("mode") if h["schema_version"] == 2 else "aws"
    require(mode in ("aws", "workstation"), "invalid mode")
    require(h["schema_version"] == 1 or type(h.get("stream")) is bool, "invalid stream setting")
    require(str(uuid.UUID(h["run_id"])) == h["run_id"], "invalid run ID")
    dt = datetime.datetime.fromisoformat(h["started_utc"])
    require(dt.utcoffset() == datetime.timedelta(0), "timestamp must be UTC")
    require(h.get("dataset_id") == data["dataset_id"], "dataset not supported by this importer")
    hashes = h.get("code_sha256")
    require(isinstance(hashes, dict) and set(hashes) == CODE_FILES and all(map(hash_ok, hashes.values())),
            "invalid declared code fingerprints")
    require(hash_ok(h.get("artifact_sha256")), "invalid model hash")
    for field, regex in (
        ("runtime_image_declared", r"ghcr[.]io/ggml-org/llama[.]cpp@sha256:[a-f0-9]{64}" if mode == "aws" else r"llama[.]cpp-b[0-9]{1,8}"),
        ("instance_type_declared", r"[a-z0-9]{1,30}[.][a-z0-9]{1,30}" if mode == "aws" else r"workstation"),
        ("gpu_layers_declared", r"auto|all|[0-9]{1,6}"),
        ("python_version", r"[0-9]+[.][0-9]+[.][0-9]+[A-Za-z0-9.+-]{0,20}"),
    ):
        require(isinstance(h.get(field), str) and re.fullmatch(regex, h[field]), "invalid " + field)
    for field, low, high in (
        ("context", 2048, 262144), ("seed", 0, 2147483647), ("repeats", 1, 5),
        ("max_tokens", 64, 1024), ("timeout_seconds", 1, 600),
        ("soft_time_budget_seconds", 1, 7200), ("planned", 1, 500)
    ):
        require(integer(h.get(field), low, high), "invalid " + field)
    require(number(h.get("temperature"), 0, 0), "unsupported temperature")
    rate = h.get("hourly_usd_declared")
    require(rate is None or number(rate, 0, 200), "invalid declared hourly rate")
    cases = {c["id"]: c for c in data["cases"]}
    selection = h.get("selection")
    require(isinstance(selection, list) and len(selection) == h["planned"], "invalid selection")
    require(h["planned"] % h["repeats"] == 0, "invalid repeat count")
    width = h["planned"] // h["repeats"]
    first = []
    for pos, entry in enumerate(selection):
        require(isinstance(entry, dict) and set(entry) == {"iteration", "case_id"}, "invalid selection entry")
        require(integer(entry["iteration"], 1, 5) and entry["iteration"] == pos // width + 1
                and entry["case_id"] in cases, "invalid selection order")
        if pos < width:
            require(entry["case_id"] not in first, "duplicate case in iteration")
            first.append(entry["case_id"])
        else:
            require(entry["case_id"] == first[pos % width], "inconsistent repeat selection")
    # Retain only fields emitted by v0.6, never arbitrary journal metadata.
    keys = ("type schema_version run_id started_utc dataset_id dataset_sha256 code_sha256 python_version "
            "artifact_sha256 context runtime_image_declared instance_type_declared gpu_layers_declared "
            "seed temperature repeats max_tokens timeout_seconds soft_time_budget_seconds hourly_usd_declared "
            "planned selection").split() + (["mode", "stream"] if h["schema_version"] == 2 else [])
    return {k: h[k] for k in keys}, cases


def validate_trial(r, selected, case):
    require(r.get("type") == "trial" and r.get("case_id") == selected["case_id"]
            and type(r.get("iteration")) is int and r["iteration"] == selected["iteration"], "unexpected trial order")
    require(r.get("category") == case["category"] and r.get("expected_verdict") == case["expected"].get("verdict"),
            "trial metadata disagrees with dataset")
    status = r.get("status")
    require(status in ("scored", "invalid_output", "request_error"), "invalid trial status")
    require(number(r.get("elapsed_seconds")), "invalid elapsed time")
    clean = {k: r[k] for k in ("case_id", "iteration", "category", "expected_verdict", "status", "elapsed_seconds")}
    if status == "scored":
        actual = score(case, r["score"]["answer"])
        require(canonical(actual) == canonical(r["score"]), "score disagrees with dataset")
        require("error" not in r, "unexpected scored error")
        clean["score"] = actual
    else:
        require("score" not in r and r.get("error") in ERRORS[status], "invalid error record")
        clean["error"] = r["error"]
    if "counted_input_tokens" in r:
        require(integer(r["counted_input_tokens"], 1), "invalid token count")
        clean["counted_input_tokens"] = r["counted_input_tokens"]
    if "usage" in r:
        u = r["usage"]
        require(isinstance(u, dict) and set(u) == {"input_tokens", "output_tokens"}
                and all(integer(v) for v in u.values()), "invalid usage")
        duration = r.get("generation_request_seconds")
        throughput = r.get("output_tokens_per_request_second")
        require(number(duration) and duration <= r["elapsed_seconds"] + 0.000002, "invalid request duration")
        require(throughput is None or number(throughput), "invalid throughput")
        clean.update(usage=u, generation_request_seconds=duration)
        if "time_to_first_token_seconds" in r:
            require(number(r["time_to_first_token_seconds"]) and r["time_to_first_token_seconds"] <= duration, "invalid time to first token")
            clean["time_to_first_token_seconds"] = r["time_to_first_token_seconds"]
    else:
        require(status == "request_error", "missing generation usage")
    if status != "request_error":
        require("counted_input_tokens" in clean, "missing counted tokens")
    return clean


def latency_summary(values):
    """Nearest-rank quantiles over observed samples, not missing requests."""
    ordered = sorted(values)
    n = len(ordered)
    return {
        "samples": n,
        "mean_seconds": round(sum(ordered) / n, 6) if n else None,
        "p50_seconds": ordered[math.ceil(0.50 * n) - 1] if n else None,
        "p95_seconds": ordered[math.ceil(0.95 * n) - 1] if n else None,
    }


def metrics_for(header, cases, rows, elapsed, memory=None):
    metrics = summarize(rows, header["planned"])
    by_category = {}
    for category in sorted({cases[s["case_id"]]["category"] for s in header["selection"]}):
        planned = sum(cases[s["case_id"]]["category"] == category for s in header["selection"])
        by_category[category] = summarize([r for r in rows if r["category"] == category], planned)
    usage = {k: sum(r.get("usage", {}).get(k, 0) for r in rows) for k in ("input_tokens", "output_tokens")}
    rate = header["hourly_usd_declared"]
    cost = elapsed * rate / 3600 if elapsed is not None and rate is not None else None
    first = [r["time_to_first_token_seconds"] for r in rows if "time_to_first_token_seconds" in r]
    return dict(**({"measured_peak_memory_mib": memory} if memory else {}),
                metrics=metrics, by_category=by_category, observed_usage=usage,
                latency={
                    "attempted_trials": latency_summary([r["elapsed_seconds"] for r in rows]),
                    "generation_requests_with_usage": latency_summary(
                        [r["generation_request_seconds"] for r in rows if "usage" in r]),
                    **({"time_to_first_token": latency_summary(first)} if first else {}),
                },
                estimated_benchmark_compute_usd=round(cost, 6) if cost is not None else None,
                estimated_compute_usd_per_pass=round(cost / metrics["passed"], 6)
                if cost is not None and metrics["passed"] else None)


def parse_journal(path, allow_partial=False):
    with path.open("rb") as f:
        raw = f.read(MAX_FILE + 1)
    require(0 < len(raw) <= MAX_FILE, "journal size limit")
    # A torn final line is not a record, even if it happens to contain valid JSON.
    prefix = raw[:raw.rfind(b"\n") + 1]
    require(prefix and (prefix == raw or allow_partial), "unterminated journal line")
    records = []
    for line in prefix.splitlines():
        require(0 < len(line) <= MAX_LINE, "journal line size limit")
        record = strict_json(line.decode("utf-8"))
        require(isinstance(record, dict), "invalid journal record")
        records.append(record)
        require(len(records) <= 502, "too many records")
    require(hash_ok(records[0].get("dataset_sha256")), "invalid dataset hash")
    header, cases = validate_header(records[0], dataset(records[0]["dataset_sha256"])[0])
    rows, summary = [], None
    for r in records[1:]:
        require(summary is None, "record after summary")
        if r.get("type") == "summary":
            summary = r
            continue
        require(len(rows) < header["planned"], "too many trials")
        require(not rows or rows[-1]["status"] != "request_error", "trial after terminal error")
        selected = header["selection"][len(rows)]
        rows.append(validate_trial(r, selected, cases[selected["case_id"]]))
    if summary is None:
        require(allow_partial, "missing summary; use explicit partial import")
        status, reason, elapsed = "interrupted", "missing_summary", None
    else:
        require(prefix == raw, "trailing bytes after summary")
        status, reason, elapsed = summary.get("status"), summary.get("reason"), summary.get("elapsed_seconds")
        require(number(elapsed) and elapsed + 0.001 >= sum(r["elapsed_seconds"] for r in rows), "invalid summary elapsed")
        require((status == "complete" and reason is None and len(rows) == header["planned"]
                 and all(r["status"] != "request_error" for r in rows))
                or (status == "partial" and reason in REASONS), "invalid completion status")
        require(status == "complete" or allow_partial, "partial run requires explicit import")
    memory = (summary or {}).get("measured_peak_memory_mib")
    require(memory is None or (isinstance(memory, dict) and memory and set(memory) <= MEMORY
                               and all(integer(v, 0, 1 << 24) for v in memory.values())), "invalid memory measurement")
    computed = metrics_for(header, cases, rows, elapsed, memory)
    if summary is not None:
        for key in ("metrics", "by_category", "observed_usage"):
            require(canonical(summary.get(key)) == canonical(computed[key]), "summary metric mismatch: " + key)
        for key in ("estimated_benchmark_compute_usd", "estimated_compute_usd_per_pass"):
            actual, expected = summary.get(key), computed[key]
            require((actual is None and expected is None) or
                    (number(actual) and expected is not None and abs(actual - expected) <= 0.000002),
                    "summary cost mismatch")
    cohort = {k: header[k] for k in ("dataset_sha256", "code_sha256", "selection", "temperature", "max_tokens",
                                      "timeout_seconds", "soft_time_budget_seconds", "python_version")}
    if header["schema_version"] == 2:
        # Without the mode: comparing the same tasks on this PC and on AWS is the point.
        cohort["stream"] = header["stream"]
        cohort["dataset_sha256"] = dataset(header["dataset_sha256"])[1]
    return dict(header=header, rows=rows, status=status, reason=reason, elapsed_seconds=elapsed,
                computed=computed, prefix=prefix, prefix_sha256=hashlib.sha256(prefix).hexdigest(),
                cohort_sha256=hashlib.sha256(canonical(cohort).encode()).hexdigest())
