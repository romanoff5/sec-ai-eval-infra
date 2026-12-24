#!/usr/bin/env python3
"""Evaluate synthetic security-review quality using an existing local model."""
import argparse
import datetime
import json
import math
import os
import platform
import re
import sys
import uuid
from pathlib import Path

from evaluation.runner import build_plan, code_fingerprint, run
from evaluation.scoring import dataset, datasets
from local_api import LocalAPI

ROOT = Path(__file__).resolve().parent


def bounded_int(low, high):
    def parse(value):
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError("expected integer") from None
        if not low <= n <= high:
            raise argparse.ArgumentTypeError(f"expected {low}..{high}")
        return n
    return parse


def hourly_rate(value):
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected hourly USD amount") from None
    if not math.isfinite(n) or not 0 <= n <= 200:
        raise argparse.ArgumentTypeError("expected finite USD rate 0..200")
    return n


def local_server(args):
    """Fill in the declared values from the server that llm_local.py started; returns a memory probe."""
    import llm_local  # Only here: AWS runs need none of it.
    import local_process
    s = llm_local.running_server(llm_local.Config(args.config))
    args.sha256, args.context, args.port = s["sha256"], s["context"], s["port"]
    args.runtime_image, args.instance_type, args.gpu_layers = s["build"], "workstation", str(s.get("gpu_layers", "auto"))

    def memory():
        gpu, resident = llm_local.gpu_used_mib(), local_process.resident_mib(s["process_id"])
        return {k: v for k, v in (("gpu_all_programs", gpu), ("server_resident", resident)) if v is not None}
    return memory


def report_path(path):
    resolved = path.resolve()
    try:
        resolved.relative_to(ROOT / "private")
    except ValueError:
        raise ValueError("report must be inside ignored private/ directory") from None
    if resolved.suffix.lower() != ".jsonl":
        raise ValueError("report extension must be .jsonl")
    return resolved


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for command in ("plan", "run"):
        sp = sub.add_parser(command)
        sp.add_argument("--seed", type=bounded_int(0, 2147483647), default=42)
        sp.add_argument("--repeats", type=bounded_int(1, 5), default=1)
        sp.add_argument("--limit", type=bounded_int(1, 100))
        sp.add_argument("--category")
        sp.add_argument("--dataset", choices=[d["dataset_id"] for d in datasets()], default=datasets()[0]["dataset_id"])
        if command == "run":
            sp.add_argument("--approved-live", action="store_true", required=True)
            sp.add_argument("--local", action="store_true", help="Use the model that llm_local.py runs on this PC; takes the five values below from it")
            sp.add_argument("--config", type=Path, default=Path.home() / ".sec-ai-eval" / "local.config.json", help="--local: private configuration")
            sp.add_argument("--sha256")
            sp.add_argument("--context", type=bounded_int(2048, 262144))
            sp.add_argument("--runtime-image", help="Declared pinned runtime image from approved configuration")
            sp.add_argument("--instance-type", help="Declared EC2 instance type")
            sp.add_argument("--gpu-layers", help="Declared offload configuration")
            sp.add_argument("--no-stream", action="store_true", help="Do not stream replies; the time to the first token is then not measured")
            sp.add_argument("--max-tokens", type=bounded_int(64, 1024), default=384)
            sp.add_argument("--timeout", type=bounded_int(1, 600), default=120)
            sp.add_argument("--port", type=bounded_int(1024, 65535), help="Local loopback tunnel port (default 8080)")
            sp.add_argument("--max-seconds", type=bounded_int(1, 7200), default=900)
            sp.add_argument("--hourly-usd", type=hourly_rate)
            sp.add_argument("--report", type=Path, required=True)
    args = p.parse_args(argv)
    memory = None
    if args.command == "run":
        declared = ("sha256", "context", "runtime_image", "instance_type", "gpu_layers")
        given = [f"--{n.replace('_', '-')}" for n in declared if getattr(args, n) is not None]
        if args.local:
            if given or args.port:
                p.error(f"--local reads these values from the running server: {', '.join(given) or '--port'}")
            try:
                memory = local_server(args)
            except (OSError, ValueError, KeyError) as exc:
                print(f"Evaluation failed: {exc}", file=sys.stderr)
                return 1
        elif len(given) < len(declared):
            p.error("run needs --local, or all of --sha256, --context, --runtime-image, --instance-type and --gpu-layers")
        args.port = args.port or 8080
    try:
        data, dataset_hash = dataset(args.dataset)
        plan = build_plan(data, args.seed, args.repeats, args.limit, args.category)
        selection = [{"iteration": i, "case_id": c["id"]} for i, c in plan]
        if args.command == "plan":
            print(json.dumps({"dataset_id": data["dataset_id"], "dataset_sha256": dataset_hash,
                              "planned": len(plan), "selection": selection}, indent=2))
            return 0
        if not re.fullmatch(r"[a-f0-9]{64}", args.sha256):
            raise ValueError("invalid lowercase SHA256")
        if not args.local and not re.fullmatch(r"ghcr[.]io/ggml-org/llama[.]cpp@sha256:[a-f0-9]{64}", args.runtime_image):
            raise ValueError("runtime image must be pinned by digest")
        if not args.local and not re.fullmatch(r"[a-z0-9]+[.][a-z0-9]+", args.instance_type):
            raise ValueError("invalid declared instance type")
        if not re.fullmatch(r"auto|all|[0-9]+", args.gpu_layers):
            raise ValueError("invalid declared GPU offload")
        path = report_path(args.report)
        header = {
            "type": "header", "schema_version": 2, "run_id": str(uuid.uuid4()),
            "mode": "workstation" if args.local else "aws", "stream": not args.no_stream,
            "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "dataset_id": data["dataset_id"], "dataset_sha256": dataset_hash,
            "code_sha256": code_fingerprint(), "python_version": platform.python_version(),
            "artifact_sha256": args.sha256, "context": args.context,
            "runtime_image_declared": args.runtime_image, "instance_type_declared": args.instance_type,
            "gpu_layers_declared": args.gpu_layers, "seed": args.seed, "temperature": 0,
            "repeats": args.repeats, "max_tokens": args.max_tokens, "timeout_seconds": args.timeout,
            "soft_time_budget_seconds": args.max_seconds, "hourly_usd_declared": args.hourly_usd,
            "planned": len(plan), "selection": selection,
        }
        # Exclusive new file. Flush each complete record to preserve interrupted runs.
        with path.open("x", encoding="utf-8", newline="\n") as out:
            def emit(record):
                out.write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
                out.flush()
                os.fsync(out.fileno())
            emit(header)
            summary = run(LocalAPI(args.timeout, args.port), plan, args.sha256, args.context,
                          args.max_tokens, args.max_seconds, emit, args.hourly_usd,
                          "workstation" if args.local else "local", not args.no_stream, memory)
        print(json.dumps(summary, indent=2, allow_nan=False))
        return 0 if summary["status"] == "complete" and summary["metrics"]["scored"] == len(plan) else 2
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # Never print raw model content or credentials.
        print("Evaluation failed: " + type(exc).__name__ + ". Check configuration and private report path.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
