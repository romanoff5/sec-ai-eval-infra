"""Workstation mode: model store, web tools, identity separation and operator commands. Offline."""
import contextlib
import hashlib
import http.server
import io
import json
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch

import chat_template
import model_store
import web_tools
from api_contract import identity
from local_api import ContractError
from model_manager import artifact_id, estimate, terraform_vars, validate
from test_compatibility import CTX, SHA, fake_api
from test_launch_stabilization import ROOT, function
from test_split_models import PROFILE, manifest


class Response(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status, self.headers = status, headers or {}


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = pathlib.Path(temp.name) / "models"
        self.data = [b"GGUF" + bytes([n]) * 5000 for n in (1, 2)]
        hashes = [hashlib.sha256(d).hexdigest() for d in self.data]
        self.profile = {
            "model_url": "https://huggingface.co/x/y/resolve/" + "a" * 40 + "/Q4/m-00001-of-00002.gguf",
            "model_sha256": artifact_id(hashes), "model_size_bytes": sum(map(len, self.data)),
            "model_parts": [{"sha256": h, "size_bytes": len(d)} for h, d in zip(hashes, self.data)]}
        self.requests = []

    def opener(self, honour_range=True):
        def opened(url, offset):
            self.requests.append((url.rsplit("/", 1)[1], offset))
            data = self.data[0 if "-00001-" in url else 1]
            if offset and honour_range:
                return Response(data[offset:], 206, {"Content-Range": f"bytes {offset}-{len(data) - 1}/{len(data)}"})
            return Response(data)
        return opened

    def fetch(self, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return model_store.fetch(model_store.files(self.profile), self.cache, free=10**12, **kwargs)

    def test_fetch_then_offline(self):
        self.assertEqual(self.fetch(opener=self.opener()), 2)
        names = sorted(p.name for p in self.cache.iterdir())
        sha = self.profile["model_sha256"]
        self.assertEqual(names, [f"{sha}-0000{n}-of-00002.gguf" for n in (1, 2)])
        self.assertEqual(self.fetch(opener=None), 0)  # Cached: the network is never touched.

    def test_resume_and_restart(self):
        for honour in (True, False):
            with self.subTest(honour=honour):
                shutil.rmtree(self.cache, ignore_errors=True)
                self.cache.mkdir()
                self.requests.clear()
                first = model_store.files(self.profile)[0]
                (self.cache / (first["name"] + ".part")).write_bytes(self.data[0][:1234])
                (self.cache / (first["name"] + ".part.sha256")).write_text(first["sha256"] + "\n")
                self.assertEqual(self.fetch(opener=self.opener(honour)), 2)
                self.assertEqual(self.requests[0][1], 1234)
                self.assertEqual((self.cache / first["name"]).read_bytes(), self.data[0])

    def test_bad_content_is_not_kept(self):
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.fetch(opener=lambda url, offset: Response(b"GGUF" + b"x" * 5000))
        self.assertEqual(list(self.cache.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "more data"):
            self.fetch(opener=lambda url, offset: Response(b"GGUF" + b"x" * 9000))

    def test_corrupt_cache_and_full_disk(self):
        self.fetch(opener=self.opener())
        entries = model_store.files(self.profile)
        (self.cache / entries[1]["name"]).write_bytes(b"GGUF" + b"z" * 5000)
        with self.assertRaisesRegex(ValueError, "failed verification"):
            self.fetch(opener=None)
        (self.cache / entries[1]["name"]).unlink()
        with self.assertRaisesRegex(ValueError, "disk space"):
            model_store.fetch(entries, self.cache, opener=None, free=model_store.RESERVE)

    def test_profile_mismatch_rejected(self):
        for change in (lambda p: p["model_parts"].reverse(), lambda p: p.pop("model_parts"),
                       lambda p: p.update(model_url="http://example.com/m-00001-of-00002.gguf"),
                       lambda p: p.update(model_size_bytes=1)):
            bad = json.loads(json.dumps(self.profile))
            change(bad)
            with self.assertRaises(ValueError):
                model_store.files(bad)

    def test_https_only_redirects(self):
        with self.assertRaises(ValueError):
            model_store.HttpsOnly().redirect_request(None, None, 302, "", {}, "http://example.com/")

    def test_runtime_is_checked_and_unpacked(self):
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w") as z:
            z.writestr("llama-server.exe", b"synthetic")
        spec = {"build": "b1", "files": [{"name": "r.zip", "url": "https://x/r.zip", "sha256": hashlib.sha256(blob.getvalue()).hexdigest()}]}
        home = self.cache.parent
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "integrity"):
                model_store.runtime(home, spec, lambda u, o: Response(b"wrong"))
            folder, count = model_store.runtime(home, spec, lambda u, o: Response(blob.getvalue()))
        self.assertEqual(((folder / "llama-server.exe").read_bytes(), count), (b"synthetic", 1))
        self.assertEqual(model_store.runtime(home, spec, None)[1], 0)


class LocalOnlyManifestTests(unittest.TestCase):
    def test_export_without_aws_image(self):
        m = manifest()
        del m["image"]
        with self.assertRaises(ValueError):
            validate(m)
        m["local_only"] = True
        data = terraform_vars(m, estimate(m, PROFILE, 61440, 49152, 200))
        self.assertTrue(data["local_only"])
        self.assertNotIn("llama_image", data)
        with self.assertRaises(ValueError):
            terraform_vars(m, estimate(m, PROFILE, 61440, 49152, 200), instance_type="g7.4xlarge")
        with self.assertRaises(ValueError):
            validate(dict(manifest(), local_only=True))


class IdentityTests(unittest.TestCase):
    def test_modes_are_never_interchangeable(self):
        local = f"workstation-{SHA}-c{CTX}"

        def server(alias, path):
            api = fake_api()
            api.get.side_effect = [{"status": "ok"}, {"data": [{"id": alias}]},
                                   {"model_path": path, "total_slots": 1, "default_generation_settings": {"n_ctx": CTX}}]
            return api
        windows = f"C:\\Users\\me\\models\\{SHA}-00001-of-00002.gguf"
        self.assertEqual(identity(server(local, windows), SHA, CTX, "workstation"), local)
        for api, prefix in ((server(f"local-{SHA}-c{CTX}", f"/models/{SHA}.gguf"), "workstation"),
                            (server(local, windows), "local"),
                            (server(local, "C:\\models\\other.gguf"), "workstation")):
            with self.assertRaises(ContractError):
                identity(api, SHA, CTX, prefix)


class WebToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                pages = {"/search": ("application/json", json.dumps({"results": [
                             {"title": f"T{n}", "url": f"https://e/{n}", "content": "c"} for n in range(30)]})),
                         "/page": ("text/html; charset=utf-8", "<html><head><title>Ti</title><style>no</style></head><body>"
                                   "<nav>menu</nav><p>Hello   \u017b</p><script>bad()</script><p>World</p></body></html>"),
                         "/long": ("text/plain", "x" * 45000)}
                kind, text = pages.get(self.path.split("?")[0], (None, ""))
                self.send_response(200 if kind else 404)
                self.send_header("Content-Type", kind or "text/plain")
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *args):
                pass
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_protocol_over_stdio(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fetch", "arguments": {"url": self.base + "/page"}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "nope"}]
        out = subprocess.run([sys.executable, str(ROOT / "web_tools.py"), "--search-url", self.base],
                             input="".join(json.dumps(r) + "\n" for r in requests).encode(), capture_output=True, timeout=30)
        self.assertNotIn(b"\r", out.stdout)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["search", "fetch"])
        text = replies[2]["result"]["content"][0]["text"]
        self.assertIn("Title: Ti", text)
        self.assertIn("Hello \u017b", text)
        for hidden in ("menu", "bad()", "no<"):
            self.assertNotIn(hidden, text)
        self.assertEqual(replies[3]["error"]["code"], -32601)

    def test_search_and_paging(self):
        self.assertEqual(web_tools.search(self.base, "q", 3).count("https://e/"), 3)
        first = web_tools.fetch(self.base + "/long")
        self.assertIn("offset=20000 of 45000", first)
        self.assertNotIn("Truncated", web_tools.fetch(self.base + "/long", 40000))

    def test_errors_are_reported_to_the_model(self):
        for args in ({"url": self.base + "/missing"}, {"url": "file:///etc/passwd"}, {}):
            self.assertTrue(web_tools.call("", "fetch", args)["isError"])
        self.assertTrue(web_tools.call("", "search", {"query": "q"})["isError"])  # No search service configured.


class ChatTemplateTests(unittest.TestCase):
    TEMPLATE = ("{%- if x -%}\n" + chat_template.CONTENT_RULE + " ~ item) -}}\n            {%- endif -%}\n{%- endif -%}\n"
                "{{- " + chat_template.EFFORT_RULE + " with') -}}\n")

    @staticmethod
    def gguf(template, version=3):
        text = lambda value: struct.pack("<Q", len(value.encode())) + value.encode()
        pairs = [text("general.architecture") + struct.pack("<I", 8) + text("qwen"),
                 text("a.count") + struct.pack("<II", 4, 7), text("a.flag") + struct.pack("<I?", 7, True),
                 text("tokenizer.tokens") + struct.pack("<IIQ", 9, 8, 2) + text("a") + text("bc"),
                 text("tokenizer.types") + struct.pack("<IIQ", 9, 5, 3) + struct.pack("<3i", 1, 2, 3)]
        if template is not None:
            pairs.append(text(chat_template.KEY) + struct.pack("<I", 8) + text(template))
        return b"GGUF" + struct.pack("<IQQ", version, 0, len(pairs)) + b"".join(pairs)

    def run_main(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sha = hashlib.sha256(data).hexdigest()
            (root / f"{sha}.gguf").write_bytes(data)
            (root / "p.json").write_text(json.dumps({"model_sha256": sha, "model_size_bytes": len(data),
                "model_url": "https://huggingface.co/x/y/resolve/" + "a" * 40 + "/m.gguf"}), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = chat_template.main(["--profile", str(root / "p.json"), "--cache", tmp, "--out", str(root / "t.jinja")])
            written = (root / "t.jinja").read_bytes().decode() if (root / "t.jinja").exists() else None
        return code, out.getvalue(), written

    def test_known_rules_are_adjusted(self):
        code, out, written = self.run_main(self.gguf(self.TEMPLATE))
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["template"].endswith("t.jinja"))
        self.assertTrue(written.startswith(chat_template.EFFORT_FIX))
        self.assertLess(written.index("'tool_reference'"), written.index("Unexpected content part type"))
        # Nothing else changed.
        self.assertEqual(written.replace(chat_template.EFFORT_FIX, "").replace(chat_template.CONTENT_FIX, ""), self.TEMPLATE)
        self.assertIsNone(chat_template.adjust("{{ messages }}"))

    def test_other_models_keep_their_template(self):
        for template in ("{{ messages }}", None):
            code, out, written = self.run_main(self.gguf(template))
            self.assertEqual((code, json.loads(out)["template"], written), (0, None, None))

    def test_damaged_header_stops_the_start(self):
        good = self.gguf(self.TEMPLATE)
        for bad in (good[:200], self.gguf("x", version=99), b"NOPE" + good[4:]):
            code, _, written = self.run_main(bad)
            self.assertEqual((code, written), (1, None))
        text = (ROOT / "llm-local.ps1").read_text(encoding="utf-8")
        start = text[text.index("function Invoke-Start("):text.index("function Invoke-Stop(")]
        self.assertLess(start.index("$Store verify"), start.index("chat_template.py"))
        self.assertLess(start.index("Could not read the chat template"), start.index("Start-Process -FilePath"))


class OperatorTests(unittest.TestCase):
    def test_no_aws_or_terraform_path(self):
        code = "\n".join(line for line in (ROOT / "llm-local.ps1").read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"(?mi)^\s*(\$\w+\s*=\s*)?(aws|terraform)\s")
        self.assertNotRegex(code, r"connect\.ps1|start-session|llm\.ps1'")

    def test_client_requests_no_effort_when_thinking_is_off(self):
        text = (ROOT / "claude-local.ps1").read_text(encoding="utf-8")
        block = text[text.index("if ($reasoning -eq 'off') {"):text.index("# Pure verdict (unit-tested)")]
        self.assertIn("$settings.CLAUDE_CODE_EFFORT_LEVEL = 'unset'", block)
        self.assertIn("$settings.MAX_THINKING_TOKENS = '0'", block)
        self.assertGreater(text.index("foreach ($key in $settings.Keys)"), text.index(block))

    def test_firewall_and_evidence_still_required_for_aws(self):
        text = (ROOT / "claude-local.ps1").read_text(encoding="utf-8")
        self.assertIn("$strict = -not $LocalState -or $Isolated", text)
        self.assertEqual(text.count("if ($strict) { $null = Assert-ClaudeFirewall $claudeExe }"), 2)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
    def test_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = pathlib.Path(tmp) / "state.json"
            good = {"schema_version": 1, "mode": "workstation", "process_id": 1, "started_utc": "2026-12-23T10:00:00.1234567Z",
                    "sha256": SHA, "context": 131072, "alias": f"workstation-{SHA}-c131072", "build": "b", "reasoning": "off", "port": 8081}
            state.write_text(json.dumps(good), encoding="utf-8")
            script = "\n".join([
                "$ErrorActionPreference = 'Stop'", "$Build = 'b1'",
                f". '{(ROOT / 'client-limits.ps1').as_posix()}'", f". '{(ROOT / 'runtime-identity.ps1').as_posix()}'",
                function("llm-local.ps1", "Get-LocalVerdicts"), "function Get-LocalReasoning($p) { if ($p.reasoning) { $p.reasoning } else { 'off' } }", function("llm-local.ps1", "Get-LocalServerArgs"),
                "function terraform { throw 'TERRAFORM' }", "function aws { throw 'AWS' }", """
$profile1 = '{"local_only":true,"context_size":131072,"model_size_bytes":35000000000,"min_gpu_vram_mib":4096,"min_host_ram_mib":32000,"gpu_layers":"auto","reasoning":"off"}' | ConvertFrom-Json
$facts = [pscustomobject]@{ GpuCount=1; GpuFreeMib=6000; RamTotalMib=48000; RamFreeMib=40000; RuntimePresent=$true; MissingFiles=0; PortFree=$true }
($(Get-LocalVerdicts $profile1 $facts $false) | Where-Object Status -ne 'PASS' | Measure-Object).Count
$facts.RamFreeMib = 9000; $facts.MissingFiles = 1; $facts.GpuFreeMib = 100
(Get-LocalVerdicts $profile1 $facts $false | Where-Object Status -ne 'PASS' | ForEach-Object { $_.Check + '=' + $_.Status }) -join ' '
(Get-LocalServerArgs $profile1 'C:\\m.gguf' 8081 'al' @('--threads','8')) -join ' '
""", f"$id = Get-RuntimeIdentity 'x' '{state.as_posix()}'", """
"$($id.Mode) $($id.Port) $($id.StartedUtc)"
function Get-Process { [pscustomobject]@{ ProcessName = 'llama-server'; StartTime = [datetime]::Parse('2026-12-23T10:00:00.1234567Z', $null, 'RoundtripKind') } }
$script:owner = 1
function Get-NetTCPConnection { [pscustomobject]@{ OwningProcess = $script:owner; LocalAddress = '127.0.0.1' } }
Assert-LocalServer $id; 'OWNED'
$script:owner = 2; try { Assert-LocalServer $id } catch { $_.Exception.Message }
function Get-Process { }
try { Assert-LocalServer $id } catch { 'STOPPED' }
"""])
            path = pathlib.Path(tmp) / "t.ps1"
            path.write_bytes(script.encode("utf-8"))
            out = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(path)], capture_output=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr.decode(errors="replace"))
        lines = out.stdout.decode().splitlines()
        self.assertEqual(lines[0], "0")
        self.assertEqual(lines[1], "gpu=FAIL memory_free=WARN model_files=FAIL")
        self.assertIn("--host 127.0.0.1 --port 8081", lines[2])
        self.assertTrue(lines[2].endswith("--jinja --reasoning off --offline --threads 8"))
        self.assertEqual(lines[3:], ["workstation 8081 2026-12-23T10:00:00.1234567Z", "OWNED", "Port 8081 is used by another program", "STOPPED"])

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
    def test_desktop_config(self):
        script = "\n".join([function("llm-local.ps1", "Get-DesktopConfig"),
            f"$p = [pscustomobject]@{{ model_sha256 = '{SHA}'; context_size = 196608 }}",
            "foreach ($url in 'http://127.0.0.1:8888', '') {",
            "Get-DesktopConfig $p 'm-192k' 8081 'C:\\py.exe' 'C:\\w.py' $url | ConvertTo-Json -Depth 6 -Compress }"])
        out = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr.decode(errors="replace"))
        first, second = map(json.loads, out.stdout.decode().splitlines())
        self.assertEqual(first["inferenceGatewayBaseUrl"], "http://127.0.0.1:8081")
        # The name must be the alias that `start` gives the server.
        self.assertEqual([m["name"] for m in first["inferenceModels"]], [f"workstation-{SHA}-c196608"])
        self.assertEqual(first["managedMcpServers"][0]["args"][1:], ["--search-url", "http://127.0.0.1:8888"])
        self.assertEqual(len(second["managedMcpServers"][0]["args"]), 1)
        self.assertIs(first["toolSearchEnabled"], False)

    def test_server_flags_match_the_aws_deployment(self):
        unit = (ROOT / "bootstrap.sh.tftpl").read_text(encoding="utf-8")
        local = (ROOT / "llm-local.ps1").read_text(encoding="utf-8")
        for flags in ("--cors-origins localhost --no-ui --no-slots", "--parallel 1", "--metrics --flash-attn on",
                      "--cache-type-k q8_0 --cache-type-v q8_0"):
            self.assertIn(flags, unit)
            self.assertIn("'" + flags.replace(" ", "','") + "'", local)


if __name__ == "__main__":
    unittest.main()
