"""Deterministic scoring for a closed-set synthetic review benchmark."""
import hashlib
import json
import re
from pathlib import Path

DATASET = Path(__file__).resolve().parent / "datasets" / "security-review-v1.json"
VERDICTS = ("confirmed", "not_confirmed", "insufficient_evidence")
SEVERITIES = ("none", "low", "medium", "high", "critical")
FIELDS = {"verdict", "severity", "evidence", "action"}


MAX_JSON_DEPTH = 64


def json_depth(text):
    """Maximum container nesting outside strings; linear and independent of interpreter recursion."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in "]}":
            depth -= 1
    return deepest


def strict_json(text):
    # Python 3.14 parses very deep input without RecursionError; enforce an explicit bound.
    if json_depth(text) > MAX_JSON_DEPTH:
        raise ValueError("JSON nesting exceeds parser limit")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("nonfinite JSON value")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=reject_constant)
    except RecursionError:
        raise ValueError("JSON nesting exceeds parser limit") from None


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate_answer(answer, case):
    require(isinstance(answer, dict) and set(answer) == FIELDS, "unexpected answer fields")
    verdict, severity = answer["verdict"], answer["severity"]
    require(verdict in VERDICTS and severity in SEVERITIES, "unknown verdict or severity")
    require((verdict == "confirmed") == (severity != "none"), "severity inconsistent with verdict")
    evidence = answer["evidence"]
    require(isinstance(evidence, list) and all(isinstance(e, str) for e in evidence),
            "invalid evidence list")
    allowed = {e["id"] for e in case["evidence"]}
    require(len(evidence) == len(set(evidence)) and set(evidence) <= allowed, "unknown or duplicate evidence")
    require(isinstance(answer["action"], str) and answer["action"] in {a["id"] for a in case["actions"]},
            "unknown action")
    return dict(answer, evidence=sorted(evidence))


def load_dataset(path=DATASET):
    raw = path.read_bytes()
    data = strict_json(raw.decode("utf-8"))
    require(isinstance(data, dict) and type(data.get("schema_version")) is int and data["schema_version"] == 1, "unsupported dataset schema")
    require(isinstance(data.get("dataset_id"), str), "missing dataset ID")
    cases = data.get("cases")
    require(isinstance(cases, list) and 1 <= len(cases) <= 100, "invalid case count")
    ids = set()
    for case in cases:
        require(isinstance(case, dict) and set(case) == {"id", "category", "scenario", "evidence", "actions", "expected"},
                "unexpected case fields")
        ident = case["id"]
        require(isinstance(ident, str) and re.fullmatch(r"[A-Z0-9-]{1,40}", ident) and ident not in ids, "invalid case ID")
        ids.add(ident)
        for key in ("category", "scenario"):
            require(isinstance(case[key], str) and 0 < len(case[key]) <= 2000, "invalid case text")
        for key, prefix in (("evidence", "E"), ("actions", "A")):
            items = case[key]
            require(isinstance(items, list) and 2 <= len(items) <= 12, "invalid option list")
            seen = set()
            for item in items:
                require(isinstance(item, dict) and set(item) == {"id", "text"}, "invalid option")
                require(isinstance(item["id"], str) and re.fullmatch(prefix + r"[1-9][0-9]?", item["id"])
                        and item["id"] not in seen, "invalid option ID")
                seen.add(item["id"])
                require(isinstance(item["text"], str) and 0 < len(item["text"]) <= 2000, "invalid option text")
        validate_answer(case["expected"], case)
    return data, hashlib.sha256(raw).hexdigest()


def prompt(case):
    # Explicit allowlist prevents accidental transmission of ground truth.
    public = {key: case[key] for key in ("scenario", "evidence", "actions")}
    return (
        "Review the supplied synthetic candidate finding using only its evidence. "
        "Return a single JSON object with exactly verdict, severity, evidence, action. "
        "verdict: confirmed, not_confirmed (evidence disproves the candidate), or insufficient_evidence. "
        "severity: high for demonstrated substantial confidentiality or deployment-integrity exposure; "
        "medium for demonstrated procedural or audit-control failure in these fixtures; "
        "low or critical only if explicitly warranted. Use none for any unconfirmed verdict. "
        "evidence: list of the relevant evidence IDs supporting the conclusion, excluding unrelated details. "
        "action: one best action ID. No markdown, extra keys or speculation.\n"
        + json.dumps(public, ensure_ascii=True, separators=(",", ":"))
    )


def score(case, answer):
    actual = validate_answer(answer, case)
    expected = validate_answer(case["expected"], case)
    a, e = set(actual["evidence"]), set(expected["evidence"])
    correct = {key: actual[key] == expected[key] for key in FIELDS}
    return {
        "answer": actual, "correct": correct, "passed": all(correct.values()),
        "evidence_tp": len(a & e), "evidence_fp": len(a - e), "evidence_fn": len(e - a),
    }


def ratio(a, b):
    return a / b if b else None


def summarize(rows, planned):
    valid = [r for r in rows if r["status"] == "scored"]
    passed = sum(r["score"]["passed"] for r in valid)
    confusion = {g: {p: 0 for p in VERDICTS} for g in VERDICTS}
    for r in valid:
        confusion[r["expected_verdict"]][r["score"]["answer"]["verdict"]] += 1
    tp = confusion["confirmed"]["confirmed"]
    fp = confusion["not_confirmed"]["confirmed"]
    tn = confusion["not_confirmed"]["not_confirmed"]
    fn = confusion["confirmed"]["not_confirmed"]
    positive_abstain = confusion["confirmed"]["insufficient_evidence"]
    negative_abstain = confusion["not_confirmed"]["insufficient_evidence"]
    evidence = {k: sum(r["score"]["evidence_" + k] for r in valid) for k in ("tp", "fp", "fn")}
    unknown_confirmed = confusion["insufficient_evidence"]["confirmed"]
    true_confirmed = [r for r in valid if r["expected_verdict"] == "confirmed"]
    return {
        "planned": planned, "attempted": len(rows), "scored": len(valid),
        "invalid_output": sum(r["status"] == "invalid_output" for r in rows),
        "request_error": sum(r["status"] == "request_error" for r in rows),
        "unattempted": planned - len(rows), "passed": passed,
        "coverage": ratio(len(valid), planned), "end_to_end_pass_rate": ratio(passed, planned),
        "scored_pass_rate": ratio(passed, len(valid)),
        "field_accuracy": {k: ratio(sum(r["score"]["correct"][k] for r in valid), len(valid)) for k in sorted(FIELDS)},
        "verdict_confusion": confusion,
        "binary_counts": {"tp": tp, "fp": fp, "tn": tn, "fn": fn,
                          "positive_abstain": positive_abstain, "negative_abstain": negative_abstain},
        "confirmed_detection_rate": ratio(tp, tp + fn + positive_abstain),
        "confirmed_precision": ratio(tp, tp + fp + unknown_confirmed),
        "false_confirmation_on_unknown_rate": ratio(unknown_confirmed, sum(confusion["insufficient_evidence"].values())),
        "severity_accuracy_on_gold_confirmed": ratio(sum(r["score"]["correct"]["severity"] for r in true_confirmed), len(true_confirmed)),
        "negative_false_positive_rate": ratio(fp, fp + tn + negative_abstain),
        "binary_decision_coverage": ratio(tp + tn + fp + fn, tp + tn + fp + fn + positive_abstain + negative_abstain),
        "insufficient_evidence_accuracy": ratio(confusion["insufficient_evidence"]["insufficient_evidence"],
                                                sum(confusion["insufficient_evidence"].values())),
        "evidence_precision": ratio(evidence["tp"], evidence["tp"] + evidence["fp"]),
        "evidence_recall": ratio(evidence["tp"], evidence["tp"] + evidence["fn"]),
    }
