"""Anthropic-compatible response contracts for the local model."""
import json
import ntpath
import re
from local_api import require

STOP_REASONS = {"end_turn", "max_tokens", "stop_sequence", "tool_use"}


def identity(api, sha, context, prefix="local"):
    """prefix: "local" is the AWS deployment, "workstation" is llm_local.py. Never interchangeable."""
    require(prefix in ("local", "workstation"), "invalid runtime mode")
    require(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{64}", sha), "invalid expected artifact hash")
    require(type(context) is int and 2048 <= context <= 262144, "invalid expected context")
    alias = f"{prefix}-{sha}-c{context}"
    health = api.get("/health")
    require(isinstance(health, dict) and health.get("status") == "ok", "inference not ready")
    models = api.get("/v1/models")
    require(isinstance(models, dict) and isinstance(models.get("data"), list), "invalid model list")
    ids = [m.get("id") for m in models["data"] if isinstance(m, dict)]
    require(ids == [alias] and len(models["data"]) == 1, "unexpected model list or alias")
    props = api.get("/props")
    require(isinstance(props, dict), "invalid server properties")
    # A split model is loaded from its first part; the prefix is still the full artifact identity.
    path = props.get("model_path")
    if prefix == "workstation" and isinstance(path, str):
        path = "/models/" + ntpath.basename(path)  # Any local folder; the name carries the identity.
    require(isinstance(path, str) and re.fullmatch(rf"/models/{sha}(-00001-of-000(0[2-9]|1[0-6]))?[.]gguf", path),
            "unexpected model path")
    require(props.get("total_slots") == 1, "unexpected slot count")
    settings = props.get("default_generation_settings")
    require(isinstance(settings, dict) and settings.get("n_ctx") == context, "runtime context mismatch")
    return alias


def token_count(value):
    require(isinstance(value, dict) and type(value.get("input_tokens")) is int and value["input_tokens"] > 0,
            "invalid input token count")
    return value["input_tokens"]


def usage(value, fields=("input_tokens", "output_tokens")):
    require(isinstance(value, dict), "missing token usage")
    for field in fields:
        require(type(value.get(field)) is int and value[field] >= 0, "invalid token usage")


def message(value, alias):
    require(isinstance(value, dict) and value.get("type") == "message" and value.get("role") == "assistant", "invalid message envelope")
    require(isinstance(value.get("id"), str) and value["id"], "missing message ID")
    require(value.get("model") == alias, "response model mismatch")
    require(value.get("stop_reason") in STOP_REASONS, "invalid stop reason")
    usage(value.get("usage"))
    blocks = value.get("content")
    require(isinstance(blocks, list) and bool(blocks), "empty content blocks")
    ids = set()
    for block in blocks:
        require(isinstance(block, dict), "invalid content block")
        kind = block.get("type")
        if kind == "text":
            require(isinstance(block.get("text"), str), "invalid text block")
        elif kind == "tool_use":
            ident = block.get("id")
            require(isinstance(ident, str) and bool(ident) and ident not in ids, "invalid or duplicate tool ID")
            require(isinstance(block.get("name"), str) and isinstance(block.get("input"), dict), "invalid tool invocation")
            ids.add(ident)
        elif kind == "thinking":
            require(isinstance(block.get("thinking"), str), "invalid thinking block")
        elif kind == "redacted_thinking":
            require(isinstance(block.get("data"), str), "invalid redacted thinking block")
        else:
            require(False, "unsupported content block type")
    require(bool(ids) == (value["stop_reason"] == "tool_use"), "tool stop reason inconsistent")
    return value


def text_content(value):
    return "".join(b["text"] for b in value["content"] if b["type"] == "text")


def tools_content(value):
    return [b for b in value["content"] if b["type"] == "tool_use"]


def streamed_message(events, alias, overlapping=False):
    """Assemble SSE text and input_json_delta; enforce ordering and complete blocks.

    overlapping accepts a block that starts before the previous one stops. llama-server does that
    when text comes before a tool call. Only the evaluation, which scores the model, allows it.
    """
    require(isinstance(events, list), "invalid SSE event list")
    envelope, stop, ended = None, False, False
    blocks, opened, closed, partial = {}, set(), set(), {}
    for event in events:
        require(isinstance(event, dict) and not ended, "event after message_stop")
        kind = event.get("type")
        if kind == "ping":
            continue
        if kind == "message_start":
            require(envelope is None, "duplicate message_start")
            start = event.get("message")
            require(isinstance(start, dict) and start.get("content") == [], "invalid message_start")
            envelope = dict(start)
            continue
        require(envelope is not None, "event before message_start")
        if kind == "content_block_start":
            i, block = event.get("index"), event.get("content_block")
            require(not stop and type(i) is int and i == len(blocks) and (overlapping or not opened) and isinstance(block, dict), "invalid block start")
            blocks[i] = dict(block)
            opened.add(i)
            partial[i] = []
        elif kind == "content_block_delta":
            i, delta = event.get("index"), event.get("delta")
            require(type(i) is int and i in opened and isinstance(delta, dict), "delta for closed or unknown block")
            block = blocks[i]
            dt, bt = delta.get("type"), block.get("type")
            if dt == "input_json_delta" and bt == "tool_use":
                require(isinstance(delta.get("partial_json"), str), "invalid tool JSON delta")
                partial[i].append(delta["partial_json"])
            elif (dt, bt) in (("text_delta", "text"), ("thinking_delta", "thinking"), ("signature_delta", "thinking")):
                key = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature"}[dt]
                require(isinstance(delta.get(key), str) and isinstance(block.get(key, ""), str), "invalid text delta")
                block[key] = block.get(key, "") + delta[key]
            else:
                require(False, "unsupported SSE delta")
        elif kind == "content_block_stop":
            i = event.get("index")
            require(type(i) is int and i in opened, "stop for unopened block")
            if blocks[i].get("type") == "tool_use" and partial[i]:
                try:
                    blocks[i]["input"] = json.loads("".join(partial[i]))
                except ValueError:
                    require(False, "malformed streamed tool input")
            opened.remove(i)
            closed.add(i)
        elif kind == "message_delta":
            require(not opened and blocks and not stop, "invalid message_delta ordering")
            delta = event.get("delta")
            require(isinstance(delta, dict), "invalid message delta")
            usage(event.get("usage"), ("output_tokens",))
            usage(envelope.get("usage"), ("input_tokens",))
            envelope["stop_reason"] = delta.get("stop_reason")
            envelope["usage"] = dict(envelope["usage"], **event["usage"])
            stop = True
        elif kind == "message_stop":
            require(stop and not opened and len(closed) == len(blocks), "premature message_stop")
            ended = True
        else:
            require(False, "unknown or error SSE event")
    require(ended and envelope is not None, "incomplete SSE message")
    envelope["content"] = [blocks[i] for i in sorted(blocks)]
    return message(envelope, alias)
