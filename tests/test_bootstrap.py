"""Offline bootstrap template and watchdog tests; no AWS, Docker or root required."""
import base64
import gzip
import hashlib
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import chat_template

ROOT = pathlib.Path(__file__).resolve().parents[1]


def bash_path():
    """Resolve a native bash. WSL's System32 launcher is a different OS and is refused."""
    configured = os.environ.get("SEC_AI_BASH")
    if configured:
        return configured
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            exec_path = subprocess.run([git, "--exec-path"], capture_output=True, text=True).stdout.strip()
            if exec_path:
                candidate = pathlib.Path(exec_path).parents[2] / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
        found = shutil.which("bash")
        if found and re.search(r"[\\/](system32|syswow64)[\\/]bash\.exe$", found, re.I):
            return None
        return found
    return shutil.which("bash")
VALUES = {
    "volume_id": "vol-0123456789abcdef0",
    "model_filename": "a" * 64 + ".gguf",
    "model_alias": "local-" + "a" * 64 + "-c32768",
    "min_host_ram_mib": "40960",
    "min_gpu_vram_mib": "4096",
    "model_downloads": " ".join(("a" * 64, "29120000000", "a" * 64 + ".gguf",
                                 "https://huggingface.co/example/mock/resolve/" + "a" * 40 + "/model.gguf")),
    "image": "ghcr.io/ggml-org/llama.cpp@sha256:" + "a" * 64,
    "context_size": "32768",
    "gpu_layers": "auto",
    "max_runtime_hours": "8",
    "idle_timeout_minutes": "30",
    "session_idle_minutes": "120",
    "reasoning": "off",
    "server_flags": " ".join(json.loads((ROOT / "models/server-flags.json").read_text(encoding="utf-8"))),
    "chat_template": (ROOT / "chat_template.py").read_text(encoding="utf-8"),
}
SPLIT = {"prepare": "prepare.sh.tftpl"}  # Compressed inside the user data, so rendered separately.


def without_comments(script):
    """The same expression as in main.tf."""
    return re.sub(r"\n *# [^\n]*", "", script)


def render(name="bootstrap.sh.tftpl"):
    template = (ROOT / name).read_text(encoding="utf-8")
    # Unescape first: values are inserted as they are, like Terraform does. Only simple
    # interpolations are supported here.
    def value(m):
        if m.group(0) == "$" + "$" + "{":
            return "$" + "{"
        if m.group(1) in SPLIT:
            data = gzip.compress(without_comments(render(SPLIT[m.group(1)])).encode("utf-8"), mtime=0)
            return base64.b64encode(data).decode("ascii")
        return VALUES[m.group(1)]
    return re.sub(r"\$\$\{|\$\{([a-z_0-9]+)\}", value, template.replace("%%{", "%{"))


class BootstrapTests(unittest.TestCase):
    def test_template_binding(self):
        main = (ROOT / "main.tf").read_text(encoding="utf-8")
        used = set()
        for name in ("bootstrap.sh.tftpl", "prepare.sh.tftpl"):
            keys = set(re.findall(r"(?<!\$)\$\{([a-z_0-9]+)\}", (ROOT / name).read_text(encoding="utf-8")))
            call = main[main.index(f'/{name}", {{'):]
            bound = set(re.findall(r"^    ([a-z_0-9]+)\s*=", call[:call.index("\n  })")], re.M))
            self.assertEqual(keys, bound, name)
            used |= keys
        self.assertEqual(used, set(VALUES) | set(SPLIT))

    def test_prepare_script_is_unpacked_after_the_shutdown_guards(self):
        rendered = render()
        start = rendered.index("base64 -d <<'PREPARE'")
        for guard in ("systemctl --no-block poweroff || true' ERR", "enable --now local-llm-deadline.timer"):
            self.assertLess(rendered.index(guard), start)
        block = rendered[start:rendered.index("\nPREPARE\n", start) + len("\nPREPARE\n")]
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "s.sh").write_bytes(("set -Eeuo pipefail\n" + block.replace("/opt/local-llm/", "./")).encode())
            subprocess.run([bash_path(), "./s.sh"], cwd=tmp, check=True, timeout=60)
            unpacked = (pathlib.Path(tmp) / "prepare.sh").read_bytes().decode()
        full = render("prepare.sh.tftpl")
        self.assertIn(r'base64gzip(replace(local.prepare, "/\\n *# [^\\n]*/", ""))', (ROOT / "main.tf").read_text(encoding="utf-8"))
        # Only whole comment lines are missing.
        self.assertEqual(unpacked.splitlines(), [line for line in full.splitlines() if not re.match(r" *# ", line)])
        self.assertLess(len(unpacked), len(full))

    def test_user_data_fits_the_largest_split_model(self):
        # Checksums do not compress; everything else in these lines repeats.
        line = "{} 49392123904 " + "b" * 64 + "-00001-of-00016.gguf https://huggingface.co/unsloth/Some-Long-Model-Name-GGUF/resolve/" + "c" * 40 + "/UD-Q4_K_M/Some-Long-Model-Name-UD-Q4_K_M-{:05d}-of-00016.gguf"
        lines = "\n".join(line.format(hashlib.sha256(bytes([n])).hexdigest(), n) for n in range(1, 17))
        with patch.dict(VALUES, model_downloads=lines):
            self.assertLess(len(render().encode("utf-8")), 16384)

    def test_chat_template_step(self):
        """The template step of prepare.sh, run with a synthetic model."""
        script = render("prepare.sh.tftpl")
        step = script[script.index("t=/opt/local-llm/template"):script.index('wait "$image_pull"')]
        for template, expected in (("x " + chat_template.EFFORT_RULE, "TEMPLATE_ARGS=--chat-template-file /template/chat.jinja\n"),
                                   ("plain", "TEMPLATE_ARGS=\n"), (None, "TEMPLATE_ARGS=\n")):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                (root / "models").mkdir()
                data = template.encode() if template else b""
                entry = struct.pack("<Q", len(chat_template.KEY)) + chat_template.KEY + struct.pack("<IQ", 8, len(data)) + data
                (root / "models" / VALUES["model_filename"]).write_bytes((b"GGUF" if template else b"BAD!") + entry)
                text = step.replace("/opt/local-llm", "./opt").replace("/models/", "./models/")
                text = "set -euo pipefail\ncontainer_mib=41000\nlogger() { echo \"$@\" >> log; }\npython3() { \"$PY\" \"$@\"; }\n" + text
                (root / "s.sh").write_bytes(text.encode("utf-8"))
                done = subprocess.run([bash_path(), "./s.sh"], cwd=tmp, env=dict(os.environ, PY=sys.executable), capture_output=True, text=True, timeout=60)
                # Even an unreadable model must not fail this step: that would end a paid session.
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((root / "opt/template/server.env").read_text(), expected + "MEMORY_ARGS=--memory 41000m\n")
                self.assertEqual((root / "log").exists(), template is None)
        unit = render()
        self.assertIn("EnvironmentFile=/opt/local-llm/template/server.env", unit)
        self.assertRegex(unit, r"-v /opt/local-llm/template:/template:ro .* --reasoning off \$TEMPLATE_ARGS\n")

    def test_container_is_restricted(self):
        run = re.search(r"^ExecStart=/usr/bin/docker run (.*)$", render(), re.M).group(1)
        options = run[:run.index(VALUES["image"])]
        for option in ("--user 65534:65534", "--read-only", "--tmpfs /tmp:size=64m,noexec,nosuid", "--cap-drop ALL",
                       "--security-opt no-new-privileges", "$MEMORY_ARGS", "-v /models:/models:ro", "-p 127.0.0.1:8080:8080"):
            self.assertIn(option, options)

    def prepare_step(self, first, last, stubs, **values):
        """Run part of prepare.sh with stand-in commands; returns (exit code, output, recorded calls)."""
        with patch.dict(VALUES, values):
            script = render("prepare.sh.tftpl")
        step = script[script.index(first):script.index(last)].replace("/var/lib/local-llm/", "./").replace("/proc/meminfo", "./meminfo")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "meminfo").write_text("MemAvailable: 31457280 kB\n")
            (root / "s.sh").write_bytes(("set -euo pipefail\n" + stubs + "\n" + step + '\necho "limit ${container_mib:-none}"\n').encode("utf-8"))
            done = subprocess.run([bash_path(), "./s.sh"], cwd=tmp, capture_output=True, text=True, timeout=60)
            calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
            return done.returncode, done.stdout, calls

    def test_nothing_is_installed_at_launch(self):
        self.assertNotRegex(render("prepare.sh.tftpl"), r"apt-get|gpg |add-apt|pip ")
        stub = 'command() { [[ "$2" != %s ]]; }'
        code, out, _ = self.prepare_step("for tool in docker", "# Ubuntu's daily upgrade", stub % "nvidia-ctk")
        self.assertEqual((code, out), (1, "The AMI has no nvidia-ctk; use a reviewed AMI that includes it\n"))
        self.assertEqual(self.prepare_step("for tool in docker", "# Ubuntu's daily upgrade", stub % "nothing")[0], 0)

    def test_memory_limit_and_blocked_connections(self):
        first, last = "nvidia-smi\necho", "# One line per file"
        stubs = """nvidia-smi() { case "$*" in *driver*) echo 595.10;; *memory.free*) echo 32000;; esac; }
docker() { echo 'Docker version 29.1'; }
nvidia-ctk() { [[ "$1" != --version ]] || printf 'NVIDIA Container Toolkit CLI version 1.18\\ncommit: x\\n'; }
systemctl() { echo "systemctl $*" >> calls; }
iptables() { echo "iptables $*" >> calls; }"""
        code, out, calls = self.prepare_step(first, last, stubs, min_host_ram_mib="16035")
        self.assertEqual(code, 0)
        self.assertIn("Driver 595.10; Docker version 29.1; NVIDIA Container Toolkit CLI version 1.18\n", out)
        self.assertIn("limit 29696", out)  # 30720 MiB available, minus 1 GiB for the guest.
        # Docker rebuilds its chains on a restart, so the rules must come after it.
        self.assertEqual(calls, ["systemctl enable docker", "systemctl restart docker",
                                 "iptables -I DOCKER-USER -i docker0 -m conntrack --ctstate NEW -j DROP",
                                 "iptables -I INPUT -i docker0 -m conntrack --ctstate NEW -j DROP"])
        # Never below what the profile was reviewed for.
        self.assertIn("limit 30500", self.prepare_step(first, last, stubs, min_host_ram_mib="30500")[1])
        # A rule that cannot be set stops the launch.
        broken = stubs + "\niptables() { return 1; }"
        self.assertNotEqual(self.prepare_step(first, last, broken, min_host_ram_mib="16035")[0], 0)

    def test_image_download_runs_beside_the_model_check(self):
        script = render("prepare.sh.tftpl")
        start, wait = script.index("image_pull=$!"), script.index('wait "$image_pull"')
        self.assertLess(script.index("-i docker0"), start)  # Docker's restart would interrupt the download.
        self.assertTrue(start < script.index("verify_model()") < wait)
        lines = script[script.index("{ docker image inspect"):start] + "image_pull=$!\necho checking\n" + script[wait:]
        for pull, expected in (("return 0", (0, "checking\n")),
                               ("return 1", (1, "checking\nThe container image could not be downloaded\n"))):
            stub = f'docker() {{ [[ "$1" == pull ]] || return 1; {pull}; }}\n'
            done = subprocess.run([bash_path(), "-c", "set -euo pipefail\n" + stub + lines], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stdout), expected)

    def test_reasoning_mode_reaches_llama_server(self):
        # llama.cpp b12855: "off" sets enable_thinking=false; live checks then passed without a stream shim.
        rendered = render()
        self.assertIn("--reasoning off $TEMPLATE_ARGS", rendered)

    def test_user_data_line_endings_enforced(self):
        # Windows checkouts with core.autocrlf=true produced a CRLF template; CRLF user data
        # never executes, so no guest deadline/idle/Spot handler would be armed.
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        self.assertIn("*.tftpl text eol=lf", attributes)
        main = (ROOT / "main.tf").read_text(encoding="utf-8")
        self.assertRegex(main, r'bootstrap = replace\(templatefile\("\$\{path\.module\}/bootstrap\.sh\.tftpl"')
        self.assertIn('}), "\\r\\n", "\\n")', main)
        self.assertIn('!strcontains(local.bootstrap, "\\r")', main)

    def test_shell_syntax(self):
        bash = bash_path()
        self.assertIsNotNone(bash, "Git Bash/bash is required for offline validation (set SEC_AI_BASH)")
        rendered = render()
        scripts = [rendered, render("prepare.sh.tftpl")]
        for marker in ("READY", "REPORT", "WATCHDOG", "SPOT"):
            scripts.append(re.search(
                rf"<<'{marker}'\n(.*?)\n{marker}\n", rendered + scripts[1], re.S
            ).group(1))
        for script in scripts:
            # Bytes, not text: Windows text-mode pipes would translate LF to CRLF.
            subprocess.run([bash, "-n"], input=script.encode("utf-8"), check=True)

    def test_guardrails_present(self):
        self.assertLess(len(render().encode("utf-8")), 16384)
        rendered = render() + render("prepare.sh.tftpl")
        self.assertIn("OnBootSec=8h", rendered)
        self.assertIn("\nkill -s RTMIN+21 1\n", rendered)  # Keeps the console free for the shutdown reason.
        self.assertIn("TimeoutStartSec=90min", rendered)
        self.assertIn("OnFailure=local-llm-terminate.service", rendered)
        self.assertIn("sha256sum --check --status", rendered)
        self.assertIn("127.0.0.1:8080:8080", rendered)
        self.assertIn("idle_limit=30", rendered)
        # Full-offload host sizing assumes mmap'd weights (llama.cpp default).
        self.assertNotIn("--no-mmap", rendered)
        self.assertNotIn("--mlock", rendered)
        self.assertIn("pgrep -f ssm-session-worker >/dev/null 2>&1; then limit=120; fi", rendered)
        self.assertIn("TimeoutStartSec=15min", rendered)
        self.assertIn("OnUnitInactiveSec=5s", rendered)
        self.assertIn("e2fsck -p", rendered)
        self.assertIn("Wrong volume mounted at /models", rendered)
        self.assertIn("X-aws-ec2-metadata-token", rendered)
        self.assertIn("Actual available memory below reviewed sizing thresholds", rendered)
        self.assertIn("Insufficient free model disk space", rendered)
        self.assertIn("--alias local-" + "a" * 64 + "-c32768", rendered)
        self.assertIn("Unexpected files under unmounted /models", rendered)
        self.assertIn("--log-opt max-size=10m", rendered)
        # The API has no key: do not let arbitrary web pages reach it through the tunnel.
        self.assertIn("--cors-origins localhost --no-ui --no-slots", rendered)
        self.assertIn("partial_size >= size", rendered)


if __name__ == "__main__":
    unittest.main()
