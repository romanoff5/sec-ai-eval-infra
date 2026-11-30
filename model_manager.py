#!/usr/bin/env python3
"""Offline model selection and conservative resource estimates. Never calls AWS."""
import argparse
import json
import re
import sys
from pathlib import Path

MIB = 1024 ** 2
GIB = 1024 ** 3
REGISTRY = Path(__file__).resolve().parent / "models" / "registry.json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(obj, key, low, high):
    value = obj.get(key)
    require(type(value) is int and low <= value <= high, f"Invalid {key}: expected integer {low}..{high}")
    return value


def match(obj, key, pattern):
    value = obj.get(key)
    require(isinstance(value, str) and re.fullmatch(pattern, value) is not None, f"Invalid {key}")
    return value


def validate(m):
    require(isinstance(m, dict) and type(m.get("schema_version")) is int and m["schema_version"] == 1, "Unsupported manifest schema")
    match(m, "model_id", r"[a-z0-9][a-z0-9._-]{0,79}")
    match(m, "quantization", r"[A-Z0-9_]{2,20}")
    repo = match(m, "repo", r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
    require(all(x not in (".", "..") for x in repo.split("/")), "Invalid repository path")
    match(m, "revision", r"[a-fA-F0-9]{40}")
    require(len(repo) <= 240, "Repository path exceeds supported URL budget")
    match(m, "sha256", r"[a-fA-F0-9]{64}")
    match(m, "filename", r"[A-Za-z0-9][A-Za-z0-9._-]{1,149}[.]gguf")
    require(not re.search(r"-\d{5}-of-\d{5}[.]gguf$", m["filename"]), "Split GGUF unsupported")
    match(m, "image", r"ghcr[.]io/ggml-org/llama[.]cpp@sha256:[a-f0-9]{64}")
    integer(m, "size_bytes", 1, 1024 * GIB)
    integer(m, "max_context", 2048, 262144)
    for key in ("license", "metadata_source"):
        value = m.get(key)
        require(isinstance(value, str) and bool(value.strip()) and "REPLACE" not in value, f"Verified {key} required")
    kv = m.get("kv")
    require(isinstance(kv, dict), "KV metadata required")
    if kv.get("kind") == "dense-gqa":
        integer(kv, "layers", 1, 512)
        integer(kv, "kv_heads", 1, 256)
        integer(kv, "head_dim_k", 1, 2048)
        integer(kv, "head_dim_v", 1, 2048)
    elif kv.get("kind") == "manual":
        integer(kv, "bytes_per_token", 1, 1 << 30)
        integer(kv, "fixed_bytes", 0, 1024 * GIB)
    else:
        raise ValueError("Unsupported KV layout; provide conservative manual bytes for hybrid/MLA")
    return m


def ceildiv(n, d):
    return (n + d - 1) // d


def kv_bytes(m, context):
    kv = m["kv"]
    if kv["kind"] == "manual":
        return kv["bytes_per_token"] * context + kv["fixed_bytes"]
    # q8_0 stores 34 bytes per 32 values. Round each K/V head up to a block.
    k = ceildiv(kv["head_dim_k"], 32) * 34
    v = ceildiv(kv["head_dim_v"], 32) * 34
    return kv["layers"] * kv["kv_heads"] * (k + v) * context


def estimate(m, profile, ram_mib, vram_mib, disk_gib, gpu_count=1):
    validate(m)
    require(type(gpu_count) is int and gpu_count == 1, "Only single GPU sizing is supported")
    for value, label in ((ram_mib, "RAM"), (vram_mib, "VRAM"), (disk_gib, "disk")):
        require(type(value) is int and value > 0, f"Invalid {label}")
    require(profile["quantization"] == m["quantization"], "Manifest quantization does not match profile")
    context = profile["context_size"]
    require(type(context) is int and 2048 <= context <= m["max_context"], "Context exceeds declared model limit")
    weights = m["size_bytes"]
    kv = kv_bytes(m, context)
    # Conservative planning heuristic, not a measured runtime requirement.
    overhead = max(2 * GIB, ceildiv(weights + kv, 10))
    full_gpu = ceildiv(weights + kv + overhead, MIB)
    disk = ceildiv(weights + 4 * GIB, GIB)
    full_fits = vram_mib >= full_gpu
    if full_fits:
        # Full offload with mmap (llama.cpp default; the bootstrap never passes --no-mmap):
        # weights stream through reclaimable page cache into VRAM and the KV cache lives on
        # the GPU, so weights are not held in anonymous host memory. Keep the 8 GiB runtime
        # floor plus a quarter of the weights as page-cache headroom. Planning heuristic only.
        host = ceildiv(max(8 * GIB, overhead) + ceildiv(weights, 4), MIB)
        host_policy = "full-offload-mmap"
    else:
        # Partial offload keeps CPU-resident layers in host memory: stay fully conservative.
        host = ceildiv(weights + kv + max(8 * GIB, overhead), MIB)
        host_policy = "conservative-resident"
    gpu_floor = full_gpu if full_fits else 4096
    reasons = []
    if ram_mib < host:
        reasons.append("Conservative host RAM estimate exceeds selected hardware")
    if vram_mib < gpu_floor:
        reasons.append("GPU memory below planning floor")
    if disk_gib < disk:
        reasons.append("Disk too small for one artifact and reserve")
    status = "REJECT" if reasons else ("FULL_GPU_ESTIMATE" if full_fits else "HYBRID_REVIEW")
    return {
        "status": status, "reasons": reasons, "model_id": m["model_id"],
        "context_size": context, "weights_bytes": weights, "kv_bytes": kv,
        "runtime_overhead_bytes": overhead, "full_gpu_estimate_mib": full_gpu,
        "min_host_ram_mib": host, "host_ram_policy": host_policy, "min_gpu_vram_mib": gpu_floor,
        "min_disk_gib": disk, "gpu_layers": "all" if full_fits else "auto",
        "hardware": {"ram_mib": ram_mib, "vram_mib": vram_mib, "disk_gib": disk_gib, "gpu_count": gpu_count},
        "limitations": "Conservative sizing only; actual CUDA allocation, offload, speed, cache layout and existing disk usage require live verification."
    }


INSTANCE_TYPE = r"(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.][a-z0-9]+"


def terraform_vars(m, result, allow_hybrid=False, instance_type=None):
    require(result["status"] != "REJECT", "Rejected sizing estimate")
    require(result["status"] != "HYBRID_REVIEW" or allow_hybrid, "Hybrid sizing requires --allow-hybrid")
    data = {
        "model_id": m["model_id"], "model_filename": m["filename"],
        "model_url": f"https://huggingface.co/{m['repo']}/resolve/{m['revision']}/{m['filename']}",
        "model_sha256": m["sha256"].lower(), "model_size_bytes": m["size_bytes"],
        "llama_image": m["image"], "context_size": result["context_size"],
        "gpu_layers": result["gpu_layers"], "min_host_ram_mib": result["min_host_ram_mib"],
        "min_gpu_vram_mib": result["min_gpu_vram_mib"],
    }
    if instance_type is not None:
        # Binds the profile to the hardware it was sized for; Terraform/preflight still verify.
        require(isinstance(instance_type, str) and re.fullmatch(INSTANCE_TYPE, instance_type) is not None,
                "Invalid G/VT instance type")
        data["instance_type"] = instance_type
    return data


def read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List unverified candidates and profiles")
    for command in ("estimate", "export"):
        p = sub.add_parser(command)
        p.add_argument("--manifest", required=True, type=Path)
        p.add_argument("--profile", required=True)
        p.add_argument("--ram-mib", required=True, type=int)
        p.add_argument("--vram-mib", required=True, type=int)
        p.add_argument("--disk-gib", required=True, type=int)
        p.add_argument("--gpu-count", type=int, default=1)
        if command == "export":
            p.add_argument("--allow-hybrid", action="store_true")
            p.add_argument("--instance-type", help="Optional G/VT instance type the sizing was reviewed for")
            p.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        catalog = read_json(REGISTRY)
        if args.command == "list":
            print(json.dumps(catalog, indent=2))
            return 0
        m = validate(read_json(args.manifest))
        require(args.profile in catalog["profiles"], "Unknown runtime profile")
        result = estimate(m, catalog["profiles"][args.profile], args.ram_mib, args.vram_mib, args.disk_gib, args.gpu_count)
        if args.command == "estimate":
            print(json.dumps(result, indent=2))
            return 1 if result["status"] == "REJECT" else 0
        data = terraform_vars(m, result, args.allow_hybrid, args.instance_type)
        name = args.out.name.lower()
        require(name.endswith(".tfvars.json") and not name.endswith(".auto.tfvars.json") and name != "terraform.tfvars.json",
                "Use explicit non-auto *.tfvars.json output")
        # Never overwrite existing configuration, never enable compute.
        with args.out.open("x", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"Model management failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
