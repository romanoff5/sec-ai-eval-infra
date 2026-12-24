"""Static local dashboard; no JavaScript, remote assets or web server."""
from collections import defaultdict
from html import escape
import json


def percent(value):
    return "N/A" if value is None else f"{100 * value:.1f}%"


def decimal(value, digits=3):
    return "N/A" if value is None else f"{value:.{digits}f}"


def f1(precision, recall):
    if precision is None or recall is None:
        return None
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def unit_cost(cost, count, scale=1):
    return cost * scale / count if cost is not None and count else None


def comparison_rows(runs):
    rows = []
    for r in runs:
        h, m, u = r["header"], r["metrics"], r["observed_usage"]
        elapsed = r["elapsed_seconds"]
        cost = r["estimated_benchmark_compute_usd"]
        rows.append({
            "run_id": r["run_id"], "cohort_sha256": r["cohort_sha256"], "started_utc": h["started_utc"],
            "artifact_sha256": h["artifact_sha256"], "context": h["context"],
            "runtime_image_declared": h["runtime_image_declared"], "instance_type_declared": h["instance_type_declared"],
            "gpu_layers_declared": h["gpu_layers_declared"], "status": r["status"], "reason": r["reason"],
            "planned": m["planned"], "attempted": m["attempted"], "scored": m["scored"], "passed": m["passed"],
            "invalid_output": m["invalid_output"], "request_error": m["request_error"], "unattempted": m["unattempted"],
            "coverage": m["coverage"], "end_to_end_pass_rate": m["end_to_end_pass_rate"],
            "scored_pass_rate": m["scored_pass_rate"], "confirmed_detection_rate": m["confirmed_detection_rate"],
            "negative_false_positive_rate": m["negative_false_positive_rate"],
            "false_confirmation_on_unknown_rate": m["false_confirmation_on_unknown_rate"],
            "insufficient_evidence_accuracy": m["insufficient_evidence_accuracy"],
            "confirmed_precision": m["confirmed_precision"], "evidence_precision": m["evidence_precision"],
            "evidence_recall": m["evidence_recall"], "field_accuracy": m["field_accuracy"],
            "input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"], "elapsed_seconds": elapsed,
            "latency": r["latency"], "measured_peak_memory_mib": r.get("measured_peak_memory_mib"),
            "tool_selection": m.get("tool_selection"),
            "output_tokens_per_benchmark_second": u["output_tokens"] / elapsed if elapsed else None,
            "hourly_usd_declared": h["hourly_usd_declared"],
            "confirmed_f1": f1(m["confirmed_precision"], m["confirmed_detection_rate"]),
            "estimated_benchmark_compute_usd": cost,
            "estimated_usd_per_million_output_tokens": unit_cost(cost, u["output_tokens"], 1_000_000),
            "estimated_usd_per_confirmed_detection": unit_cost(cost, m["binary_counts"]["tp"]),
            "estimated_compute_usd_per_pass": r["estimated_compute_usd_per_pass"],
            "eligible_for_complete_comparison": r["status"] == "complete" and m["scored"] == m["planned"],
        })
    return rows


def table(headers, rows):
    return ("<div class='scroll'><table><thead><tr>" +
            "".join("<th>" + escape(str(x)) + "</th>" for x in headers) +
            "</tr></thead><tbody>" +
            "".join("<tr>" + "".join("<td>" + escape(str(x)) + "</td>" for x in row) + "</tr>" for row in rows) +
            "</tbody></table></div>")


def dashboard(runs):
    cohorts = defaultdict(list)
    for r in runs:
        cohorts[r["cohort_sha256"]].append(r)
    parts = ["""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Security AI | Evaluation dashboard</title>
<style>
:root{color-scheme:light dark}body{font:15px system-ui,sans-serif;max-width:1450px;margin:32px auto;padding:0 20px}
h1{font-size:28px}h2{font-size:20px;margin-top:32px}h3{font-size:16px}
small,.muted{opacity:.75}.scroll{overflow:auto}table{border-collapse:collapse;width:100%;margin:12px 0}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid #8886;white-space:nowrap}th{font-size:12px}
td{font-variant-numeric:tabular-nums}details{margin:12px 0;padding:12px;border:1px solid #8886;border-radius:8px}
summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}code{overflow-wrap:anywhere}
</style></head><body><h1>Security AI — Evaluation dashboard</h1>
<p>Offline snapshot of imported synthetic benchmark runs. No ranking across different cohorts.</p>
<p class="muted">Costs are estimated benchmark-only compute, not actual AWS billing. Missing data is N/A.
Conditional metrics use scored trials only. Coverage and end-to-end pass rate include unscored trials.
Time to first token and memory are measured during the run; memory only on this PC.
Hardware, image and offload are declared; runtime identity is self-reported. Public pilot data is not a held-out benchmark.</p>"""]
    parts.append(f"<p><strong>{len(runs)}</strong> runs · <strong>{len(cohorts)}</strong> comparison cohorts</p>")
    if not runs:
        parts.append("<p>No imported runs.</p>")
    for cohort, group in sorted(cohorts.items()):
        h = group[0]["header"]
        parts.append("<h2>Cohort <code>" + escape(cohort[:16]) + "</code></h2>")
        parts.append("<p class='muted'>" + escape(f"{h['dataset_id']} | {h['planned']} planned | "
                     f"max output {h['max_tokens']} | temperature {h['temperature']} | Python {h['python_version']}") + "</p>")
        parts.append("<details><summary>Full cohort fingerprint and selection</summary><pre>" +
                     escape(json.dumps({k: h[k] for k in ("dataset_sha256", "code_sha256", "selection",
                             "timeout_seconds", "soft_time_budget_seconds")}, indent=2)) + "</pre></details>")
        rows = comparison_rows(group)
        parts.append(table(
            ["Run / model hash", "Hardware / offload", "Context", "Status", "Scored / planned", "Coverage",
             "Passed", "E2E pass", "Scored pass", "Detection", "F1", "Negative FP", "Unknown FP", "Unknown accuracy",
             "Input / output tokens", "Seconds", "First token p50 s (measured)", "Peak GPU / server MiB (measured)", "Gen. p50 s", "Gen. p95 s", "Output tok/s (run)", "USD est.", "USD/pass est.", "USD/detection est.", "USD/M output tok est."],
            [[r["run_id"][:8] + " / " + r["artifact_sha256"][:12], r["instance_type_declared"] + " / " + r["gpu_layers_declared"],
              r["context"], r["status"] + ("" if r["eligible_for_complete_comparison"] else " *"),
              f"{r['scored']}/{r['planned']}", percent(r["coverage"]), r["passed"],
              percent(r["end_to_end_pass_rate"]), percent(r["scored_pass_rate"]),
              percent(r["confirmed_detection_rate"]), percent(r["confirmed_f1"]), percent(r["negative_false_positive_rate"]),
              percent(r["false_confirmation_on_unknown_rate"]), percent(r["insufficient_evidence_accuracy"]),
              f"{r['input_tokens']} / {r['output_tokens']}", decimal(r["elapsed_seconds"], 1),
              decimal(r["latency"].get("time_to_first_token", {}).get("p50_seconds"), 3),
              " / ".join(str((r["measured_peak_memory_mib"] or {}).get(k, "N/A")) for k in ("gpu_all_programs", "server_resident")),
              decimal(r["latency"]["generation_requests_with_usage"]["p50_seconds"], 3),
              decimal(r["latency"]["generation_requests_with_usage"]["p95_seconds"], 3),
              decimal(r["output_tokens_per_benchmark_second"], 2), decimal(r["estimated_benchmark_compute_usd"], 6),
              decimal(r["estimated_compute_usd_per_pass"], 6),
              decimal(r["estimated_usd_per_confirmed_detection"], 6),
              decimal(r["estimated_usd_per_million_output_tokens"], 2)] for r in rows]))
        parts.append("<p class='muted'>* Partial or incomplete scored coverage; not eligible for complete-run comparison.</p>")
        for r in group:
            h, m = r["header"], r["metrics"]
            parts.append("<details><summary>Run " + escape(r["run_id"]) + " — details</summary>")
            parts.append("<pre>" + escape(json.dumps({k: h[k] for k in ("artifact_sha256", "runtime_image_declared",
                         "instance_type_declared", "gpu_layers_declared", "context", "started_utc", "hourly_usd_declared")}, indent=2))
                         + "</pre>")
            parts.append("<p>" + escape(f"Status: {r['status']}; reason: {r['reason'] or 'N/A'}; invalid outputs: "
                         f"{m['invalid_output']}; request errors: {m['request_error']}; unattempted: {m['unattempted']}") + "</p>")
            parts.append("<h3>Category metrics</h3>" + table(
                ["Category", "Scored / planned", "E2E pass", "Verdict", "Severity", "Evidence", "Remediation"],
                [[k, f"{v['scored']}/{v['planned']}", percent(v["end_to_end_pass_rate"]),
                  *[percent(v["field_accuracy"][f]) for f in ("verdict", "severity", "evidence", "action")]]
                 for k, v in sorted(r["by_category"].items())]))
            labels = ("confirmed", "not_confirmed", "insufficient_evidence")
            parts.append("<h3>Confusion matrix (gold rows, predicted columns)</h3>" +
                         table(["Gold / predicted", *labels], [[g, *[m["verdict_confusion"][g][p] for p in labels]] for g in labels]))
            parts.append("<h3>Observed latency</h3><pre>" + escape(json.dumps(r["latency"], indent=2)) + "</pre>")
            parts.append("<h3>All metrics</h3><pre>" + escape(json.dumps(m, indent=2)) + "</pre></details>")
    return "\n".join(parts) + "</body></html>\n"
