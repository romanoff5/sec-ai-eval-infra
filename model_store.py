#!/usr/bin/env python3
"""Local model cache for workstation mode: verify pinned files, or fetch the missing ones.

Uses the same private profile, cache names and checksums as the AWS guest. Never calls AWS.
`fetch` downloads the pinned Hugging Face revision in the profile; `runtime` downloads and unpacks
the pinned llama.cpp build in models/local-runtime.json. Everything else works offline.
"""
import argparse
import hashlib
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from model_manager import MAX_PARTS, artifact_id, read_json, require

RESERVE = 4 * 1024 ** 3
CHUNK = 4 * 1024 ** 2
RUNTIME = Path(__file__).resolve().parent / "models" / "local-runtime.json"
URL = re.compile(r"https://huggingface[.]co/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/resolve/[a-fA-F0-9]{40}/"
                 r"([A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+[.]gguf")
HASH = re.compile(r"[a-f0-9]{64}")


def positive(value):
    return type(value) is int and value > 0


def files(profile):
    """[{sha256, size, name, url}] for a single or split model; raises unless everything agrees."""
    require(isinstance(profile, dict), "Invalid profile")
    url, sha, size = (profile.get(k) for k in ("model_url", "model_sha256", "model_size_bytes"))
    require(isinstance(url, str) and URL.fullmatch(url) and not re.search(r"(^|/)[.]{1,2}(/|$)", url), "Invalid model_url")
    require(isinstance(sha, str) and HASH.fullmatch(sha) and positive(size), "Invalid model checksum or size")
    parts = profile.get("model_parts") or []
    if not parts:
        require(not re.search(r"-\d{5}-of-\d{5}[.]gguf$", url), "Split model URL without model_parts")
        return [{"sha256": sha, "size": size, "name": f"{sha}.gguf", "url": url}]
    count = len(parts)
    require(2 <= count <= MAX_PARTS and url.endswith(f"-00001-of-{count:05d}.gguf") and url.count("-00001-of-") == 1,
            "model_parts does not match the URL part count")
    require(all(HASH.fullmatch(str(p.get("sha256"))) and positive(p.get("size_bytes")) for p in parts), "Invalid model part")
    require(sum(p["size_bytes"] for p in parts) == size, "Model part sizes do not add up")
    require(artifact_id(p["sha256"] for p in parts) == sha, "Model identity does not match the ordered part checksums")
    return [{"sha256": p["sha256"], "size": p["size_bytes"], "name": f"{sha}-{n:05d}-of-{count:05d}.gguf",
             "url": url.replace("-00001-of-", f"-{n:05d}-of-")} for n, p in enumerate(parts, 1)]


def verified(path, entry):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != entry["size"]:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as f:
        head = f.read(4)
        digest.update(head)
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return head == b"GGUF" and digest.hexdigest() == entry["sha256"]


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(newurl.lower().startswith("https://"), "Refusing a redirect away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, offset):
    headers = {"User-Agent": "model-store"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    return urllib.request.build_opener(HttpsOnly).open(urllib.request.Request(url, headers=headers), timeout=60)


def download(entry, part, opener=open_url):
    """Append the missing bytes; start again when the server does not honour the range."""
    offset = part.stat().st_size if part.exists() else 0
    try:
        response = opener(entry["url"], offset)
    except urllib.error.HTTPError as exc:
        if exc.code != 416 or not offset:
            raise
        offset, response = 0, opener(entry["url"], 0)
    with response:
        resumed = response.status == 206 and str(response.headers.get("Content-Range", "")).startswith(f"bytes {offset}-")
        if offset and not resumed:
            require(response.status == 200, "Unexpected partial response")
            offset = 0
        with part.open("ab" if offset else "wb") as out:
            while chunk := response.read(CHUNK):
                offset += len(chunk)
                require(offset <= entry["size"], "Server sent more data than the pinned size")
                out.write(chunk)


def missing(entries, cache):
    """Files not cached yet. A cached file with the wrong content is an error, not a download."""
    todo = []
    for entry in entries:
        path = cache / entry["name"]
        if not path.exists() and not path.is_symlink():
            todo.append(entry)
        elif not verified(path, entry):
            raise ValueError(f"Cached file failed verification; review and move it away: {path.name}")
    return todo


def fetch(entries, cache, opener=open_url, free=None):
    cache.mkdir(parents=True, exist_ok=True)
    todo = missing(entries, cache)
    need = 0
    for entry in todo:
        part, mark = cache / (entry["name"] + ".part"), cache / (entry["name"] + ".part.sha256")
        require(not part.is_symlink() and not mark.is_symlink(), "Unexpected link in the model cache")
        # Resume only a partial file that belongs to this exact checksum.
        if part.exists() and (not mark.exists() or mark.read_text(encoding="ascii").strip() != entry["sha256"]
                              or part.stat().st_size > entry["size"]):
            part.unlink()
        need += entry["size"] - (part.stat().st_size if part.exists() else 0)
    available = shutil.disk_usage(cache).free if free is None else free
    require(not todo or available >= need + RESERVE, "Insufficient free disk space for the whole model")
    for entry in todo:
        path = cache / entry["name"]
        part, mark = cache / (entry["name"] + ".part"), cache / (entry["name"] + ".part.sha256")
        mark.write_text(entry["sha256"] + "\n", encoding="ascii")
        if not verified(part, entry):
            print(f"Fetching {entry['name']} ({entry['size'] / 1024 ** 3:.1f} GiB)", file=sys.stderr, flush=True)
            download(entry, part, opener)
        if not verified(part, entry):
            # A short file is an interrupted transfer and can be resumed; a full one is wrong.
            if part.stat().st_size >= entry["size"]:
                part.unlink()
                mark.unlink()
            raise ValueError("Download incomplete or failed its integrity check; run fetch again")
        part.replace(path)
        mark.unlink()
    return len(todo)


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def runtime(home, spec, opener=open_url):
    """Return the folder with llama-server; download and unpack the pinned build when absent."""
    target = home / f"runtime-{spec['build']}"
    if (target / "llama-server.exe").is_file():
        return target, 0
    store = home / "downloads"
    store.mkdir(parents=True, exist_ok=True)
    target.mkdir(exist_ok=True)
    for item in spec["files"]:
        path = store / item["name"]
        if not path.is_file() or sha256(path) != item["sha256"]:
            print(f"Fetching {item['name']}", file=sys.stderr, flush=True)
            with opener(item["url"], 0) as response, path.open("wb") as out:
                shutil.copyfileobj(response, out, CHUNK)
        require(sha256(path) == item["sha256"], f"{item['name']} failed its integrity check")
        with zipfile.ZipFile(path) as archive:
            archive.extractall(target)
    require((target / "llama-server.exe").is_file(), "llama-server.exe not found in the pinned build")
    return target, len(spec["files"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("list", "verify", "fetch", "runtime"))
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--cache", type=Path, help="Model folder")
    parser.add_argument("--home", type=Path, help="Local-mode folder (runtime only)")
    args = parser.parse_args(argv)
    try:
        if args.command == "runtime":
            require(args.home is not None, "--home is required")
            folder, count = runtime(args.home, read_json(RUNTIME))
            print(json.dumps({"runtime": str(folder), "fetched": count}))
            return 0
        require(args.profile is not None and args.cache is not None, "--profile and --cache are required")
        entries = files(read_json(args.profile))
        if args.command == "list":  # Names and sizes only; no hashing.
            absent = [e for e in entries if not (args.cache / e["name"]).is_file()
                      or (args.cache / e["name"]).stat().st_size != e["size"]]
            print(json.dumps({"first": entries[0]["name"], "files": len(entries), "missing": len(absent),
                              "missing_bytes": sum(e["size"] for e in absent)}))
            return 0
        count = fetch(entries, args.cache) if args.command == "fetch" else 0
        if args.command == "verify":
            require(not missing(entries, args.cache), "Model files are missing; run llm-local.ps1 fetch")
        print(json.dumps({"status": "verified", "first": entries[0]["name"], "files": len(entries), "fetched": count}))
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        print(f"Model store failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
