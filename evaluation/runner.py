"""Run a bounded, synthetic benchmark against an existing local inference API."""
import hashlib
import random
import time
from pathlib import Path

from api_contract import identity, message, streamed_message, text_content, token_count, tools_content
from local_api import ContractError
from evaluation.scoring import prompt, score, strict_json, summarize, tool_answer


def build_plan(data, seed, repeats, limit=None, category=None):
    cases = [c for c in data["cases"] if category is None or c["category"] == category]
    if not cases or not 1 <= repeats <= 5 or (limit is not None and not 1 <= limit <= len(cases)):
        raise ValueError("invalid case selection or repetitions")
    rng = random.Random(seed)
    rng.shuffle(cases)
    cases = cases[:limit]
    return [(iteration, c) for iteration in range(1, repeats + 1) for c in cases]


def code_fingerprint():
    root = Path(__file__).resolve().parents[1]
    names = ("evaluate.py", "evaluation/runner.py", "evaluation/scoring.py",
             "local_api.py", "api_contract.py")
    return {name: hashlib.sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest() for name in names}


def run(api, plan, sha, context, max_tokens, max_seconds, emit, hourly_usd=None, prefix="local", stream=False, memory=None):
    """Emit normalized trial records and final summary; no raw output is retained.

    stream measures the time to the first token. memory() returns current use in MiB by name; the
    summary keeps the highest value seen after a trial. Requested tools are scored, never executed."""
    started = time.monotonic()
    peak = {}
    rows = []
    status = "complete"
    reason = None
    try:
        alias = identity(api, sha, context, prefix)
        for iteration, case in plan:
            if time.monotonic() - started >= max_seconds:
                status, reason = "partial", "time_budget"
                break
            row = {"case_id": case["id"], "category": case["category"], "iteration": iteration,
                   "expected_verdict": case["expected"].get("verdict"), "status": "request_error"}
            t0 = time.monotonic()
            try:
                request = {"model": alias, "messages": [{"role": "user", "content": prompt(case)}]}
                if "tools" in case:
                    request["tools"] = case["tools"]
                count = token_count(api.post("/v1/messages/count_tokens", request))
                row["counted_input_tokens"] = count
                if count + max_tokens > context:
                    row["error"] = "context_budget"
                elif time.monotonic() - started >= max_seconds:
                    row["error"] = "time_budget_before_generation"
                else:
                    request.update(max_tokens=max_tokens, temperature=0, stream=stream)
                    t1 = time.monotonic()
                    if stream:
                        result = streamed_message(api.post("/v1/messages", request, stream=True), alias, overlapping=True)
                    else:
                        result = message(api.post("/v1/messages", request), alias)
                    elapsed = time.monotonic() - t1
                    if stream and api.first_token_seconds is not None:
                        row["time_to_first_token_seconds"] = round(min(api.first_token_seconds, elapsed), 6)
                    row["generation_request_seconds"] = round(elapsed, 6)
                    row["usage"] = {k: result["usage"][k] for k in ("input_tokens", "output_tokens")}
                    row["output_tokens_per_request_second"] = (
                        round(result["usage"]["output_tokens"] / elapsed, 3) if elapsed > 0 else None)
                    allowed = ("end_turn", "stop_sequence", "tool_use") if "tools" in case else ("end_turn", "stop_sequence")
                    if result["stop_reason"] not in allowed:
                        row.update(status="invalid_output", error="incomplete_or_tool_response")
                    else:
                        try:
                            answer = tool_answer(case, tools_content(result)) if "tools" in case else strict_json(text_content(result))
                            row.update(status="scored", score=score(case, answer))
                        except (ValueError, TypeError, KeyError):
                            row.update(status="invalid_output", error="answer_contract")
            except (ContractError, ValueError, TypeError, KeyError, AttributeError):
                row.update(status="request_error", error="api_contract_or_transport")
            row["elapsed_seconds"] = round(time.monotonic() - t0, 6)
            rows.append(row)
            emit({"type": "trial", **row})
            for name, value in (memory() if memory else {}).items():
                peak[name] = max(value, peak.get(name, 0))
            if row["status"] == "request_error":
                status, reason = "partial", row["error"]
                break
    except KeyboardInterrupt:
        status, reason = "partial", "interrupted"
    except (ContractError, ValueError, TypeError, KeyError, AttributeError):
        status, reason = "partial", "identity_or_runtime_error"

    elapsed = time.monotonic() - started
    metrics = summarize(rows, len(plan))
    by_category = {}
    for category in sorted({c["category"] for _, c in plan}):
        by_category[category] = summarize(
            [r for r in rows if r["category"] == category],
            sum(c["category"] == category for _, c in plan))
    cost = elapsed * hourly_usd / 3600 if hourly_usd is not None else None
    summary = {
        "type": "summary", "status": status, "reason": reason,
        "elapsed_seconds": round(elapsed, 6), "metrics": metrics,
        "by_category": by_category,
        "observed_usage": {k: sum(r.get("usage", {}).get(k, 0) for r in rows)
                           for k in ("input_tokens", "output_tokens")},
        "estimated_benchmark_compute_usd": round(cost, 6) if cost is not None else None,
        "estimated_compute_usd_per_pass": round(cost / metrics["passed"], 6)
        if cost is not None and metrics["passed"] else None,
        **({"measured_peak_memory_mib": peak} if peak else {}),
    }
    emit(summary)
    return summary
