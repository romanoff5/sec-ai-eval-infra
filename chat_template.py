#!/usr/bin/env python3
"""Make a model's own chat template accept what Claude clients send.

Claude Desktop sends an effort level with most requests and may return tool-search results. The
Qwen4 template stops with an error on both: on any effort while thinking is off, on the levels
"medium" and "max", and on tool_reference items. This reads the template from the verified GGUF file
and writes an adjusted copy for llama-server --chat-template-file. A template without these exact
rules is left alone. The model file is never changed.
"""
import argparse
import json
import struct
import sys
from pathlib import Path

from model_manager import read_json, require
from model_store import files

KEY = "tokenizer.chat_template"
MAX_TEXT = 4 * 1024 ** 2
FIXED = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}
STRING, ARRAY = 8, 9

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


def read_template(path):
    """The chat template in a GGUF header, or None. Reads metadata only, never tensors."""
    with path.open("rb") as f:
        def take(count):
            data = f.read(count)
            require(len(data) == count, "Truncated GGUF header")
            return data

        def number(code):
            return struct.unpack("<" + code, take(struct.calcsize("<" + code)))[0]

        def text(wanted):
            length = number("Q")
            require(length <= MAX_TEXT, "Oversized string in the GGUF header")
            data = take(length)
            return data.decode("utf-8") if wanted else None

        def skip(kind):
            if kind == STRING:
                text(False)
            elif kind == ARRAY:
                inner, count = number("I"), number("Q")
                require(inner in FIXED or inner == STRING, "Unsupported GGUF array type")
                if inner == STRING:
                    for _ in range(count):
                        text(False)
                else:
                    f.seek(count * struct.calcsize("<" + FIXED[inner]), 1)
            else:
                require(kind in FIXED, "Unsupported GGUF value type")
                take(struct.calcsize("<" + FIXED[kind]))

        require(take(4) == b"GGUF" and number("I") in (2, 3), "Not a supported GGUF file")
        number("Q")
        for _ in range(number("Q")):
            key, kind = text(True), number("I")
            if key == KEY:
                require(kind == STRING, "The chat template is not text")
                return text(True)
            skip(kind)
    return None


def adjust(template):
    """The adjusted template, or None when it has none of the known rules."""
    result = template
    if EFFORT_RULE in template:
        result = EFFORT_FIX + result
    if template.count(CONTENT_RULE) == 1 and "'tool_reference'" not in template:
        result = result.replace(CONTENT_RULE, CONTENT_FIX + CONTENT_RULE)
    return None if result == template else result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True, help="Model folder")
    parser.add_argument("--out", type=Path, required=True, help="Where to write the adjusted template")
    args = parser.parse_args(argv)
    try:
        template = read_template(args.cache / files(read_json(args.profile))[0]["name"])
        adjusted = adjust(template) if template else None
        if adjusted:
            args.out.write_text(adjusted, encoding="utf-8", newline="")
        print(json.dumps({"template": str(args.out) if adjusted else None}))
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, struct.error) as exc:
        print(f"Chat template failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
