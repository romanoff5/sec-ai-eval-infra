"""Offline bootstrap template and watchdog tests; no AWS, Docker or root required."""
import os
import pathlib
import re
import shutil
import subprocess
import unittest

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
}


def render():
    template = (ROOT / "bootstrap.sh.tftpl").read_text(encoding="utf-8")
    # Only the simple interpolations in this template are supported here.
    pattern = r"(?<!\$)\$\{([a-z_0-9]+)\}"
    rendered = re.sub(pattern, lambda m: VALUES[m.group(1)], template)
    return rendered.replace("$" + "$" + "{", "$" + "{").replace("%%{", "%{")


class BootstrapTests(unittest.TestCase):
    def test_template_binding(self):
        template = (ROOT / "bootstrap.sh.tftpl").read_text(encoding="utf-8")
        main = (ROOT / "main.tf").read_text(encoding="utf-8")
        keys = set(re.findall(r"(?<!\$)\$\{([a-z_0-9]+)\}", template))
        self.assertEqual(keys, set(VALUES))
        for key in keys:
            self.assertRegex(main, rf"\b{key}\s*=")

    def test_reasoning_mode_reaches_llama_server(self):
        # llama.cpp b12855: "off" sets enable_thinking=false; live checks then passed without a stream shim.
        rendered = render()
        self.assertIn("--jinja --reasoning off", rendered)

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
        scripts = [rendered]
        for marker in ("PREPARE", "READY", "WATCHDOG", "SPOT"):
            scripts.append(re.search(
                rf"<<'{marker}'\n(.*?)\n{marker}\n", rendered, re.S
            ).group(1))
        for script in scripts:
            # Bytes, not text: Windows text-mode pipes would translate LF to CRLF.
            subprocess.run([bash, "-n"], input=script.encode("utf-8"), check=True)

    def test_guardrails_present(self):
        rendered = render()
        self.assertIn("OnBootSec=8h", rendered)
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
        self.assertLess(len(rendered.encode("utf-8")), 16384)
        self.assertIn("Unexpected files under unmounted /models", rendered)
        self.assertIn("--log-opt max-size=10m", rendered)
        # The API has no key: do not let arbitrary web pages reach it through the tunnel.
        self.assertIn("--cors-origins localhost --no-ui --no-slots", rendered)
        self.assertIn("partial_size >= size", rendered)


if __name__ == "__main__":
    unittest.main()
