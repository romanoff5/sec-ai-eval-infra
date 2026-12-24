#!/usr/bin/env python3
"""Offline model selection and conservative resource estimates. Never calls AWS."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

MIB = 1024 ** 2
GIB = 1024 ** 3
REGISTRY = Path(__file__).resolve().parent / "models" / "registry.json"
# Optional server settings of a profile, with their allowed values. main.tf reads the same file.
RUNTIME_OPTIONS = json.loads((REGISTRY.parent / "runtime-options.json").read_text(encoding="utf-8"))
KV_BLOCK = {"q4_0": 18, "q8_0": 34, "f16": 64}  # Bytes per 32 values.
DEFAULT_CACHE_RAM_MIB = 8192  # llama-server's own default, covered by the 8 GiB host memory floor.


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


def runtime_args(options):
    """llama-server arguments for a profile's runtime_options. Without options: none, so the command stays the same."""
    options = {} if options is None else options
    require(isinstance(options, dict), "runtime_options must be an object")
    unknown = sorted(set(options) - set(RUNTIME_OPTIONS))
    require(not unknown, f"Unknown runtime option: {', '.join(map(str, unknown))}")
    arguments = []
    for name in sorted(options):
        rule, value = RUNTIME_OPTIONS[name], options[name]
        if "values" in rule:
            require(isinstance(value, str) and value in rule["values"], f"{name} must be one of {', '.join(rule['values'])}")
        else:
            integer(options, name, rule["min"], rule["max"])
        for flag in rule["flags"]:
            arguments += [flag, str(value)]
    return arguments


MAX_PARTS = 16
SPLIT = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,134})-(\d{5})-of-(\d{5})[.]gguf")
# llama.cpp reads tensors on demand from disk by default only when they are larger than this.
LAZY_THRESHOLD = 4 * GIB


def validate_parts(m):
    """Schema 2: every part of a split GGUF, in order, from one repository revision."""
    require(not any(k in m for k in ("filename", "sha256", "size_bytes")), "Schema 2 lists files; remove single-file fields")
    if "subdir" in m:
        require(match(m, "subdir", r"[A-Za-z0-9._-]{1,64}") not in (".", ".."), "Invalid subdir")
    files = m.get("files")
    require(isinstance(files, list) and 2 <= len(files) <= MAX_PARTS, f"Split GGUF needs 2..{MAX_PARTS} files")
    prefixes = set()
    for number, part in enumerate(files, 1):
        require(isinstance(part, dict) and set(part) == {"filename", "sha256", "size_bytes"}, "Invalid file entry")
        found = SPLIT.fullmatch(part["filename"]) if isinstance(part["filename"], str) else None
        require(found is not None and (int(found[2]), int(found[3])) == (number, len(files)),
                "Files must be every -0000N-of-0000M.gguf part, in order")
        prefixes.add(found[1])
        match(part, "sha256", r"[a-fA-F0-9]{64}")
        integer(part, "size_bytes", 1, 1024 * GIB)
    require(len(prefixes) == 1 and "-00001-of-" not in found[1], "Parts belong to different models")
    require(len({p["sha256"].lower() for p in files}) == len(files), "Duplicate part checksum")
    total = sum(p["size_bytes"] for p in files)
    require(total <= 1024 * GIB, "Model exceeds supported size")
    if "lazy_bytes" in m:
        integer(m, "lazy_bytes", LAZY_THRESHOLD + 1, total - 1)


def artifact_id(hashes):
    """Identity of a split model: SHA256 over the ordered part checksums. Terraform recomputes it."""
    return hashlib.sha256("".join(h.lower() + "\n" for h in hashes).encode("ascii")).hexdigest()


def artifact(m):
    """The same view of a single-file (schema 1) or split (schema 2) model."""
    if m["schema_version"] == 1:
        return {"filename": m["filename"], "path": m["filename"], "sha256": m["sha256"].lower(),
                "size_bytes": m["size_bytes"], "lazy_bytes": 0, "parts": []}
    files = m["files"]
    first = files[0]["filename"]
    return {"filename": first, "path": f"{m['subdir']}/{first}" if "subdir" in m else first,
            "sha256": artifact_id(p["sha256"] for p in files), "size_bytes": sum(p["size_bytes"] for p in files),
            "lazy_bytes": m.get("lazy_bytes", 0),
            "parts": [{"sha256": p["sha256"].lower(), "size_bytes": p["size_bytes"]} for p in files]}


def model_url(m):
    return f"https://huggingface.co/{m['repo']}/resolve/{m['revision']}/{artifact(m)['path']}"


def validate(m):
    require(isinstance(m, dict) and type(m.get("schema_version")) is int and m["schema_version"] in (1, 2), "Unsupported manifest schema")
    match(m, "model_id", r"[a-z0-9][a-z0-9._-]{0,79}")
    match(m, "quantization", r"[A-Z0-9_]{2,20}")
    repo = match(m, "repo", r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
    require(all(x not in (".", "..") for x in repo.split("/")), "Invalid repository path")
    match(m, "revision", r"[a-fA-F0-9]{40}")
    require(len(repo) <= 240, "Repository path exceeds supported URL budget")
    if m["schema_version"] == 2:
        validate_parts(m)
    else:
        require("files" not in m and "lazy_bytes" not in m, "files and lazy_bytes need schema_version 2")
        match(m, "sha256", r"[a-fA-F0-9]{64}")
        match(m, "filename", r"[A-Za-z0-9][A-Za-z0-9._-]{1,149}[.]gguf")
        require(not SPLIT.fullmatch(m["filename"]), "Split GGUF needs schema_version 2 with every part listed")
        integer(m, "size_bytes", 1, 1024 * GIB)
    require(len(model_url(m)) <= 512, "Model URL exceeds supported length")
    # local_only: for llm_local.py, which runs its own pinned build. AWS preflight rejects the export.
    require(m.get("local_only", False) in (True, False) and not (m.get("local_only") and "image" in m), "Invalid local_only")
    if not m.get("local_only"):
        match(m, "image", r"ghcr[.]io/ggml-org/llama[.]cpp@sha256:[a-f0-9]{64}")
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


def kv_bytes(m, context, kv_type="q8_0"):
    kv, block = m["kv"], KV_BLOCK[kv_type]
    if kv["kind"] == "manual":
        # Manifests state q8_0 bytes. A larger type scales them up; a smaller one is not credited,
        # because the figure may include state that is not quantized.
        return ceildiv(kv["bytes_per_token"] * max(block, KV_BLOCK["q8_0"]), KV_BLOCK["q8_0"]) * context + kv["fixed_bytes"]
    # Round each K/V head up to a block.
    k = ceildiv(kv["head_dim_k"], 32) * block
    v = ceildiv(kv["head_dim_v"], 32) * block
    return kv["layers"] * kv["kv_heads"] * (k + v) * context


def estimate(m, profile, ram_mib, vram_mib, disk_gib, gpu_count=1):
    validate(m)
    require(type(gpu_count) is int and gpu_count == 1, "Only single GPU sizing is supported")
    for value, label in ((ram_mib, "RAM"), (vram_mib, "VRAM"), (disk_gib, "disk")):
        require(type(value) is int and value > 0, f"Invalid {label}")
    require(profile["quantization"] == m["quantization"], "Manifest quantization does not match profile")
    options = profile.get("runtime_options") or {}
    runtime_args(options)
    context = profile["context_size"]
    require(type(context) is int and 2048 <= context <= m["max_context"], "Context exceeds declared model limit")
    model = artifact(m)
    weights, lazy = model["size_bytes"], model["lazy_bytes"]
    kv = kv_bytes(m, context, options.get("kv_type", "q8_0"))
    # Conservative planning heuristic, not a measured runtime requirement.
    overhead = max(2 * GIB, ceildiv(weights + kv, 10))
    # Tables read on demand from the mapped file (llama.cpp --lazy-mode auto) stay off the GPU.
    full_gpu = ceildiv(weights - lazy + kv + overhead, MIB)
    disk = ceildiv(weights + 4 * GIB, GIB)
    # Expert weights kept in host memory make this a partial offload, whatever would fit.
    cpu_experts = "cpu_moe_layers" in options
    full_fits = vram_mib >= full_gpu and not cpu_experts
    if full_fits:
        # Full offload with mmap (llama.cpp default; the bootstrap never passes --no-mmap):
        # weights stream through reclaimable page cache into VRAM and the KV cache lives on
        # the GPU, so weights are not held in anonymous host memory. Keep the 8 GiB runtime
        # floor plus a quarter of the weights as page-cache headroom. Planning heuristic only.
        host = ceildiv(max(8 * GIB, overhead) + ceildiv(weights, 4), MIB)
        host_policy = "full-offload-mmap"
    else:
        # Partial offload keeps CPU-resident layers in host memory: stay fully conservative. A table
        # read on demand is reclaimable page cache; export still requires --allow-lazy for it.
        host = ceildiv(weights - lazy + kv + max(8 * GIB, overhead), MIB)
        host_policy = "conservative-resident"
    host += max(0, options.get("prompt_cache_ram_mib", DEFAULT_CACHE_RAM_MIB) - DEFAULT_CACHE_RAM_MIB)
    gpu_floor = full_gpu if full_fits else 4096
    reasons = []
    if ram_mib < host:
        reasons.append("Conservative host RAM estimate exceeds selected hardware")
    if vram_mib < gpu_floor:
        reasons.append("GPU memory below planning floor")
    if disk_gib < disk:
        reasons.append("Disk too small for one artifact and reserve")
    status = "REJECT" if reasons else ("HYBRID_REVIEW" if not full_fits else "LAZY_TABLE_REVIEW" if lazy else "FULL_GPU_ESTIMATE")
    return {
        "status": status, "reasons": reasons, "model_id": m["model_id"],
        "context_size": context, "weights_bytes": weights, "lazy_bytes": lazy, "kv_bytes": kv,
        "runtime_overhead_bytes": overhead, "full_gpu_estimate_mib": full_gpu,
        "min_host_ram_mib": host, "host_ram_policy": host_policy, "min_gpu_vram_mib": gpu_floor,
        "min_disk_gib": disk, "gpu_layers": "all" if full_fits else "auto", "runtime_options": options,
        "hardware": {"ram_mib": ram_mib, "vram_mib": vram_mib, "disk_gib": disk_gib, "gpu_count": gpu_count},
        "limitations": "Conservative sizing only; actual CUDA allocation, offload, speed, cache layout and existing disk usage require live verification."
    }


INSTANCE_TYPE = r"(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.][a-z0-9]+"


def terraform_vars(m, result, allow_hybrid=False, instance_type=None, allow_lazy=False):
    require(result["status"] != "REJECT", "Rejected sizing estimate")
    require(result["status"] != "HYBRID_REVIEW" or allow_hybrid, "Hybrid sizing requires --allow-hybrid")
    require(not result["lazy_bytes"] or allow_lazy,
            "lazy_bytes assumes the pinned runtime reads that table on demand; confirm and pass --allow-lazy")
    model = artifact(m)
    data = {
        "model_id": m["model_id"], "model_filename": model["filename"],
        "model_url": model_url(m),
        "model_sha256": model["sha256"], "model_size_bytes": model["size_bytes"],
        "context_size": result["context_size"],
        "gpu_layers": result["gpu_layers"], "min_host_ram_mib": result["min_host_ram_mib"],
        "min_gpu_vram_mib": result["min_gpu_vram_mib"],
    }
    if m.get("local_only"):
        require(instance_type is None, "A local_only manifest has no instance type")
        data["local_only"] = True
    else:
        data["llama_image"] = m["image"]
    if model["parts"]:
        data["model_parts"] = model["parts"]
    if result["runtime_options"]:
        data["runtime_options"] = result["runtime_options"]
    if instance_type is not None:
        # Binds the profile to the hardware it was sized for; Terraform/preflight still verify.
        require(isinstance(instance_type, str) and re.fullmatch(INSTANCE_TYPE, instance_type) is not None,
                "Invalid G/VT instance type")
        data["instance_type"] = instance_type
    return data


def read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def option(text):
    name, _, value = text.partition("=")
    return name, int(value) if value.isdigit() else value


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
        p.add_argument("--option", action="append", type=option, default=[], metavar="NAME=VALUE",
                       help=f"Runtime option, repeatable: {', '.join(sorted(RUNTIME_OPTIONS))}")
        if command == "export":
            p.add_argument("--allow-hybrid", action="store_true")
            p.add_argument("--allow-lazy", action="store_true", help="Accept sizing that keeps lazy_bytes off the GPU")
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
        profile = catalog["profiles"][args.profile]
        if args.option:
            profile = {**profile, "runtime_options": {**profile.get("runtime_options", {}), **dict(args.option)}}
        result = estimate(m, profile, args.ram_mib, args.vram_mib, args.disk_gib, args.gpu_count)
        if args.command == "estimate":
            print(json.dumps(result, indent=2))
            return 1 if result["status"] == "REJECT" else 0
        data = terraform_vars(m, result, args.allow_hybrid, args.instance_type, args.allow_lazy)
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
