#!/usr/bin/env python3
"""Synthetic compatibility checks against an already-running local SSM tunnel."""
import argparse
import json
import sys
import time
from pathlib import Path

from api_contract import identity, message, streamed_message, text_content, token_count, tools_content
from local_api import ContractError, LocalAPI, require


def user(text):
    return [{"role": "user", "content": text}]


def body(alias, text, max_tokens=256, **kwargs):
    return dict(model=alias, max_tokens=max_tokens, temperature=0, messages=user(text), **kwargs)


def tool(name):
    return {"name": name, "description": "Return the synthetic marker. No external actions.",
            "input_schema": {"type": "object", "properties": {"value": {"type": "string"}},
                             "required": ["value"], "additionalProperties": False}}


def check_count(api, alias):
    short = token_count(api.post("/v1/messages/count_tokens", {"model": alias, "messages": user("alpha")}))
    long = token_count(api.post("/v1/messages/count_tokens", {"model": alias, "messages": user("alpha beta gamma " * 64)}))
    require(long > short, "token counts do not increase with longer input")


def check_text(api, alias, stream=False):
    request = body(alias, "Return exactly the word READY, without explanation.", stream=stream)
    raw = api.post("/v1/messages", request, stream=stream)
    result = streamed_message(raw, alias) if stream else message(raw, alias)
    require(result["stop_reason"] == "end_turn" and text_content(result).strip() == "READY", "synthetic text response mismatch")


def check_tool(api, alias, stream=False):
    marker = "SYNTHETIC_27"
    request = body(alias, f"Call echo_marker with value {marker}. Do not answer directly.",
                   max_tokens=512, tools=[tool("echo_marker")], tool_choice={"type": "tool", "name": "echo_marker"}, stream=stream)
    raw = api.post("/v1/messages", request, stream=stream)
    result = streamed_message(raw, alias) if stream else message(raw, alias)
    calls = tools_content(result)
    require(len(calls) == 1 and calls[0]["name"] == "echo_marker" and calls[0]["input"] == {"value": marker},
            "single tool call mismatch")
    # No execution of returned tool names or arguments. Fixture-only result.
    receipt = "FIXTURE_RESULT_731"
    followup = body(alias, "", max_tokens=512, tools=[tool("echo_marker")])
    followup["messages"] = request["messages"] + [
        {"role": "assistant", "content": result["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": calls[0]["id"], "content": receipt},
                                     {"type": "text", "text": "Do not call a tool. Answer with exactly the text of the tool result and nothing else."}]}
    ]
    reply = message(api.post("/v1/messages", followup), alias)
    require(reply["stop_reason"] == "end_turn" and text_content(reply).strip() == receipt, "tool result roundtrip mismatch")


def check_multiple(api, alias):
    request = body(alias, "In the same response call left_marker with value LEFT and right_marker with value RIGHT. Do not write an answer.",
                   max_tokens=512, tools=[tool("left_marker"), tool("right_marker")], tool_choice={"type": "any"})
    result = message(api.post("/v1/messages", request), alias)
    calls = tools_content(result)
    if len(calls) == 1:
        # Some models call one tool at a time (Qwen4 Cyber Q4_K_M, live 2026-12-24). That is valid:
        # return a fixture result and expect the other call next. Nothing is executed.
        followup = dict(request, messages=request["messages"] + [
            {"role": "assistant", "content": result["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": calls[0]["id"], "content": "ok"}]}])
        del followup["tool_choice"]
        calls = calls + tools_content(message(api.post("/v1/messages", followup), alias))
    # Exactly two in total: llama.cpp b12855 returned every call twice.
    require(len(calls) == 2, "expected each of the two tools to be called exactly once")
    actual = {c["name"]: c["input"] for c in calls}
    require(actual == {"left_marker": {"value": "LEFT"}, "right_marker": {"value": "RIGHT"}}, "multiple tool call mismatch")


def check_overflow(api, alias, context):
    # Explicit, potentially expensive probe; never part of launcher or offline CI.
    n = 2048
    while n <= 131072:
        text = " alpha beta gamma delta" * n
        if len(text.encode("utf-8")) > 1024 * 1024:
            break
        request = {"model": alias, "messages": user(text)}
        count = token_count(api.post("/v1/messages/count_tokens", request))
        if count > context:
            request["max_tokens"] = 1
            status, error = api.request("/v1/messages", request, allowed=(200, 400, 413, 422))
            require(status != 200, "oversized prompt accepted or truncated without explicit rejection")
            require(isinstance(error, dict) and isinstance(error.get("error"), dict), "missing structured overflow error")
            reason = error["error"].get("message", "")
            require(isinstance(reason, str) and any(x in reason.lower() for x in ("context", "token", "too long", "too large")), "rejection reason not clearly related to context")
            return
        n *= 2
    raise ContractError("could not construct over-context probe within local size budget")


def run(api, sha, context, identity_only=False, overflow=False, prefix="local"):
    report = {"schema_version": 1, "scope": "synthetic-local-api", "checks": []}

    def check(name, fn):
        start = time.monotonic()
        try:
            result = fn()
            status, detail = "PASS", ""
        except ContractError as exc:
            result, status, detail = None, "FAIL", str(exc)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            result, status, detail = None, "FAIL", "invalid contract structure: " + type(exc).__name__
        report["checks"].append({"name": name, "status": status, "detail": detail,
                                 "elapsed_seconds": round(time.monotonic() - start, 3)})
        return result

    alias = check("runtime_identity", lambda: identity(api, sha, context, prefix))
    if alias is None:
        report["status"] = "FAIL"
        return report
    if not identity_only:
        for name, fn in [
            ("token_counting", lambda: check_count(api, alias)),
            ("messages", lambda: check_text(api, alias)),
            ("streaming", lambda: check_text(api, alias, True)),
            ("tool_roundtrip", lambda: check_tool(api, alias)),
            ("streamed_tool_roundtrip", lambda: check_tool(api, alias, True)),
            ("multiple_tools", lambda: check_multiple(api, alias)),
        ]:
            # Stop immediately on failure to avoid spending more compute.
            check(name, fn)
            if report["checks"][-1]["status"] == "FAIL":
                break
        else:
            if overflow:
                check("context_overflow", lambda: check_overflow(api, alias, context))
    report["status"] = "PASS" if all(c["status"] == "PASS" for c in report["checks"]) else "FAIL"
    report["coverage"] = "identity-only" if identity_only else ("api-plus-overflow" if overflow else "api")
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sha256", required=True)
    p.add_argument("--context", required=True, type=int)
    p.add_argument("--timeout", type=int, default=120, help="Per-request timeout seconds")
    p.add_argument("--port", type=int, default=8080, help="Local loopback tunnel port")
    p.add_argument("--alias-prefix", choices=("local", "workstation"), default="local", help="Expected runtime mode")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--identity-only", action="store_true")
    modes.add_argument("--overflow", action="store_true", help="Explicit additional large synthetic prompt probe")
    p.add_argument("--report", type=Path, help="Optional new JSON file; never overwritten")
    args = p.parse_args(argv)
    try:
        # Reserve the report path before making requests; do not overwrite evidence.
        if args.report:
            with args.report.open("x", encoding="utf-8") as f:
                report = run(LocalAPI(args.timeout, args.port), args.sha256, args.context, args.identity_only, args.overflow, args.alias_prefix)
                json.dump(report, f, indent=2)
                f.write("\n")
        else:
            report = run(LocalAPI(args.timeout, args.port), args.sha256, args.context, args.identity_only, args.overflow, args.alias_prefix)
        print(json.dumps(report, indent=2))
        return 0 if report["status"] == "PASS" else 1
    except (OSError, ContractError) as exc:
        print("Compatibility runner failed: " + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
