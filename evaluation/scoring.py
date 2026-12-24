"""Deterministic scoring for closed-set synthetic benchmarks: finding review and tool selection."""
import hashlib
import json
import re
from pathlib import Path

DATASET = Path(__file__).resolve().parent / "datasets" / "security-review-v1.json"
VERDICTS = ("confirmed", "not_confirmed", "insufficient_evidence")
SEVERITIES = ("none", "low", "medium", "high", "critical")
FIELDS = {"verdict", "severity", "evidence", "action"}
# Every dataset that journals may refer to. A published dataset is never edited; add a new file and entry.
INDEX = DATASET.parent / "index.json"
SCORINGS = (1, 2)  # 1: finding review. 2: also background logs and tool selection.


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


def validate_tool_case(case):
    require(set(case) == {"id", "category", "task", "tools", "expected"}, "unexpected case fields")
    require(isinstance(case["task"], str) and 0 < len(case["task"]) <= 2000, "invalid case text")
    names = [t["name"] for t in case["tools"]]
    require(2 <= len(names) <= 12 and len(set(names)) == len(names)
            and all(re.fullmatch(r"[a-z_]{1,40}", n) and n not in ("none", "unknown") for n in names), "invalid tool list")
    expected = case["expected"]
    require(isinstance(expected, dict) and set(expected) == {"tool", "input"} and isinstance(expected["input"], dict), "invalid expected tool")
    require(expected["tool"] in names or (expected["tool"] is None and not expected["input"]), "invalid expected tool")


def validate_background(value):
    require(isinstance(value, dict) and set(value) == {"lines", "facts"} and type(value["lines"]) is int
            and 1 <= value["lines"] <= 20000 and isinstance(value["facts"], list), "invalid background")
    for fact in value["facts"]:
        require(set(fact) == {"line", "text"} and 0 <= fact["line"] < value["lines"] and 0 < len(fact["text"]) <= 500, "invalid background fact")


def load_dataset(path=DATASET):
    # The hash does not depend on the line endings of the checkout.
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    data = strict_json(raw.decode("utf-8"))
    require(isinstance(data, dict) and type(data.get("schema_version")) is int and data["schema_version"] in (1, 2), "unsupported dataset schema")
    require(isinstance(data.get("dataset_id"), str), "missing dataset ID")
    cases = data.get("cases")
    require(isinstance(cases, list) and 1 <= len(cases) <= 100, "invalid case count")
    ids = set()
    for case in cases:
        require(isinstance(case, dict), "unexpected case fields")
        ident = case.get("id")
        require(isinstance(ident, str) and re.fullmatch(r"[A-Z0-9-]{1,40}", ident) and ident not in ids, "invalid case ID")
        ids.add(ident)
        if data["schema_version"] == 2 and "tools" in case:
            validate_tool_case(case)
            continue
        optional = {"background"} & set(case) if data["schema_version"] == 2 else set()
        require(set(case) - optional == {"id", "category", "scenario", "evidence", "actions", "expected"}, "unexpected case fields")
        if optional:
            validate_background(case["background"])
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


def datasets():
    entries = strict_json(INDEX.read_text(encoding="utf-8"))
    require(all(e["scoring"] in SCORINGS for e in entries), "unsupported scoring version")
    return entries


def dataset(value):
    """(data, hash) of a registered dataset, by ID or by hash. Older journals made on Windows carry
    the hash of the file with CRLF line endings; it names the same content."""
    for entry in datasets():
        if value in (entry["dataset_id"], entry["sha256"], entry.get("crlf_sha256")):
            data, digest = load_dataset(INDEX.parent / entry["file"])
            require(digest == entry["sha256"] and data["dataset_id"] == entry["dataset_id"], "a published dataset was changed")
            return data, digest
    raise ValueError("dataset not supported by this importer")


def background(value):
    """A long synthetic log for one day, always the same, with the facts at their lines."""
    facts = {f["line"]: f["text"] for f in value["facts"]}
    lines = []
    for n in range(value["lines"]):
        second = n * 86400 // value["lines"]
        text = facts.get(n, f"worker-{n % 17:02d} job={100000 + n * 7919 % 90000} finished status=ok duration_ms={40 + n * 31 % 900}")
        lines.append(f"{second // 3600:02d}:{second // 60 % 60:02d}:{second % 60:02d} {text}")
    return "\n".join(lines)


def prompt(case):
    if "tools" in case:
        return case["task"]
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
        + ("\nBackground log:\n" + background(case["background"]) if "background" in case else "")
    )


def input_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def tool_answer(case, calls):
    """What a journal keeps of a tool request: an offered name and a hash, never the model's own text."""
    require(len(calls) <= 1, "more than one tool call")
    if not calls:
        return {"tool": "none", "input_sha256": input_hash({})}
    offered = calls[0]["name"] in {t["name"] for t in case["tools"]}
    return {"tool": calls[0]["name"] if offered else "unknown", "input_sha256": input_hash(calls[0]["input"])}


def score_tool(case, answer):
    require(isinstance(answer, dict) and set(answer) == {"tool", "input_sha256"}, "unexpected answer fields")
    require(answer["tool"] in {t["name"] for t in case["tools"]} | {"none", "unknown"}, "unknown tool name")
    require(isinstance(answer["input_sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", answer["input_sha256"]), "invalid input hash")
    expected = case["expected"]
    correct = {"tool": answer["tool"] == (expected["tool"] or "none"), "input": answer["input_sha256"] == input_hash(expected["input"])}
    return {"answer": dict(answer), "correct": correct, "passed": all(correct.values())}


def score(case, answer):
    if "tools" in case:
        return score_tool(case, answer)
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
    scored = [r for r in rows if r["status"] == "scored"]
    passed = sum(r["score"]["passed"] for r in scored)
    # Tool selection has no verdict, so it counts for the pass rates only and has its own accuracy.
    tools = [r for r in scored if "tool" in r["score"]["answer"]]
    valid = [r for r in scored if "tool" not in r["score"]["answer"]]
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
        "planned": planned, "attempted": len(rows), "scored": len(scored),
        "invalid_output": sum(r["status"] == "invalid_output" for r in rows),
        "request_error": sum(r["status"] == "request_error" for r in rows),
        "unattempted": planned - len(rows), "passed": passed,
        "coverage": ratio(len(scored), planned), "end_to_end_pass_rate": ratio(passed, planned),
        "scored_pass_rate": ratio(passed, len(scored)),
        **({"tool_selection": {"scored": len(tools), **{k: ratio(sum(r["score"]["correct"][k] for r in tools), len(tools))
                                                        for k in ("tool", "input")}}} if tools else {}),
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
