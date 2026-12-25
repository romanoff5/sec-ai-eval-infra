#!/usr/bin/env python3
"""Make a model's own chat template accept what Claude clients send.

Claude clients send an effort level with most requests and may return tool-search results. The Qwen4
template stops with an error on both: on any effort while thinking is off, on the levels "medium"
and "max", and on tool_reference items. llama-server itself puts text that follows a tool result
before that result. This reads the template from the GGUF file and writes an adjusted copy for
llama-server --chat-template-file. The model file is never changed.

llm_local.py imports this file. The AWS guest gets a copy inside its user data, which is limited to
16 KiB, so keep it small and free of imports from this repository.
"""
import mmap
import struct
import sys

KEY = b"tokenizer.chat_template"
EFFORT_RULE = "raise_exception('Conflicting thinking settings: enable_thinking=false"
EFFORT_FIX = """{%- if enable_thinking is defined and enable_thinking is false -%}
    {%- set reasoning_effort = none -%}
{%- elif reasoning_effort is defined and reasoning_effort == 'medium' -%}
    {%- set reasoning_effort = 'high' -%}
{%- elif reasoning_effort is defined and reasoning_effort == 'max' -%}
    {%- set reasoning_effort = 'xhigh' -%}
{%- endif -%}
"""
CONTENT_RULE = """            {%- else -%}
                {{- raise_exception('Unexpected content part type '"""
CONTENT_FIX = """            {%- elif item.get('type') == 'tool_reference' -%}
                {{- 'Tool available: ' ~ item.get('tool_name', '') ~ '\\n' -}}
"""
# Claude clients send tool results and then text in one message; llama-server (b13681) passes the text on
# first. The model then answers the result and misses the text: 4 of 5 requests to summarize a long
# conversation got a tool call instead (live, 2026-12-25). Only that defect puts a user message between a
# tool call and its result, so other conversations keep their order.
ORDER_FIX = """{%- set fix = namespace(out=[], held=[], called=false) -%}
{%- for m in messages -%}
    {%- if m.role == 'user' and fix.called -%}
        {%- set fix.held = [m] -%}
        {%- set fix.called = false -%}
    {%- elif m.role == 'tool' -%}
        {%- set fix.out = fix.out + [m] -%}
    {%- else -%}
        {%- set fix.out = fix.out + fix.held + [m] -%}
        {%- set fix.held = [] -%}
        {%- set fix.called = m.role == 'assistant' and m.tool_calls is defined and m.tool_calls -%}
    {%- endif -%}
{%- endfor -%}
{%- set messages = fix.out + fix.held -%}
"""


def read_template(path):
    """The chat template in the GGUF metadata, or None. Metadata comes before the tensors."""
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if data[:4] != b"GGUF":
            raise ValueError("not a GGUF file")
        # A metadata entry is: key length, key, type 8 (string), value length, value.
        entry = struct.pack("<Q", len(KEY)) + KEY + struct.pack("<I", 8)
        start = data.find(entry, 0, 256 * 1024 ** 2)
        if start < 0:
            return None
        start += len(entry)
        size = struct.unpack("<Q", data[start:start + 8])[0]
        text = data[start + 8:start + 8 + size] if size <= 4 * 1024 ** 2 else b""
        if len(text) != size:
            raise ValueError("damaged chat template")
        return text.decode("utf-8")


def adjust(template):
    """The adjusted template, or None when it has none of the known rules."""
    result = template
    if EFFORT_RULE in template:
        result = EFFORT_FIX + result
    if template.count(CONTENT_RULE) == 1 and "'tool_reference'" not in template:
        result = result.replace(CONTENT_RULE, CONTENT_FIX + CONTENT_RULE)
    if "tool_calls" in template and "messages" in template:
        result = ORDER_FIX + result
    return None if result == template else result


def write(model, out):
    """Write the adjusted template and return True, or return False when none is needed."""
    template = read_template(model)
    adjusted = adjust(template) if template else None
    if adjusted:
        with open(out, "w", encoding="utf-8", newline="") as f:
            f.write(adjusted)
    return bool(adjusted)


if __name__ == "__main__":
    write(*sys.argv[1:])
