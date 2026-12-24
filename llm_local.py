#!/usr/bin/env python3
"""Workstation mode: a pinned llama.cpp build runs on this computer and Claude Code uses it.

Works on Windows and Linux with an NVIDIA GPU. Separate from llm.ps1: no AWS and no Terraform.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import chat_template
import local_process
import model_store
from compatibility_check import run as check_api
from local_api import ContractError, LocalAPI
from model_manager import read_json, require, runtime_args

ROOT = Path(__file__).resolve().parent
RUNTIME = read_json(ROOT / "models" / "local-runtime.json")
SERVER_FLAGS = read_json(ROOT / "models" / "server-flags.json")  # Shared with the AWS server.
EVIDENCE_DAYS = 7
CONFLICTS = ("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
HELP = """commands:
  check            GPU, memory, files and port against the model profile (read-only)
  fetch            download the pinned llama.cpp build and missing model files (asks first)
  start            check, verify every SHA256, then start the server on 127.0.0.1
  wait             wait until the model is loaded and its identity matches
  claude           start Claude Code on the local model, with web search and fetch
                   (extra Claude Code arguments follow --, e.g. claude -- --continue)
  vscode           start the model if needed, then open VS Code on the current folder (or
                   --folder) with the Claude Code extension on it, in a separate profile
  verify           full synthetic API suite, without Claude Code
  status, logs, stop
  models           profiles, then the model files on disk; marks files that no profile uses
  clear-prompts    delete the saved conversations in homeDir/prompt-cache (asks first)
  routing-check    routing evidence for claude --isolated (Windows only)

After fetch, the model works offline. No command uses AWS or Terraform."""


# --- Private configuration and model profile ---

class Config:
    def __init__(self, path):
        require(path.is_file(), f"Private config not found: {path}. Copy docs/local.config.example.json there and adjust it.")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        require(isinstance(data, dict) and isinstance(data.get("homeDir"), str) and Path(data["homeDir"]).is_absolute(),
                "Config field 'homeDir' must be an absolute path")
        self.home = Path(data["homeDir"])
        self.port = data.get("localPort") or 8081
        require(type(self.port) is int and 1024 <= self.port <= 65535, "localPort must be 1024-65535")
        self.profiles, self.cache = self.home / "profiles", self.home / "models"
        self.state, self.output = self.home / "runtime-state.json", self.home / "server-output.txt"
        self.default_model = data.get("defaultModel") or ""
        self.search_url = data.get("searchUrl") or ""
        self.search_container = data.get("searchContainer") or ""
        require(re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9_.-]*)?", self.search_container), "searchContainer must be a Docker container name")
        self.server_args = [str(a) for a in data.get("extraServerArgs") or [] if a not in ("", None)]
        self.prompt_cache = self.home / "prompt-cache"
        self.prompt_cache_mib = data.get("promptCacheMiB") or 0
        require(type(self.prompt_cache_mib) is int and self.prompt_cache_mib >= 0, "promptCacheMiB must be a whole number of MiB, or 0 for off")
        self.claude_exe = data.get("localClaudeExe") or ""
        self.claude_home = data.get("claudeConfigDir") or ""
        self.evidence = data.get("routingEvidenceRef") or ""


def load_profile(cfg, name):
    name = name or cfg.default_model
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name), "Pass --model or set defaultModel to a valid profile name")
    path = cfg.profiles / f"{name}.tfvars.json"
    require(path.is_file(), f"Model profile not found: {path}")
    profile = read_json(path)
    runtime_args(profile.get("runtime_options"))  # Refuse a wrong option before the slow checksum step.
    return profile


def alias_of(profile):
    return f"workstation-{profile['model_sha256']}-c{profile['context_size']}"


def reasoning_of(profile):
    """Off unless the profile sets it: with thinking on, build b13681 sends stream blocks in an order
    that breaks the Anthropic protocol (live, 2026-12-25), which Claude Code needs."""
    return profile.get("reasoning") or "off"


# --- Checks before a start ---

def claude_limits(context):
    """The same rule as client-limits.ps1: Claude Code compacts no earlier than 100000 tokens."""
    output = min(16384, context // 4)
    return {"output": output, "required": 100000 + output, "compact": max(100000, context * 3 // 4)}


def gpu_mib(field):
    if not shutil.which("nvidia-smi"):
        return []
    out = subprocess.run(["nvidia-smi", f"--query-gpu=memory.{field}", "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    return [int(line) for line in out.split() if line.isdigit()]


def gpu_free_mib():
    return gpu_mib("free")


def gpu_used_mib():
    """Of all programs together: Windows does not report the share of one program."""
    return next(iter(gpu_mib("used")), None)


def absent_files(cfg, profile):
    """Missing or wrong-sized model files; no hashing."""
    paths = [(e, cfg.cache / e["name"]) for e in model_store.files(profile)]
    return [e for e, p in paths if not p.is_file() or p.stat().st_size != e["size"]]


def facts(cfg, profile):
    gpus, (total, free) = gpu_free_mib(), local_process.memory_mib()
    return {"gpus": len(gpus), "gpu_free": gpus[0] if gpus else 0, "ram_total": total, "ram_free": free,
            "runtime": model_store.server_path(cfg.home, RUNTIME) is not None,
            "missing": len(absent_files(cfg, profile)), "port_free": local_process.port_free(cfg.port)}


def verdicts(profile, f, small_context=False):
    """[(check, status, detail)]. Pure decision over observed facts; WARN does not stop a start."""
    context, limits = profile["context_size"], claude_limits(profile["context_size"])
    rows = [
        ("profile", profile.get("local_only") is True, "Exported from a local_only manifest"),
        ("context", context >= limits["required"] or small_context, f"Context {context}; Claude Code needs {limits['required']}"),
        ("gpu", f["gpus"] == 1 and f["gpu_free"] >= profile["min_gpu_vram_mib"],
         f"{f['gpus']} NVIDIA GPU; {f['gpu_free']} MiB free, profile needs {profile['min_gpu_vram_mib']}"),
        ("memory", f["ram_total"] >= profile["min_host_ram_mib"], f"{f['ram_total']} MiB installed, profile needs {profile['min_host_ram_mib']}"),
        ("memory_free", f["ram_free"] + f["gpu_free"] >= profile["model_size_bytes"] / 1024 ** 2 * 0.7,
         f"{f['ram_free']} MiB free now; too little makes the model read from disk and run slowly"),
        ("runtime", f["runtime"], f"llama.cpp {RUNTIME['build']} is installed (fetch)"),
        ("model_files", f["missing"] == 0, f"{f['missing']} model file(s) missing (fetch)"),
        ("port", f["port_free"], "Local port is free"),
    ]
    return [(name, "PASS" if ok else "WARN" if name == "memory_free" else "FAIL", detail) for name, ok, detail in rows]


def check(cfg, profile, small_context):
    rows = verdicts(profile, facts(cfg, profile), small_context)
    for name, status, detail in rows:
        print(f"{name:12} {status:5} {detail}")
    return all(status != "FAIL" for _, status, _ in rows)


# --- Server lifecycle ---

def server_command(server, model, profile, port, template=None, extra=()):
    return [str(server), "-m", str(model), "--alias", alias_of(profile), "--host", "127.0.0.1", "--port", str(port),
            *SERVER_FLAGS, *runtime_args(profile.get("runtime_options")), "--ctx-size", str(profile["context_size"]), "--n-gpu-layers", str(profile["gpu_layers"]),
            "--reasoning", reasoning_of(profile), "--offline",
            *(["--chat-template-file", str(template)] if template else []), *extra]


def options_sha256(profile, extra, template):
    """Identifies everything that changes how the server answers, for the API evidence. No folder or port."""
    command = server_command("", "", profile, 0, None, extra)
    return hashlib.sha256(json.dumps([command, template]).encode("utf-8")).hexdigest()


def prompt_cache_args(cfg):
    """Keep prompts that were already read across restarts. Off by default: the files contain the conversations."""
    if not cfg.prompt_cache_mib:
        return []
    cfg.prompt_cache.mkdir(mode=0o700, exist_ok=True)
    return ["--cache-disk", str(cfg.prompt_cache), "--cache-disk-max-size", str(cfg.prompt_cache_mib)]


def library_env(server):
    """Linux: let the server find the CUDA libraries, which come in a separate archive."""
    if local_process.WINDOWS:
        return None
    root = next(p for p in server.parents if p.name == f"runtime-{RUNTIME['build']}")
    folders = sorted({str(p.parent) for p in root.rglob("lib*.so*")})
    return dict(os.environ, LD_LIBRARY_PATH=os.pathsep.join(filter(None, [*folders, os.environ.get("LD_LIBRARY_PATH")])))


def read_state(cfg):
    require(cfg.state.is_file(), "The local model server is not running; use start")
    s = read_json(cfg.state)
    require(isinstance(s, dict) and s.get("schema_version") == 1 and s.get("mode") == "workstation", "Unsupported local runtime state")
    require(re.fullmatch(r"[a-f0-9]{64}", str(s.get("sha256"))) and type(s.get("context")) is int and 2048 <= s["context"] <= 262144
            and s.get("alias") == f"workstation-{s['sha256']}-c{s['context']}" and type(s.get("process_id")) is int
            and type(s.get("port")) is int, "Invalid or inconsistent model identity")
    return s


def running_server(cfg):
    """The recorded server. The port must belong to it, not to a tunnel or another program that
    would otherwise receive the prompts. No listener yet means the model is still loading."""
    s = read_state(cfg)
    require(local_process.process(s["process_id"]) == ("llama-server", s["started_utc"]), "The local model server is not running; use start")
    require(all(entry == ("127.0.0.1", s["process_id"]) for entry in local_process.listeners(s["port"], s["process_id"])),
            f"Port {s['port']} is used by another program")
    return s


def is_running(cfg):
    try:
        return bool(running_server(cfg))
    except ValueError:
        return False


def fetch(cfg, profile, yes):
    todo = absent_files(cfg, profile)
    server = model_store.server_path(cfg.home, RUNTIME)
    if server and not todo:
        print("Everything is already downloaded.")
        return
    if todo:
        print(f"Model: {len(todo)} file(s), {sum(e['size'] for e in todo) / 1024 ** 3:.1f} GiB from {profile['model_url']}")
    if not server:
        print(f"Runtime: llama.cpp {RUNTIME['build']} with CUDA, about 0.6 GiB from github.com/ggml-org/llama.cpp")
    require(yes or input("Type FETCH to download: ") == "FETCH", "Not confirmed; nothing downloaded")
    model_store.runtime(cfg.home, RUNTIME)
    model_store.fetch(model_store.files(profile), cfg.cache)
    print("Downloaded and verified.")


def start(cfg, profile, small_context):
    require(not is_running(cfg), "The local server is already running; use stop first")
    require(check(cfg, profile, small_context), "Resolve the failed checks first; nothing started")
    print("Verifying model checksums (reads every file)...", flush=True)
    entries = model_store.files(profile)
    require(not model_store.missing(entries, cfg.cache), "Model files are missing; use fetch")
    model, template = cfg.cache / entries[0]["name"], cfg.home / "chat-template.jinja"
    adjusted = chat_template.write(model, template)
    server = model_store.server_path(cfg.home, RUNTIME)
    # extraServerArgs come last, so a --chat-template-file set there wins.
    cache = prompt_cache_args(cfg)
    command = server_command(server, model, profile, cfg.port, template if adjusted else None, [*cache, *cfg.server_args])
    options = options_sha256(profile, [*cache[:1], *cfg.server_args], template.read_text(encoding="utf-8") if adjusted else None)
    cfg.output.write_bytes(b"")
    pid = local_process.start_detached([*command, "--log-file", str(cfg.output), "--log-colors", "off"], library_env(server))
    found = local_process.process(pid)
    require(found is not None, "The server stopped at once; see logs")
    cfg.state.write_text(json.dumps({
        "schema_version": 1, "mode": "workstation", "process_id": pid, "started_utc": found[1],
        "sha256": profile["model_sha256"], "context": profile["context_size"], "alias": alias_of(profile),
        "build": f"llama.cpp-{RUNTIME['build']}", "reasoning": reasoning_of(profile), "port": cfg.port,
        "gpu_layers": str(profile["gpu_layers"]),
        "options_sha256": options}, indent=2), encoding="utf-8")
    print(f"Server starting on 127.0.0.1:{cfg.port}. Next: wait", flush=True)


def stop(cfg):
    if not is_running(cfg):
        print("The local server is not running.")
        return
    s = running_server(cfg)
    require(local_process.stop(s["process_id"], s["started_utc"]), "The server did not stop; see logs")
    print("Local server stopped. Model files kept.")


def model_files(cfg):
    """[(name, bytes, used)] for everything in the model folder. Used means that a profile names it."""
    known = {read_json(p).get("model_sha256") for p in cfg.profiles.glob("*.tfvars.json")}
    rows = []
    for path in sorted(cfg.cache.iterdir()) if cfg.cache.is_dir() else []:
        if path.is_file():
            complete = re.fullmatch(r"([a-f0-9]{64})(-\d{5}-of-\d{5})?[.]gguf", path.name)
            rows.append((path.name, path.stat().st_size, bool(complete) and complete[1] in known))
    return rows


def prompt_files(cfg):
    """Only what llama-server writes: *.cache files and its lock, directly in the prompt cache folder."""
    folder = cfg.prompt_cache
    if not folder.is_dir():
        return []
    require(folder.resolve() == cfg.home.resolve() / folder.name, f"The prompt cache folder is a link; review it yourself: {folder}")
    return [p for p in sorted(folder.iterdir()) if p.is_file() and not p.is_symlink() and (p.suffix == ".cache" or p.name == ".lock")]


def models(cfg):
    for path in sorted(cfg.profiles.glob("*.tfvars.json")):
        p = read_json(path)
        print(f"  {path.name.removesuffix('.tfvars.json'):34} ctx {p['context_size']:<7} {p['model_size_bytes'] / 1024 ** 3:.1f} GiB")
    rows = model_files(cfg)
    print(f"Files in {cfg.cache}: {sum(size for _, size, _ in rows) / 1024 ** 3:.1f} GiB")
    for name, size, used in rows:
        print(f"  {name:88} {size / 1024 ** 3:5.1f} GiB{'' if used else '  NOT USED by any profile'}")
    saved = sum(p.stat().st_size for p in prompt_files(cfg))
    print(f"Saved conversations: {saved / 1024 ** 3:.1f} GiB (clear-prompts deletes them)")


def clear_prompts(cfg):
    """Delete saved conversations and nothing else. The running server still uses the files."""
    if cfg.state.is_file():
        s = read_json(cfg.state)
        require(local_process.process(s["process_id"]) != ("llama-server", s["started_utc"]), "The local model server is running; use stop first")
    found = prompt_files(cfg)
    conversations = [p for p in found if p.suffix == ".cache"]
    if not conversations:
        print("There are no saved conversations.")
        return
    print(f"{len(conversations)} file(s), {sum(p.stat().st_size for p in conversations) / 1024 ** 3:.1f} GiB in {cfg.prompt_cache}. This cannot be undone.")
    require(input("Type DELETE to delete them: ") == "DELETE", "Not confirmed; nothing deleted")
    for path in found:
        path.unlink()
    print("Saved conversations deleted. Models and settings kept.")


def api_check(s, identity_only, timeout=600):
    report = check_api(LocalAPI(timeout, s["port"]), s["sha256"], s["context"], identity_only, prefix="workstation")
    for item in report["checks"]:
        print(f"{item['name']:24} {item['status']:5} {item['elapsed_seconds']:6.1f}s {item['detail']}".rstrip(), flush=True)
    return report["status"] == "PASS"


def wait(cfg, timeout=900):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = running_server(cfg)  # Stop at once if the server exited.
        try:
            ready = LocalAPI(5, s["port"]).get("/health").get("status") == "ok"
        except (ContractError, AttributeError):
            ready = False
        if ready:
            # A healthy but wrong server is not ready.
            require(api_check(s, True, 30), "The server did not pass the model identity check")
            print("Ready. Next: claude or vscode", flush=True)
            return
        time.sleep(1)
    raise ValueError("The model did not load in time; see logs")


# --- Clients ---

def web_server(cfg):
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":  # The desktop shortcut runs without a console.
        python = python.with_name("python.exe")
    return {"command": str(python), "args": [str(ROOT / "web_tools.py"), *(["--search-url", cfg.search_url] if cfg.search_url else [])]}


def client_env(s):
    """Settings that point a Claude Code client at the local server. The keys are placeholders: it has none."""
    limits = claude_limits(s["context"])
    env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{s['port']}", "ANTHROPIC_AUTH_TOKEN": "local-session",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(limits["compact"]),
           "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(limits["output"]),
           "NO_PROXY": ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))}
    for name in ("MODEL", "DEFAULT_OPUS_MODEL", "DEFAULT_SONNET_MODEL", "DEFAULT_HAIKU_MODEL", "SMALL_FAST_MODEL"):
        env[f"ANTHROPIC_{name}"] = s["alias"]
    if s["reasoning"] == "off":  # Asking for thinking makes no sense then, and some templates reject it.
        env.update(CLAUDE_CODE_EFFORT_LEVEL="unset", MAX_THINKING_TOKENS="0")
    return env


def require_context(s):
    require(s["context"] >= claude_limits(s["context"])["required"], f"Context {s['context']} is too small for Claude Code; use at least 131072")


def update_json(path, change):
    """Change some keys of a JSON settings file and keep the rest."""
    try:
        data = read_json(path) if path.is_file() else {}
    except ValueError:
        raise ValueError(f"Not plain JSON; fix or move it: {path}") from None
    change(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# Claude Code tells models to run untrusted downloads with "python -I". The local model sometimes applied
# that to the project itself and repeated the failing command (13 times in one session, 2026-12-24).
# It also often stopped after an edit without running the tests again, and once called itself Claude Fable.
MODEL_NOTES = """# Notes for the local model

- You are an open-weight model that runs on this computer through llama.cpp. You are not Claude or any other Anthropic model. The Claude models listed in your instructions are general information, not a description of you.
- Run the project's own code the normal way, for example `python test_example.py`. The `-I` option is only for files downloaded from the internet: with it, Python cannot import the project's own modules.
- If a command fails twice with the same error, do not repeat it. Find the cause or try a different command.
- After changing code, run the tests again before saying that the work is done, and report what they printed.
"""


def find_vscode():
    found = shutil.which("code")
    require(found, "VS Code's 'code' command was not found")
    if local_process.WINDOWS:  # The command is a batch file; start the program itself.
        found = Path(found).resolve().parent.parent / "Code.exe"
        require(found.is_file(), f"VS Code not found: {found}")
    return str(found)


def vscode(cfg, folder):
    """Open VS Code with the Claude Code extension on the local model. The editor profile and Claude's
    own settings are separate, so the normal editor, sign-in, plugins and hooks are not involved.
    Without a folder, VS Code reopens the last project of this profile."""
    s = running_server(cfg)
    require_context(s)
    require(folder is None or folder.is_dir(), f"Folder not found: {folder}")
    program = find_vscode()
    check_once(s, None)
    profile, claude_home = cfg.home / "vscode", cfg.home / "vscode-claude"
    env = {**client_env(s), "CLAUDE_CONFIG_DIR": str(claude_home)}
    # Not auto mode: its safety check runs on Anthropic's servers. A mode the user sets here is kept.
    update_json(profile / "User" / "settings.json", lambda d: d.update({
        "claudeCode.initialPermissionMode": d.get("claudeCode.initialPermissionMode", "default"),
        "claudeCode.environmentVariables": [{"name": k, "value": v} for k, v in env.items()], "claudeCode.disableLoginPrompt": True,
        "window.openWithoutArgumentsInNewWindow": "off"}))  # A second start without a folder shows the open window.
    update_json(claude_home / ".claude.json", lambda d: d.setdefault("mcpServers", {}).update(web={"type": "stdio", **web_server(cfg)}))
    if not (claude_home / "settings.json").exists():  # Afterwards the file belongs to the user.
        # Claude Code's own web tools rely on Anthropic's servers; without the deny the model may pick them.
        update_json(claude_home / "settings.json", lambda d: d.update(permissions={
            "allow": ["mcp__web__search", "mcp__web__fetch"], "deny": ["WebSearch", "WebFetch"]}))
    if not (claude_home / "CLAUDE.md").exists():
        (claude_home / "CLAUDE.md").write_text(MODEL_NOTES, encoding="utf-8")
    # The extension itself also reads CLAUDE_CONFIG_DIR. Drop settings of a session this may run in.
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC_", "CLAUDE", "VSCODE_", "ELECTRON_"))}
    target = ["--new-window", str(folder.resolve())] if folder else []
    local_process.start_detached([program, "--user-data-dir", str(profile), *target],
                                 {**clean, "CLAUDE_CONFIG_DIR": str(claude_home)})
    print(f"Opening VS Code on {folder.resolve() if folder else 'the last project'} with the local model. Use the Claude Code panel there.")


def search_answers(cfg):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(cfg.search_url, timeout=4) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def docker(*arguments, timeout=60):
    program = shutil.which("docker")
    require(program, "Docker is not installed")
    result = subprocess.run([program, *arguments], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.returncode == 0, (result.stderr.strip().splitlines() or [""])[-1]


def start_search(cfg):
    """Start the configured search container if search does not answer. The model works without it, so only warn."""
    if not cfg.search_url or search_answers(cfg):
        return
    try:
        require(cfg.search_container, "no searchContainer in the config")
        if not docker("version")[0]:
            print("Starting Docker for the search...")
            ok, error = docker("desktop", "start", timeout=240)
            require(ok, f"Docker did not start. {error}")
        ok, error = docker("start", cfg.search_container)
        require(ok, error or "the container did not start")
        deadline = time.monotonic() + 60
        while not search_answers(cfg):
            require(time.monotonic() < deadline, f"no answer from {cfg.search_url}")
            time.sleep(1)
        print("Search started.")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"WARNING: Web search is not available: {exc}")


def open_vscode(cfg, model, folder):
    require(folder is None or folder.is_dir(), f"Folder not found: {folder}")
    search = threading.Thread(target=start_search, args=(cfg,), daemon=True)  # While the model loads.
    search.start()
    if not is_running(cfg):
        start(cfg, load_profile(cfg, model), False)
    wait(cfg)
    vscode(cfg, folder)
    search.join()


class Progress:
    """Receives the printed lines of a command that runs without a console."""
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines += [line.strip() for line in text.splitlines() if line.strip()]

    def flush(self):
        pass

    def message(self):
        text, stage = "\n".join(self.lines), "Starting..."
        for marker, name in (("Verifying", "Checking the model files..."), ("Server starting", "Loading the model..."),
                             ("Ready.", "Opening VS Code..."), ("full API check", "Testing the model with these settings..."),
                             ("API check passed", "Opening VS Code...")):
            if marker in text:
                stage = name
        return stage


def desktop(work, home):
    """Run work() behind a small progress window, for a shortcut without a console. Errors are shown."""
    import tkinter.messagebox  # Only here: some Linux installations have no tkinter.
    from tkinter import ttk
    held = local_process.lock(home / "desktop.lock")
    if held is None:  # Clicked twice: the first click already shows its window.
        return 0
    progress, errors, root = Progress(), [], tkinter.Tk()

    def run():
        try:
            with contextlib.redirect_stdout(progress):
                work()
        except Exception as exc:  # Nothing else would show it.
            errors.append(str(exc) or type(exc).__name__)

    root.title("Local model")
    root.resizable(False, False)
    root.protocol("WM_DELETE_WINDOW", lambda: None)  # The work cannot be interrupted halfway.
    label = ttk.Label(root, text="Starting...", width=44)
    label.pack(padx=24, pady=(20, 8))
    bar = ttk.Progressbar(root, mode="indeterminate", length=300)
    bar.pack(padx=24, pady=(0, 20))
    bar.start(15)
    root.eval("tk::PlaceWindow . center")
    worker = threading.Thread(target=run, daemon=True)

    def poll():
        label["text"] = progress.message()
        if worker.is_alive():
            root.after(200, poll)
        else:
            root.withdraw()
            if errors:
                failed = [line for line in progress.lines if " FAIL " in line]
                tkinter.messagebox.showerror("Local model", "\n".join([errors[0], *failed]), parent=root)
            for line in progress.lines:
                if line.startswith("WARNING: "):
                    tkinter.messagebox.showwarning("Local model", line.removeprefix("WARNING: "), parent=root)
            root.destroy()

    worker.start()
    poll()
    root.mainloop()
    held.close()
    return 1 if errors else 0


def show_message(text, error=False):
    import tkinter.messagebox
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    (tkinter.messagebox.showerror if error else tkinter.messagebox.showinfo)("Local model", text, parent=root)
    root.destroy()


def desktop_stop(cfg):
    """Stop from a shortcut without a console, and say what happened."""
    held = local_process.lock(cfg.home / "desktop.lock")
    if held is None:
        show_message("The model is still starting. Wait until VS Code opens, then stop it.")
        return
    with held:
        running = is_running(cfg)
        with contextlib.redirect_stdout(Progress()):
            stop(cfg)
    show_message("The model is stopped and its memory is free." if running else "The model was not running.")


def find_claude(configured):
    path = configured or shutil.which("claude")
    require(path and Path(path).is_file(), "Claude Code not found; install it or set localClaudeExe")
    # A .cmd or .ps1 shim would re-parse the arguments.
    require(not local_process.WINDOWS or Path(path).suffix.lower() == ".exe", "Set localClaudeExe to the native claude.exe, not a shell shim")
    return str(Path(path).resolve() if configured else path)


def api_evidence(s, version, folder):
    """The full suite runs once per model, build, server options, client version and week. The VS Code
    extension brings its own client, so it passes no version and accepts a record from any."""
    path = folder / f"{s['alias']}.json"
    wanted = {"schema_version": 1, "status": "PASS", "coverage": "api", "alias": s["alias"], "image": s["build"],
              "reasoning": s["reasoning"], "options_sha256": s.get("options_sha256"), "claude_version": version or "vscode"}
    try:
        old = read_json(path)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(old.pop("completed_utc"))
        if version is None:
            old["claude_version"] = wanted["claude_version"]
        return path, wanted, bool(wanted["options_sha256"]) and old == wanted and 0 <= age.total_seconds() <= EVIDENCE_DAYS * 86400
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return path, wanted, False


def check_once(s, version, full_check=False):
    """Before a client starts: the full API suite when nothing recent covers this setup, else identity only."""
    path, wanted, known = api_evidence(s, version, ROOT / "private" / "compat-state")
    known = known and not full_check
    if not known:
        print("Running the full API check for these settings...", flush=True)
    if not api_check(s, known):
        path.unlink(missing_ok=True)
        raise ValueError("Local API check failed; the client will not start")
    if not known:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**wanted, "completed_utc": datetime.now(timezone.utc).isoformat()}, indent=2), encoding="utf-8")
        print("API check passed.", flush=True)


def separate_claude_home(path):
    """A Claude settings folder for self-hosted models, never the one with the user's Claude sign-in."""
    home = Path(path)
    require(home.is_absolute() and home.is_dir(), f"claudeConfigDir must be an existing absolute folder: {path}")
    require(home.resolve() != (Path.home() / ".claude").resolve() and not (home / ".credentials.json").exists(),
            "claudeConfigDir must not be the normal Claude folder: its sign-in, hooks and notes do not belong in a local session")
    return str(home.resolve())


def claude(cfg, extra, full_check):
    s = running_server(cfg)
    base = f"http://127.0.0.1:{s['port']}"
    # Never override host-managed routing or an explicitly configured provider.
    for name in CONFLICTS:
        require(not os.environ.get(name), f"Conflicting provider setting: {name}")
    require(os.environ.get("ANTHROPIC_BASE_URL", base).rstrip("/") == base, "ANTHROPIC_BASE_URL points somewhere else; unset it first")
    require_context(s)
    exe = find_claude(cfg.claude_exe)
    version = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    require(version, "Cannot determine the installed Claude Code version")
    home = separate_claude_home(cfg.claude_home) if cfg.claude_home else None
    check_once(s, version, full_check)
    tools = cfg.home / "web-tools.mcp.json"
    tools.write_text(json.dumps({"mcpServers": {"web": {"type": "stdio", **web_server(cfg)}}}, indent=2), encoding="utf-8")
    print(f"Starting Claude Code in {Path.cwd()} -> {base} (context {s['context']}).", flush=True)
    running_server(cfg)
    # Ctrl+C belongs to Claude Code. A handler, unlike SIG_IGN, is not passed on to the child.
    signal.signal(signal.SIGINT, lambda *_: None)
    web = ["--mcp-config", str(tools), "--allowedTools", "mcp__web__search,mcp__web__fetch"]
    env = {**os.environ, **client_env(s)}
    if home:
        # Plugins need the full client: --bare has no Agent or Skill tool, even with --plugin-dir.
        # --model comes last because the options before it accept several values.
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            env.pop(name, None)
        return subprocess.call([exe, *web, "--model", s["alias"], *extra], env={**env, "CLAUDE_CONFIG_DIR": home})
    # --bare: no user or plugin hooks, sign-in or CLAUDE.md discovery. It reads only the API key.
    return subprocess.call([exe, "--bare", "--model", s["alias"], *web, "--strict-mcp-config", *extra],
                           env={**env, "ANTHROPIC_API_KEY": "local-session"})


def powershell_command(cfg, arguments, extra=()):
    """claude-local.ps1 holds the firewall rule and routing evidence checks, which exist on Windows only."""
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    text = f"& {quote(ROOT / 'claude-local.ps1')} -LocalState {quote(cfg.state)} -TimeoutSeconds 600 {arguments}"
    if cfg.claude_exe:
        text += f" -ClaudeExe {quote(cfg.claude_exe)}"
    if extra:
        text += f" -ClaudeArgs @({','.join(map(quote, extra))})"
    return ["pwsh", "-NoProfile", "-Command", text]


def isolated(cfg, extra, full_check):
    require(local_process.WINDOWS, "--isolated needs the Windows firewall checks")
    require(cfg.evidence, "Set routingEvidenceRef from routing-check --enforce-outbound-block first")
    path = str(cfg.evidence).replace("'", "''")
    return subprocess.call(powershell_command(
        cfg, f"-ApprovedLocalRouting -NetworkIsolationVerified -RoutingEvidencePath '{path}'" + (" -FullCheck" if full_check else ""), extra))


# --- Command line ---

def dispatch(args, extra):
    cfg, command = Config(args.config), args.command
    if command in ("check", "fetch", "start"):
        profile = load_profile(cfg, args.model)
    if command == "check":
        return 0 if check(cfg, profile, args.allow_small_context) else 1
    if command == "fetch":
        fetch(cfg, profile, args.yes)
    elif command == "start":
        start(cfg, profile, args.allow_small_context)
    elif command == "wait":
        wait(cfg)
    elif command == "stop":
        (desktop_stop if args.desktop else stop)(cfg)
    elif command == "status":
        s = running_server(cfg)
        print(f"RUNNING  {s['alias']}  127.0.0.1:{s['port']}")
    elif command == "verify":
        return 0 if api_check(running_server(cfg), False) else 1
    elif command == "logs":
        with cfg.output.open(encoding="utf-8", errors="replace") as f:
            print("".join(deque(f, 60)), end="")
    elif command == "models":
        models(cfg)
    elif command == "clear-prompts":
        clear_prompts(cfg)
    elif command == "vscode":
        if args.desktop:
            return desktop(lambda: open_vscode(cfg, args.model, None), cfg.home)
        open_vscode(cfg, args.model, args.folder)
    elif command == "claude":
        return (isolated if args.isolated else claude)(cfg, extra, args.full_check)
    elif command == "routing-check":
        require(local_process.WINDOWS, "routing-check needs the Windows firewall checks")
        return subprocess.call(powershell_command(cfg, "-RoutingEvidence" + (" -EnforceOutboundBlock" if args.enforce_outbound_block else "")))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    at = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(description=__doc__, epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("command", metavar="command", choices=("check", "fetch", "start", "wait", "claude", "vscode", "verify",
                                                               "status", "logs", "stop", "models", "clear-prompts", "routing-check"))
    parser.add_argument("--model", help="Profile name (default: defaultModel in the config)")
    parser.add_argument("--config", type=Path, default=Path.home() / ".sec-ai-eval" / "local.config.json", help="Private configuration, never in Git")
    parser.add_argument("--folder", type=Path, default=Path("."), help="vscode: the folder to open")
    parser.add_argument("--desktop", action="store_true", help="for shortcuts without a console: vscode reopens the last project behind a progress window, stop shows a confirmation")
    parser.add_argument("--allow-small-context", action="store_true", help="Accept a context that Claude Code refuses (API use only)")
    parser.add_argument("--full-check", action="store_true", help="claude: repeat the full API suite")
    parser.add_argument("--isolated", action="store_true", help="claude: no web tools; require the firewall rule and routing evidence")
    parser.add_argument("--enforce-outbound-block", action="store_true", help="routing-check: verify the firewall rule")
    parser.add_argument("--yes", action="store_true", help="fetch: do not ask")
    args = parser.parse_args(argv[:at])
    extra = argv[at + 1:]
    try:
        require(local_process.SUPPORTED, "Workstation mode supports Windows and Linux only")
        require(not extra or args.command == "claude", "Only claude accepts arguments after --")
        return dispatch(args, extra)
    except (ValueError, KeyError, TypeError, OSError, ContractError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if args.desktop:  # No console to print to.
            show_message(str(exc), error=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
