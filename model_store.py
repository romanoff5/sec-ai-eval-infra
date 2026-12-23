"""Local model cache for workstation mode: verify pinned files, or fetch the missing ones.

Used by llm_local.py. Uses the same private profile, cache names and checksums as the AWS guest and
never calls AWS. Downloads only the pinned Hugging Face revision in the profile and the pinned
llama.cpp build in models/local-runtime.json. Everything else works offline.
"""
import hashlib
import re
import shutil
import sys
import tarfile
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


def unpack(path, target):
    if path.name.endswith(".zip"):
        with zipfile.ZipFile(path) as archive:
            archive.extractall(target)
    else:
        with tarfile.open(path) as archive:
            archive.extractall(target, filter="data")  # Refuses links and paths outside the folder.


def server_path(home, spec, system=sys.platform):
    """llama-server of the pinned build, or None. Linux archives keep it in a subfolder."""
    return next(iter(sorted((home / f"runtime-{spec['build']}").rglob(spec["platforms"][system]["server"]))), None)


def runtime(home, spec, opener=open_url, system=sys.platform):
    """Return (llama-server, downloads); fetch and unpack the pinned build when absent."""
    require(system in spec["platforms"], f"No pinned llama.cpp build for {system}")
    found = server_path(home, spec, system)
    if found:
        return found, 0
    target, store, items = home / f"runtime-{spec['build']}", home / "downloads", spec["platforms"][system]["files"]
    store.mkdir(parents=True, exist_ok=True)
    for item in items:  # Check every archive before unpacking any.
        path = store / item["name"]
        if not path.is_file() or sha256(path) != item["sha256"]:
            print(f"Fetching {item['name']}", file=sys.stderr, flush=True)
            with opener(item["url"], 0) as response, path.open("wb") as out:
                shutil.copyfileobj(response, out, CHUNK)
        require(sha256(path) == item["sha256"], f"{item['name']} failed its integrity check")
    target.mkdir(exist_ok=True)
    for item in items:
        unpack(store / item["name"], target)
    found = server_path(home, spec, system)
    require(found is not None, "llama-server not found in the pinned build")
    return found, len(items)
