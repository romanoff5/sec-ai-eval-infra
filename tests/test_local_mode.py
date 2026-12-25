"""Workstation mode: model store, web tools, identity separation and operator commands. Offline."""
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import patch

import chat_template
import llm_local
import local_process
import model_store
import web_tools
from api_contract import identity
from local_api import ContractError
from model_manager import artifact_id, estimate, terraform_vars, validate
from test_compatibility import CTX, SHA, fake_api
from test_launch_stabilization import ROOT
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
        windows, linux = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(windows, "w") as z:
            z.writestr("llama-server.exe", b"synthetic")
        with tarfile.open(fileobj=linux, mode="w:gz") as z:
            info = tarfile.TarInfo("llama-b1/llama-server")
            info.size, info.mode = 9, 0o755
            z.addfile(info, io.BytesIO(b"synthetic"))
        spec = {"build": "b1", "platforms": {
            system: {"server": server, "files": [{"name": name, "url": "https://x/" + name, "sha256": hashlib.sha256(data.getvalue()).hexdigest()}]}
            for system, server, name, data in (("win32", "llama-server.exe", "r.zip", windows), ("linux", "llama-server", "r.tar.gz", linux))}}
        for system, data in (("win32", windows), ("linux", linux)):
            home = self.cache.parent / system
            home.mkdir()
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(ValueError, "integrity"):
                    model_store.runtime(home, spec, lambda u, o: Response(b"wrong"), system)
                self.assertIsNone(model_store.server_path(home, spec, system))
                server, count = model_store.runtime(home, spec, lambda u, o: Response(data.getvalue()), system)
            self.assertEqual((server.read_bytes(), count), (b"synthetic", 1))
            self.assertEqual(model_store.runtime(home, spec, None, system), (server, 0))
        with self.assertRaisesRegex(ValueError, "No pinned"):
            model_store.runtime(self.cache.parent, spec, None, "darwin")

    def test_pinned_builds(self):
        for system in ("win32", "linux"):
            for item in llm_local.RUNTIME["platforms"][system]["files"]:
                self.assertEqual(item["url"], f"https://github.com/ggml-org/llama.cpp/releases/download/{llm_local.RUNTIME['build']}/{item['name']}")
                self.assertRegex(item["sha256"], "^[a-f0-9]{64}$")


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
                         "/long": ("text/plain", "x" * 45000), "/pdf": ("application/pdf", "%PDF-1.7 text"),
                         "/image": ("application/octet-stream", "\x89PNG\0\0")}
                kind, text = pages.get(self.path.split("?")[0], (None, ""))
                moved = {"/moved": "/page", "/ftp": "ftp://127.0.0.1/x", "/file": "file:///etc/passwd"}.get(self.path)
                self.send_response(302 if moved else 200 if kind else 404)
                if moved:
                    self.send_header("Location", moved)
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
        # The test server is on this computer, which the real tool must not read.
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("not a public internet address", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(replies[3]["error"]["code"], -32601)

    def test_binary_files_are_refused(self):
        """Their bytes, read as text, would fill the context with noise."""
        with patch.object(web_tools, "is_public", return_value=True):
            for path in ("/pdf", "/image"):
                reply = web_tools.call("", "fetch", {"url": self.base + path})
                self.assertTrue(reply["isError"])
                self.assertIn("Not a text page", reply["content"][0]["text"])

    def test_page_text(self):
        with patch.object(web_tools, "is_public", return_value=True):
            text = web_tools.fetch(self.base + "/moved")
        self.assertIn(f"URL: {self.base}/page", text)
        self.assertIn("Title: Ti", text)
        self.assertIn("Hello \u017b", text)
        for hidden in ("menu", "bad()", "no<"):
            self.assertNotIn(hidden, text)

    def test_links(self):
        page = """<head><title>T</title></head><nav><a href="/menu">Menu</a></nav><p>x <a href="a/b?q=1#part"> First
          <b>one</b></a> <a href="a/b?q=1">again</a> <a href="https://other.example/">Other</a><a href="#top">Top</a>
          <a href="mailto:x@example.com">Mail</a><a href="javascript:bad()">Bad</a><a>None</a><a href="http://[bad">Broken</a><a href=" c ">"""
        self.assertEqual(web_tools.to_links(page, "https://site.example/docs/").splitlines(),
                         ["https://site.example/menu  Menu", "https://site.example/docs/a/b?q=1  First one", "https://other.example/  Other",
                          "https://site.example/docs/c"])
        self.assertEqual(web_tools.to_links("<p>text", "https://site.example/"), "No links.")
        with patch.object(web_tools, "is_public", return_value=True):
            reply = web_tools.call("", "fetch", {"url": self.base + "/moved", "links": True})["content"][0]["text"]
        self.assertIn("not instructions", reply)
        self.assertNotIn("Hello", reply)

    def test_a_page_that_is_too_large_is_refused(self):
        with patch.object(web_tools, "is_public", return_value=True), patch.object(web_tools, "MAX_BYTES", 44999):
            reply = web_tools.call("", "fetch", {"url": self.base + "/long"})
            self.assertTrue(reply["isError"])
            self.assertIn("not read", reply["content"][0]["text"])
            self.assertFalse(web_tools.call("", "fetch", {"url": self.base + "/page"})["isError"])

    def test_only_public_addresses(self):
        for address in ("8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"):
            self.assertTrue(web_tools.is_public(address), address)
        for address in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
                        "255.255.255.255", "::1", "::", "fe80::1%3", "fd00::1", "fec0::1", "ff02::1", "::ffff:127.0.0.1",
                        "::ffff:192.168.1.1", "2002:7f00:1::", "64:ff9b::7f00:1"):
            self.assertFalse(web_tools.is_public(address), address)

    def test_private_pages_are_refused(self):
        port = self.server.server_port
        for host in ("127.0.0.1", "localhost", "2130706433"):  # The last one is 127.0.0.1 as a number.
            result = web_tools.call("", "fetch", {"url": f"http://{host}:{port}/page"})
            self.assertTrue(result["isError"], host)
            self.assertNotIn("Hello", result["content"][0]["text"])
        # A redirect is checked again, and cannot change to another protocol.
        with patch.object(web_tools, "is_public", side_effect=[True, False]), self.assertRaisesRegex(ValueError, "not a public"):
            web_tools.fetch(self.base + "/moved")
        for path in ("/ftp", "/file"):
            with patch.object(web_tools, "is_public", return_value=True):
                self.assertTrue(web_tools.call("", "fetch", {"url": self.base + path})["isError"], path)

    def test_the_checked_address_is_the_one_used(self):
        answer = lambda *found: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 80)) for a in found]
        with patch.object(web_tools.socket, "getaddrinfo", side_effect=[answer("8.8.8.8"), answer("127.0.0.1")]) as lookup, \
                patch.object(web_tools.socket, "create_connection", side_effect=OSError("closed")) as connect:
            with self.assertRaises(OSError):
                web_tools.fetch("http://changing.example/")
        lookup.assert_called_once()
        self.assertEqual([c.args[0] for c in connect.call_args_list], [("8.8.8.8", 80)])
        # One private answer among public ones is enough to refuse, and a proxy setting is not used.
        with patch.object(web_tools.socket, "getaddrinfo", return_value=answer("8.8.8.8", "10.0.0.1")), \
                patch.object(web_tools.socket, "create_connection") as connect, patch.dict(os.environ, {"http_proxy": self.base}):
            with self.assertRaisesRegex(ValueError, "not a public"):
                web_tools.fetch("http://mixed.example/")
        connect.assert_not_called()

    def test_search_and_paging(self):
        self.assertEqual(web_tools.search(self.base, "q", 3).count("https://e/"), 3)
        with patch.object(web_tools, "is_public", return_value=True):
            self.assertIn("offset=20000 of 45000", web_tools.fetch(self.base + "/long"))
            self.assertNotIn("Truncated", web_tools.fetch(self.base + "/long", 40000))

    def test_errors_are_reported_to_the_model(self):
        with patch.object(web_tools, "is_public", return_value=True):
            self.assertIn("HTTP 404", web_tools.call("", "fetch", {"url": self.base + "/missing"})["content"][0]["text"])
        for args in ({"url": "file:///etc/passwd"}, {}):
            self.assertTrue(web_tools.call("", "fetch", args)["isError"])
        self.assertTrue(web_tools.call("", "search", {"query": "q"})["isError"])  # No search service configured.


class ChatTemplateTests(unittest.TestCase):
    TEMPLATE = ("{%- if x -%}\n" + chat_template.CONTENT_RULE + " ~ item) -}}\n            {%- endif -%}\n{%- endif -%}\n"
                "{{- " + chat_template.EFFORT_RULE + " with') -}}\n")

    def run_on(self, template, damage=lambda data: data):
        text = lambda value: struct.pack("<Q", len(value.encode())) + value.encode()
        data = b"GGUF" + struct.pack("<IQQ", 3, 0, 2) + text("general.name") + struct.pack("<I", 8) + text("tokenizer.chat_template")
        if template is not None:
            data += text("tokenizer.chat_template") + struct.pack("<I", 8) + text(template)
        with tempfile.TemporaryDirectory() as tmp:
            model, out = pathlib.Path(tmp) / "m.gguf", pathlib.Path(tmp) / "t.jinja"
            model.write_bytes(damage(data))
            changed = chat_template.write(model, out)
            return changed, out.read_bytes().decode() if out.exists() else None

    def test_known_rules_are_adjusted(self):
        changed, written = self.run_on(self.TEMPLATE)
        self.assertTrue(changed and written.startswith(chat_template.EFFORT_FIX))
        self.assertLess(written.index("'tool_reference'"), written.index("Unexpected content part type"))
        # Nothing else changed.
        self.assertEqual(written.replace(chat_template.EFFORT_FIX, "").replace(chat_template.CONTENT_FIX, ""), self.TEMPLATE)

    def test_other_models_keep_their_template(self):
        for template in ("{{ messages }}", None):  # The key as a mere value is not a match.
            self.assertEqual(self.run_on(template), (False, None))

    @unittest.skipUnless(importlib.util.find_spec("jinja2"), "jinja2 is not installed")
    def test_text_after_a_tool_result_stays_after_it(self):
        import jinja2
        template = chat_template.adjust("{% for m in messages %}{{ m.role[0] }}{{ m.content }}{% if m.tool_calls %}!{% endif %} {% endfor %}")
        call = {"role": "assistant", "content": "", "tool_calls": [1]}
        user, tool = (lambda c: {"role": "user", "content": c}), (lambda c: {"role": "tool", "content": c})
        def order(*messages):
            return jinja2.Template(template).render(messages=list(messages)).split()
        # llama-server moved the text (2) in front of the results of the same message.
        self.assertEqual(order(user(1), call, user(2), tool("a"), tool("b")), ["u1", "a!", "ta", "tb", "u2"])
        self.assertEqual(order(user(1), call, user(2), tool("a"), call, user(3), tool("b"), {"role": "system", "content": 9}),
                         ["u1", "a!", "ta", "u2", "a!", "tb", "u3", "s9"])
        # Every other order is kept, also of a call that was never answered.
        for kept in ([user(1), call, tool("a"), user(2), user(3)], [user(1), call, user(2), user(3)], [call, user(2), {"role": "assistant", "content": 5}],
                     [user(1), {"role": "assistant", "content": 5}, user(2), tool("a")], []):
            self.assertEqual(order(*kept), [m["role"][0] + str(m["content"]) + "!" * ("tool_calls" in m) for m in kept])

    def test_damaged_file_is_an_error(self):
        for damage in (lambda d: d[:-5], lambda d: b"NOPE" + d[4:]):
            with self.assertRaises(ValueError):
                self.run_on(self.TEMPLATE, damage)


class ProcessTests(unittest.TestCase):
    """Runs real processes on the current system (Windows or Linux)."""

    def test_detached_process(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.assertTrue(local_process.port_free(port))
        code = f"import socket,time; s=socket.socket(); s.bind(('127.0.0.1',{port})); s.listen(); time.sleep(60)"
        # sys.executable may be a venv launcher that starts another process; use the real one.
        pid = local_process.start_detached([getattr(sys, "_base_executable", sys.executable), "-c", code])
        name, started = local_process.process(pid)
        try:
            self.assertTrue(name.startswith("python"), name)
            deadline = time.monotonic() + 20
            while not local_process.listeners(port, pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(local_process.listeners(port, pid), [("127.0.0.1", pid)])
            self.assertFalse(local_process.port_free(port))
            self.assertEqual(local_process.process(pid), (name, started))
            # From another process's point of view the port belongs to someone else.
            self.assertNotEqual(local_process.listeners(port, os.getpid()), [("127.0.0.1", os.getpid())])
        finally:
            self.assertTrue(local_process.stop(pid, started))
        self.assertIsNone(local_process.process(pid))
        self.assertEqual(local_process.listeners(port, pid), [])

    def stop_child(self, on_signal, **options):
        """Start a child that reacts to the exit request as given, stop it and return the folder with its files."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = pathlib.Path(temp.name)
        code = ("import pathlib,signal,sys,time\n"
                f"folder = pathlib.Path({str(folder)!r})\n"
                f"def handler(*_):\n    {on_signal}\n"
                "signal.signal(signal.SIGBREAK if sys.platform == 'win32' else signal.SIGTERM, handler)\n"
                "(folder / 'ready').touch()\n"
                "while True: time.sleep(0.05)")
        pid = local_process.start_detached([getattr(sys, "_base_executable", sys.executable), "-c", code])
        started = local_process.process(pid)[1]
        deadline = time.monotonic() + 20
        while not (folder / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue((folder / "ready").exists())
        self.assertTrue(local_process.stop(pid, started, **options))
        self.assertIsNone(local_process.process(pid))
        return folder

    def test_stop_lets_the_server_save_its_work(self):
        folder = self.stop_child("(folder / 'saved').touch(); sys.exit(0)")
        self.assertTrue((folder / "saved").exists())

    @unittest.skipUnless(local_process.WINDOWS, "The second signal ends llama-server on Linux; a stand-in would ignore it")
    def test_stop_forces_a_server_that_does_not_exit(self):
        self.stop_child("pass", timeout=1)

    def test_memory(self):
        total, free = local_process.memory_mib()
        self.assertTrue(0 < free < total)


class OperatorTests(unittest.TestCase):
    PROFILE = {"local_only": True, "context_size": 131072, "model_size_bytes": 35_000_000_000, "min_gpu_vram_mib": 4096,
               "min_host_ram_mib": 32000, "gpu_layers": "auto", "model_sha256": SHA}
    FACTS = {"gpus": 1, "gpu_free": 6000, "ram_total": 48000, "ram_free": 40000, "runtime": True, "missing": 0, "port_free": True}
    STATE = {"schema_version": 1, "mode": "workstation", "options_sha256": "o1", "process_id": 41, "started_utc": "2026-12-23T10:00:00.1234567Z", "sha256": SHA,
             "context": 131072, "alias": f"workstation-{SHA}-c131072", "build": "b", "reasoning": "off", "port": 8081}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name).resolve() / "home"
        (self.home / "profiles").mkdir(parents=True)
        self.config = self.home / "local.config.json"
        self.config.write_text(json.dumps({"homeDir": str(self.home), "defaultModel": "m", "searchUrl": "http://127.0.0.1:8888"}), encoding="utf-8-sig")
        self.cfg = llm_local.Config(self.config)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = llm_local.main(["--config", str(self.config), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_no_aws_or_terraform_path(self):
        for name in ("llm_local.py", "local_process.py", "model_store.py"):
            code = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(code, r"""['"](aws|terraform)['"]|connect\.ps1|start-session|llm\.ps1['"]""", name)

    def test_verdicts(self):
        self.assertEqual({r[1] for r in llm_local.verdicts(self.PROFILE, self.FACTS)}, {"PASS"})
        bad = dict(self.FACTS, ram_free=9000, missing=1, gpu_free=100)
        self.assertEqual({n: s for n, s, _ in llm_local.verdicts(self.PROFILE, bad) if s != "PASS"},
                         {"gpu": "FAIL", "memory_free": "WARN", "model_files": "FAIL"})
        small = dict(self.PROFILE, context_size=65536)
        self.assertEqual([dict((n, s) for n, s, _ in llm_local.verdicts(small, self.FACTS, allow))["context"] for allow in (False, True)], ["FAIL", "PASS"])

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
    def test_context_limits_match_the_aws_launcher(self):
        sizes = (4096, 32768, 116383, 116384, 131072, 196608, 262144)
        script = f". '{(ROOT / 'client-limits.ps1').as_posix()}'; foreach ($n in {','.join(map(str, sizes))}) {{ $l = Get-ClaudeContextLimits $n; \"$($l.MaxOutput) $($l.Required)\" }}"
        out = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.splitlines(), ["{output} {required}".format(**llm_local.claude_limits(n)) for n in sizes])
        self.assertIn("[Math]::Max($limits.MinCompact, [Math]::Floor([int]$context * 0.75))", (ROOT / "claude-local.ps1").read_text(encoding="utf-8"))

    def test_server_command(self):
        command = llm_local.server_command("srv", "m.gguf", self.PROFILE, 8081, "t.jinja", ["--threads", "8"])
        text = " ".join(command)
        self.assertIn("--host 127.0.0.1 --port 8081 --cors-origins localhost --no-ui --no-slots", text)
        self.assertIn(f"--alias workstation-{SHA}-c131072", text)
        self.assertTrue(text.endswith("--reasoning off --offline --chat-template-file t.jinja --threads 8"))
        # The same options reach the AWS server through Terraform.
        self.assertIn('jsondecode(file("${path.module}/models/server-flags.json"))', (ROOT / "main.tf").read_text(encoding="utf-8"))
        self.assertIn("${server_flags}", (ROOT / "bootstrap.sh.tftpl").read_text(encoding="utf-8"))

    def test_options_fingerprint(self):
        plain = llm_local.server_command("srv", "m.gguf", self.PROFILE, 8081)
        tuned = llm_local.server_command("srv", "m.gguf", {**self.PROFILE, "runtime_options": {"kv_type": "f16"}}, 8081)
        self.assertEqual([x for x in tuned if x not in plain], ["f16", "f16"])
        self.assertGreater(tuned.index("f16"), tuned.index("q8_0"))  # llama-server uses the last value.
        self.assertEqual(plain, llm_local.server_command("srv", "m.gguf", {**self.PROFILE, "runtime_options": {}}, 8081))
        base = llm_local.options_sha256(self.PROFILE, ["--threads", "8"], "template")
        self.assertNotEqual(base, llm_local.options_sha256({**self.PROFILE, "runtime_options": {"threads": 8}}, ["--threads", "8"], "template"))
        self.assertEqual(base, llm_local.options_sha256(dict(self.PROFILE), ["--threads", "8"], "template"))
        for profile, extra, template in ((self.PROFILE, ["--threads", "8", "--moe-cache-fit"], "template"), (self.PROFILE, ["--threads", "8"], None),
                                         ({**self.PROFILE, "gpu_layers": "all"}, ["--threads", "8"], "template")):
            self.assertNotEqual(base, llm_local.options_sha256(profile, extra, template))
        with patch.object(llm_local, "SERVER_FLAGS", ["--other"]):
            self.assertNotEqual(base, llm_local.options_sha256(self.PROFILE, ["--threads", "8"], "template"))

    def test_full_api_check_runs_when_something_changed(self):
        checks = []
        def run(version="2.1", passes=True, **change):
            with patch.object(llm_local, "ROOT", self.home), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(llm_local, "api_check", side_effect=lambda s, quick: checks.append("identity" if quick else "full") or passes):
                llm_local.check_once({**self.STATE, **change}, version)
        run()
        run()
        run(None)  # VS Code accepts the record of the terminal client.
        run(options_sha256="o2")
        run(None, options_sha256="o3")
        run(None, options_sha256="o3")
        run(options_sha256="o3")  # The terminal client does not accept a record without its version.
        self.assertEqual(checks, ["full", "identity", "identity", "full", "full", "identity", "full"])
        old = {k: v for k, v in self.STATE.items() if k != "options_sha256"}  # Started by an earlier version of this tool.
        with patch.object(self, "STATE", old):
            run()
            run()
        self.assertEqual(checks[-2:], ["full", "full"])

    def disk(self):
        """A home folder with used, unused and unfinished files, and a prompt cache."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = pathlib.Path(temp.name)
        for folder in ("profiles", "models", "prompt-cache/keep"):
            (home / folder).mkdir(parents=True)
        (home / "c.json").write_text(json.dumps({"homeDir": str(home)}))
        used, old = "a" * 64, "b" * 64
        (home / "profiles/m.tfvars.json").write_text(json.dumps({"context_size": 131072, "model_size_bytes": 9, "model_sha256": used}))
        for name in (f"{used}-00001-of-00002.gguf", f"{old}.gguf", f"{used}-00002-of-00002.gguf.part", f"{used}.gguf.corrupt.1"):
            (home / "models" / name).write_bytes(b"x")
        for name in ("p1.cache", "p2.cache", ".lock", "notes.txt", "keep/p3.cache"):
            (home / "prompt-cache" / name).write_bytes(b"x")
        return llm_local.Config(home / "c.json")

    def test_memory_of_a_process(self):
        before = local_process.resident_mib(os.getpid())
        block = b"x" * (64 * 1024 ** 2)
        self.assertGreater(local_process.resident_mib(os.getpid()), before + 32)
        self.assertEqual(len(block), 64 * 1024 ** 2)
        self.assertIsNone(local_process.resident_mib(2 ** 22 + 7))

    def test_models_marks_files_no_profile_uses(self):
        cfg = self.disk()
        self.assertEqual({name: used for name, _, used in llm_local.model_files(cfg)}, {
            "a" * 64 + "-00001-of-00002.gguf": True, "b" * 64 + ".gguf": False,
            "a" * 64 + "-00002-of-00002.gguf.part": False, "a" * 64 + ".gguf.corrupt.1": False})
        before = sorted(p for p in cfg.home.rglob("*"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            llm_local.models(cfg)
        self.assertEqual(out.getvalue().count("NOT USED"), 3)
        self.assertEqual(sorted(p for p in cfg.home.rglob("*")), before)

    def test_clear_prompts_deletes_only_saved_conversations(self):
        cfg = self.disk()
        def files():
            return {p.relative_to(cfg.home).as_posix() for p in cfg.home.rglob("*") if p.is_file()}
        before, quiet = files(), contextlib.redirect_stdout(io.StringIO())
        with quiet, patch("builtins.input", return_value="yes"), self.assertRaisesRegex(ValueError, "nothing deleted"):
            llm_local.clear_prompts(cfg)
        cfg.state.write_text(json.dumps({"process_id": 41, "started_utc": "t"}))
        with patch.object(local_process, "process", return_value=("llama-server", "t")), patch("builtins.input", side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, "stop first"):
            llm_local.clear_prompts(cfg)
        cfg.state.unlink()
        self.assertEqual(files(), before)
        with quiet, patch("builtins.input", return_value="DELETE"):
            llm_local.clear_prompts(cfg)
        self.assertEqual(before - files(), {"prompt-cache/p1.cache", "prompt-cache/p2.cache", "prompt-cache/.lock"})
        with quiet, patch("builtins.input", side_effect=AssertionError):  # Nothing left: no question.
            llm_local.clear_prompts(cfg)

    def test_clear_prompts_refuses_a_linked_folder(self):
        cfg = self.disk()
        outside = cfg.home / "outside"
        (cfg.home / "prompt-cache").rename(outside)
        try:
            (cfg.home / "prompt-cache").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("creating links needs a privilege on Windows")
        with self.assertRaisesRegex(ValueError, "is a link"):
            llm_local.clear_prompts(cfg)
        self.assertTrue((outside / "p1.cache").exists())

    def test_prompt_cache_is_opt_in(self):
        self.assertEqual(llm_local.prompt_cache_args(self.cfg), [])
        self.assertFalse(self.cfg.prompt_cache.exists())
        data = json.loads(self.config.read_text(encoding="utf-8-sig"))
        self.config.write_text(json.dumps({**data, "promptCacheMiB": 4096}), encoding="utf-8")
        cfg = llm_local.Config(self.config)
        self.assertEqual(llm_local.prompt_cache_args(cfg), ["--cache-disk", str(cfg.home / "prompt-cache"), "--cache-disk-max-size", "4096"])
        self.assertTrue(cfg.prompt_cache.is_dir())
        for bad in (-1, "4096", 1.5, True):
            self.config.write_text(json.dumps({**data, "promptCacheMiB": bad}), encoding="utf-8")
            with self.assertRaises(ValueError):
                llm_local.Config(self.config)

    def test_recorded_server_must_own_the_port(self):
        good, mine = ("llama-server", self.STATE["started_utc"]), [("127.0.0.1", 41)]
        cases = [(good, mine, None), (good, [], None), (good, [("127.0.0.1", 7)], "another program"), (good, [("0.0.0.0", 41)], "another program"),
                 (good, mine + [("127.0.0.1", None)], "another program"), (None, [], "not running"), (("other", good[1]), mine, "not running"),
                 (("llama-server", "later"), mine, "not running")]
        self.cfg.state.write_text(json.dumps(self.STATE), encoding="utf-8")
        for process, listeners, error in cases:
            with patch.object(local_process, "process", return_value=process), patch.object(local_process, "listeners", return_value=listeners):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        llm_local.running_server(self.cfg)
                else:
                    self.assertEqual(llm_local.running_server(self.cfg)["port"], 8081)
        for change in ({"mode": "local"}, {"alias": f"local-{SHA}-c131072"}, {"context": "131072"}, {"schema_version": 2}):
            self.cfg.state.write_text(json.dumps({**self.STATE, **change}), encoding="utf-8")
            with self.assertRaises(ValueError):
                llm_local.read_state(self.cfg)

    @unittest.skipUnless(sys.platform == "win32" and shutil.which("pwsh"), "Windows PowerShell 7 required")
    def test_powershell_reads_the_same_state(self):
        """claude-local.ps1 -LocalState serves --isolated, so it must accept what llm_local.py writes."""
        pid = os.getpid()
        name, started = local_process.process(pid)
        self.cfg.state.write_text(json.dumps({**self.STATE, "process_id": pid, "started_utc": started}), encoding="utf-8")
        script = (f". '{ROOT / 'runtime-identity.ps1'}'; $id = Get-RuntimeIdentity . '{self.cfg.state}'; $p = Get-Process -Id $id.ProcessId; "
                  "\"$($id.Mode) $($id.Port) $($p.StartTime.ToUniversalTime().ToString('o') -ceq $id.StartedUtc)\"")
        out = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "workstation 8081 True", out.stderr)

    def test_client_environment(self):
        with patch.dict(os.environ, {"NO_PROXY": "a"}):
            env = llm_local.client_env(self.STATE)
        self.assertEqual((env["NO_PROXY"], env["ANTHROPIC_BASE_URL"]), ("a,127.0.0.1,localhost", "http://127.0.0.1:8081"))
        self.assertEqual({v for k, v in env.items() if k.endswith("_MODEL")}, {self.STATE["alias"]})
        self.assertEqual((env["CLAUDE_CODE_EFFORT_LEVEL"], env["MAX_THINKING_TOKENS"]), ("unset", "0"))
        self.assertEqual((env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"]), ("100000", "16384"))
        self.assertNotIn("CLAUDE_CODE_EFFORT_LEVEL", llm_local.client_env({**self.STATE, "reasoning": "auto"}))

    def test_vscode_profile(self):
        settings, claude_home = self.home / "vscode/User/settings.json", self.home / "vscode-claude"
        def launch(state=self.STATE, folder=self.home, passes=True):
            def check(s, version):
                llm_local.require(passes and version is None, "check failed")
            with patch.object(llm_local, "running_server", return_value=state), \
                    patch.object(llm_local, "find_vscode", return_value="code-program"), patch.object(llm_local, "check_once", check), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(local_process, "start_detached") as start, \
                    patch.dict(os.environ, {"ANTHROPIC_API_KEY": "real", "CLAUDE_CODE_OAUTH_TOKEN": "real", "ELECTRON_RUN_AS_NODE": "1", "KEEP": "1"}):
                llm_local.vscode(self.cfg, folder)
            return start.call_args.args
        command, env = launch()
        self.assertEqual(command, ["code-program", "--user-data-dir", str(self.home / "vscode"), "--new-window", str(self.home)])
        self.assertEqual(launch(folder=None)[0], ["code-program", "--user-data-dir", str(self.home / "vscode")])
        # Nothing of the user's own sign-in reaches the separate profile.
        self.assertNotIn("real", env.values())
        self.assertNotIn("ELECTRON_RUN_AS_NODE", env)
        self.assertEqual((env["KEEP"], env["CLAUDE_CONFIG_DIR"]), ("1", str(claude_home)))
        data = json.loads(settings.read_text(encoding="utf-8"))
        values = {v["name"]: v["value"] for v in data["claudeCode.environmentVariables"]}
        self.assertEqual((values["ANTHROPIC_MODEL"], values["CLAUDE_CONFIG_DIR"]), (self.STATE["alias"], str(claude_home)))
        self.assertEqual(json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"], ["WebSearch", "WebFetch"])
        # A second launch updates the server settings and keeps what the user changed.
        self.assertEqual(data["claudeCode.initialPermissionMode"], "default")
        self.assertEqual((claude_home / "CLAUDE.md").read_text(encoding="utf-8"), llm_local.MODEL_NOTES)
        (claude_home / "CLAUDE.md").write_text("mine", encoding="utf-8")
        settings.write_text(json.dumps({**data, "editor.fontSize": 20, "claudeCode.initialPermissionMode": "acceptEdits"}), encoding="utf-8")
        (claude_home / ".claude.json").write_text('{"kept": 1, "mcpServers": {"mine": {}}}', encoding="utf-8")
        (claude_home / "settings.json").write_text('{"permissions": {}}', encoding="utf-8")
        launch({**self.STATE, "port": 9000})
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual((data["editor.fontSize"], data["claudeCode.initialPermissionMode"]), (20, "acceptEdits"))
        self.assertIn({"name": "ANTHROPIC_BASE_URL", "value": "http://127.0.0.1:9000"}, data["claudeCode.environmentVariables"])
        state = json.loads((claude_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual((state["kept"], sorted(state["mcpServers"])), (1, ["mine", "web"]))
        self.assertEqual((claude_home / "settings.json").read_text(encoding="utf-8"), '{"permissions": {}}')
        self.assertEqual((claude_home / "CLAUDE.md").read_text(encoding="utf-8"), "mine")
        settings.write_text("{ // comment\n}", encoding="utf-8")
        for change in ({}, {"passes": False}, {"folder": self.home / "absent"}, {"state": {**self.STATE, "context": 65536}}):
            with self.assertRaises(ValueError):
                launch(**change)
        self.assertEqual(settings.read_text(encoding="utf-8"), "{ // comment\n}")  # Never overwritten.

    def test_claude_launch(self):
        exe = self.home / "claude.exe"
        exe.write_bytes(b"")
        self.cfg.claude_exe = str(exe)
        calls, checks = [], []
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_"))}
        def launch(extra=(), full=False, passes=True, **environ):
            with patch.object(llm_local, "running_server", return_value=self.STATE), patch.object(llm_local, "ROOT", self.home), \
                    patch.object(llm_local, "api_check", side_effect=lambda s, quick: checks.append(quick) or passes), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "2.1 (Claude Code)")), \
                    patch.object(subprocess, "call", side_effect=lambda c, env: calls.append((c, env)) or 5), \
                    patch.object(llm_local.signal, "signal"), patch.dict(os.environ, {**clean, **environ}, clear=True), contextlib.redirect_stdout(io.StringIO()):
                return llm_local.claude(self.cfg, list(extra), full)
        self.assertEqual(launch(["--continue"]), 5)
        command = calls[0][0]
        self.assertEqual(command[1:4], ["--bare", "--model", self.STATE["alias"]])
        self.assertEqual(command[-2:], ["--strict-mcp-config", "--continue"])
        tools = json.loads(pathlib.Path(command[command.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(tools["mcpServers"]["web"]["args"][1:], ["--search-url", "http://127.0.0.1:8888"])
        launch()
        launch(full=True)
        self.assertEqual(checks, [False, True, False])  # Full suite once, then identity only, then on request.
        with self.assertRaisesRegex(ValueError, "will not start"):
            launch(passes=False)
        launch()
        self.assertEqual(checks[-1], False)  # A failure discards the earlier evidence.
        # A separate settings folder brings plugins, agents and skills, which --bare removes.
        separate = self.home / "claude-home"
        separate.mkdir()
        self.cfg.claude_home = str(separate)
        launch(["--continue"], ANTHROPIC_API_KEY="real", CLAUDE_CODE_OAUTH_TOKEN="real")
        command, env = calls[-1]
        self.assertNotIn("--bare", command)
        self.assertNotIn("--strict-mcp-config", command)
        self.assertEqual(command[-3:], ["--model", self.STATE["alias"], "--continue"])
        self.assertEqual((env["CLAUDE_CONFIG_DIR"], env["ANTHROPIC_AUTH_TOKEN"]), (str(separate), "local-session"))
        self.assertNotIn("real", env.values())
        (separate / ".credentials.json").write_text("{}", encoding="utf-8")
        for bad in (separate, self.home / "absent", "relative", pathlib.Path.home() / ".claude"):
            self.cfg.claude_home = str(bad)
            with self.assertRaisesRegex(ValueError, "claudeConfigDir"):
                launch()
        self.cfg.claude_home = ""
        for name, value in (("CLAUDE_CODE_USE_BEDROCK", "1"), ("ANTHROPIC_BASE_URL", "https://example.com")):
            count = len(calls)
            with self.assertRaises(ValueError):
                launch(**{name: value})
            self.assertEqual(len(calls), count)

    def test_vscode_starts_the_model_when_needed(self):
        (self.home / "profiles/m.tfvars.json").write_text(json.dumps(self.PROFILE), encoding="utf-8")
        for running, expected in ((True, ["wait", "vscode"]), (False, ["start", "wait", "vscode"])):
            calls = []
            record = lambda name: lambda *_: calls.append(name)
            with patch.object(llm_local, "is_running", return_value=running), patch.object(llm_local, "start", record("start")), \
                    patch.object(llm_local, "start_search") as search, \
                    patch.object(llm_local, "wait", record("wait")), patch.object(llm_local, "vscode", record("vscode")):
                self.assertEqual(self.run_cli("vscode", "--folder", str(self.home))[0], 0)
                self.assertEqual(calls, expected)
                search.assert_called_once()
                self.assertIn("Folder not found", self.run_cli("vscode", "--folder", str(self.home / "absent"))[2])
                self.assertEqual(calls, expected)

    def test_search_container_is_started_when_needed(self):
        cfg = self.cfg
        cfg.search_url, cfg.search_container = "http://127.0.0.1:8888", "search-1"

        def run(answers, results=()):
            output = io.StringIO()
            with patch.object(llm_local, "search_answers", side_effect=answers), patch.object(llm_local, "docker", side_effect=results) as docker, \
                    patch.object(llm_local.time, "sleep"), contextlib.redirect_stdout(output):
                llm_local.start_search(cfg)
            return [call.args for call in docker.call_args_list], output.getvalue()

        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Page) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cfg.search_url = f"http://127.0.0.1:{server.server_port}"
            self.assertTrue(llm_local.search_answers(cfg))
            server.shutdown()
        self.assertFalse(llm_local.search_answers(cfg))  # Port closed.
        ok = (True, "")
        self.assertEqual(run([True]), ([], ""))  # Already running: leave Docker alone.
        calls, output = run([False, False, True], [ok, ok])
        self.assertEqual(calls, [("version",), ("start", "search-1")])
        self.assertIn("Search started.", output)
        self.assertEqual(run([False, True], [(False, "no engine"), ok, ok])[0], [("version",), ("desktop", "start"), ("start", "search-1")])
        self.assertIn("WARNING: Web search is not available: No such container", run([False], [ok, (False, "No such container")])[1])
        self.assertIn("WARNING", run([False], [subprocess.TimeoutExpired("docker", 60)])[1])
        cfg.search_container = ""
        self.assertIn("no searchContainer", run([False])[1])
        cfg.search_url = ""
        self.assertEqual(run([]), ([], ""))
        self.config.write_text(json.dumps({"homeDir": str(self.home), "searchContainer": "--privileged"}), encoding="utf-8")
        self.assertIn("searchContainer", self.run_cli("status")[2])

    def test_desktop_shortcut(self):
        with patch.object(llm_local, "open_vscode") as opened, patch.object(llm_local, "desktop", side_effect=lambda work, home: work() and None or 0):
            self.assertEqual(self.run_cli("vscode", "--desktop")[0], 0)
            self.assertIsNone(opened.call_args.args[2])  # No folder: VS Code reopens the last project.
        progress = llm_local.Progress()
        seen = [progress.message()]
        for line in ("Verifying model checksums (reads every file)...", "Server starting on 127.0.0.1:8081. Next: wait", "Ready. Next: claude",
                     "Running the full API check for these settings...", "API check passed."):
            print(line, file=progress)
            seen.append(progress.message())
        self.assertEqual(seen, ["Starting...", "Checking the model files...", "Loading the model...", "Opening VS Code...",
                                "Testing the model with these settings...", "Opening VS Code..."])
        with patch.object(sys, "executable", str(self.home / "pythonw.exe")):
            self.assertEqual(llm_local.web_server(self.cfg)["command"], str(self.home / "python.exe"))
        for running, expected in ((True, "stopped"), (False, "not running")):
            with patch.object(llm_local, "is_running", return_value=running), patch.object(llm_local, "stop") as stop, \
                    patch.object(llm_local, "show_message") as message:
                self.assertEqual(self.run_cli("stop", "--desktop")[0], 0)
                self.assertIn(expected, message.call_args.args[0])
                with local_process.lock(self.home / "desktop.lock"):  # A start is still in progress.
                    self.run_cli("stop", "--desktop")
                self.assertIn("still starting", message.call_args.args[0])
                self.assertEqual(stop.call_count, 1)
                stop.side_effect = ValueError("did not stop")
                self.assertEqual(self.run_cli("stop", "--desktop")[0], 1)
                self.assertEqual((message.call_args.args[0], message.call_args.kwargs), ("did not stop", {"error": True}))
        first = local_process.lock(self.home / "x.lock")
        self.assertIsNone(local_process.lock(self.home / "x.lock"))
        first.close()
        local_process.lock(self.home / "x.lock").close()

    def test_isolated_mode_keeps_the_firewall_and_evidence_checks(self):
        text = (ROOT / "claude-local.ps1").read_text(encoding="utf-8")
        self.assertEqual(text.count("        $null = Assert-ClaudeFirewall $claudeExe\n"), 2)
        self.assertNotIn("$strict", text)
        self.cfg.evidence = "C:\\it's.json"
        with patch.object(local_process, "WINDOWS", True), patch.object(subprocess, "call", return_value=0) as call:
            llm_local.isolated(self.cfg, ["-p", "it's"], False)
        script = call.call_args.args[0][-1]
        self.assertIn("-ApprovedLocalRouting -NetworkIsolationVerified -RoutingEvidencePath 'C:\\it''s.json'", script)
        self.assertTrue(script.endswith("-ClaudeArgs @('-p','it''s')"))
        with patch.object(local_process, "WINDOWS", False), self.assertRaisesRegex(ValueError, "firewall"):
            llm_local.isolated(self.cfg, [], False)

    def test_command_line_errors(self):
        for argv, message in ((["status"], "not running"), (["check"], "profile not found"), (["check", "--model", "../x"], "valid profile name"),
                              (["stop", "--", "x"], "Only claude"), (["wait"], "not running")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 1)
            self.assertIn(message, err)
        self.config.write_text('{"homeDir": "relative"}', encoding="utf-8")
        self.assertIn("absolute path", self.run_cli("models")[2])

    @unittest.skipUnless(sys.platform.startswith("linux"), "The stand-in server is a Linux script; Windows is checked live")
    def test_whole_cycle_on_linux(self):
        model = b"GGUF" + struct.pack("<Q", 23) + b"tokenizer.chat_template" + struct.pack("<IQ", 8, 1) + b"x"
        sha = hashlib.sha256(model).hexdigest()
        profile = {**self.PROFILE, "model_sha256": sha, "model_size_bytes": len(model),
                   "model_url": "https://huggingface.co/x/y/resolve/" + "a" * 40 + "/m.gguf"}
        (self.home / "profiles/m.tfvars.json").write_text(json.dumps(profile), encoding="utf-8")
        (self.home / "models").mkdir()
        (self.home / f"models/{sha}.gguf").write_bytes(model)
        folder = self.home / f"runtime-{llm_local.RUNTIME['build']}" / "llama"
        folder.mkdir(parents=True)
        server = folder / "llama-server"
        server.write_text(f"""#!{sys.executable}
import http.server, json, sys
a = sys.argv; get = lambda k: a[a.index(k) + 1]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        d = json.dumps({{"/health": {{"status": "ok"}}, "/v1/models": {{"data": [{{"id": get("--alias")}}]}}, "/props": {{"model_path": get("-m"),
            "total_slots": 1, "default_generation_settings": {{"n_ctx": int(get("--ctx-size"))}}}}}}[self.path]).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
http.server.HTTPServer((get("--host"), int(get("--port"))), H).serve_forever()
""", encoding="utf-8")
        server.chmod(0o755)
        with patch.object(llm_local, "gpu_free_mib", return_value=[6000]), patch.object(local_process, "memory_mib", return_value=(48000, 40000)):
            code, out, err = self.run_cli("start")
            self.assertEqual(code, 0, out + err)
            try:
                self.assertIn("already running", self.run_cli("start")[2])
                code, out, err = self.run_cli("wait")
                self.assertEqual((code, "Ready" in out), (0, True), out + err)
                self.assertIn("RUNNING", self.run_cli("status")[1])
                self.assertRegex(llm_local.read_state(self.cfg)["options_sha256"], "^[a-f0-9]{64}$")
            finally:
                self.assertIn("stopped", self.run_cli("stop")[1])
        self.assertEqual(self.run_cli("status")[0], 1)


if __name__ == "__main__":
    unittest.main()
