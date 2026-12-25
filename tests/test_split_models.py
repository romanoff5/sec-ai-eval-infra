"""Split GGUF support: manifest rules, sizing, guest download script and preflight agreement."""
import copy
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

from model_manager import GIB, artifact, artifact_id, estimate, terraform_vars, validate
from test_bootstrap import VALUES, bash_path, render
from test_launch_stabilization import ROOT, function

# Also asserted by tests/guardrails.tftest.hcl, so Python and Terraform must agree.
FIXTURE_ID = "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
PROFILE = {"quantization": "Q4_K_M", "context_size": 131072}


def manifest():
    return {
        "schema_version": 2, "model_id": "synthetic-moe", "quantization": "Q4_K_M",
        "repo": "example/mock", "revision": "a" * 40, "subdir": "Q4",
        "files": [{"filename": f"m-0000{n}-of-00003.gguf", "sha256": str(n) * 64, "size_bytes": size}
                  for n, size in ((1, 10_000_000), (2, 20_000_000_000), (3, 12_000_000_000))],
        "license": "synthetic fixture", "metadata_source": "synthetic fixture", "max_context": 262144,
        "image": "ghcr.io/ggml-org/llama.cpp@sha256:" + "c" * 64,
        "kv": {"kind": "manual", "bytes_per_token": 10880, "fixed_bytes": 64 * 1024 * 1024},
    }


class ManifestTests(unittest.TestCase):
    def test_identity_is_shared_with_terraform(self):
        self.assertEqual(artifact_id(c * 64 for c in "123"), FIXTURE_ID)
        self.assertIn(FIXTURE_ID, (ROOT / "tests/guardrails.tftest.hcl").read_text(encoding="utf-8"))
        self.assertNotEqual(artifact_id(c * 64 for c in "213"), FIXTURE_ID)

    def test_export(self):
        m = validate(manifest())
        data = terraform_vars(m, estimate(m, PROFILE, 61440, 49152, 200))
        self.assertEqual(data["model_url"], "https://huggingface.co/example/mock/resolve/" + "a" * 40 + "/Q4/m-00001-of-00003.gguf")
        self.assertEqual(data["model_filename"], "m-00001-of-00003.gguf")
        self.assertEqual(data["model_sha256"], FIXTURE_ID)
        self.assertEqual(data["model_size_bytes"], 32_010_000_000)
        self.assertEqual([p["sha256"][0] for p in data["model_parts"]], ["1", "2", "3"])

    def test_invalid_part_lists(self):
        def swap(m): m["files"][0], m["files"][1] = m["files"][1], m["files"][0]
        def rename(m): m["files"][2]["filename"] = "other-00003-of-00003.gguf"
        def duplicate(m): m["files"][2]["sha256"] = m["files"][1]["sha256"]
        def traversal(m): m["files"][0]["filename"] = "../m-00001-of-00003.gguf"
        changes = {
            "missing part": lambda m: m["files"].pop(), "reordered": swap, "other model": rename,
            "duplicate checksum": duplicate, "path in name": traversal,
            "single file": lambda m: m.update(files=m["files"][:1]),
            "bad subdir": lambda m: m.update(subdir=".."), "nested subdir": lambda m: m.update(subdir="a/b"),
            "bad checksum": lambda m: m["files"][0].update(sha256="x"),
            "bad size": lambda m: m["files"][0].update(size_bytes=0),
            "extra key": lambda m: m["files"][0].update(url="https://example.com"),
            "mixed schemas": lambda m: m.update(sha256="b" * 64),
            "lazy below runtime threshold": lambda m: m.update(lazy_bytes=4 * GIB),
            "lazy exceeds model": lambda m: m.update(lazy_bytes=32_010_000_000),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                m = manifest()
                change(m)
                with self.assertRaises(ValueError):
                    validate(m)

    def test_schema_1_rejects_split_fields(self):
        from test_model_manager import manifest as single
        self.assertEqual(artifact(validate(single()))["parts"], [])
        for extra in ({"files": []}, {"lazy_bytes": 5 * GIB}):
            with self.assertRaises(ValueError):
                validate(dict(single(), **extra))

    def test_lazy_table_needs_acknowledgement(self):
        resident = estimate(manifest(), PROFILE, 61440, 31744, 200)
        self.assertNotEqual(resident["status"], "FULL_GPU_ESTIMATE")
        m = dict(manifest(), lazy_bytes=11_500_000_000)
        r = estimate(m, PROFILE, 61440, 31744, 200)
        self.assertEqual((r["status"], r["gpu_layers"]), ("LAZY_TABLE_REVIEW", "all"))
        # The table still counts towards disk and host page-cache headroom.
        self.assertEqual(r["min_disk_gib"], resident["min_disk_gib"])
        with self.assertRaisesRegex(ValueError, "--allow-lazy"):
            terraform_vars(m, r)
        self.assertIn("model_parts", terraform_vars(m, r, allow_lazy=True))


class GuestDownloadTests(unittest.TestCase):
    """Runs the download section of the rendered prepare.sh against a fake curl and disk."""

    def setUp(self):
        self.bash = bash_path()
        self.assertIsNotNone(self.bash, "Git Bash/bash is required (set SEC_AI_BASH)")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        for name in ("fake-bin", "models", "remote"):
            (self.root / name).mkdir()
        self.content = [b"GGUF" + str(n).encode() * (1000 * n) for n in (1, 2, 3)]
        for n, data in enumerate(self.content, 1):
            (self.root / f"remote/m-0000{n}-of-00003.gguf").write_bytes(data)
        self.stub("curl", """#!/bin/bash
url="${@: -1}"; out=''; resume=0
while (( $# )); do
  [[ "$1" == --output ]] && out="$2"
  [[ "$1" == --continue-at ]] && resume=1
  shift
done
printf '%s\n' "${url##*/}" >> calls
have=0
if (( resume )) && [[ -f "$out" ]]; then have=$(stat -c %s "$out"); else : > "$out"; fi
tail -c +$(( have + 1 )) "remote/${url##*/}" >> "$out"
printf 200
""")
        self.stub("sync", "#!/bin/bash\nexit 0\n")
        self.stub("df", '#!/bin/bash\nprintf "header\\nfs 1 1 %s 1%% /models\\n" "$FREE"\n')

    def stub(self, name, content):
        path = self.root / "fake-bin" / name
        path.write_bytes(content.encode("utf-8"))
        path.chmod(0o755)

    def downloads(self):
        return "\n".join(
            f"{hashlib.sha256(d).hexdigest()} {len(d)} set-0000{n}-of-00003.gguf https://huggingface.co/x/y/resolve/r/m-0000{n}-of-00003.gguf"
            for n, d in enumerate(self.content, 1))

    def prepare(self, downloads=None, free=10**12):
        original = VALUES["model_downloads"]
        VALUES["model_downloads"] = downloads or self.downloads()
        try:
            script = render("prepare.sh.tftpl")
        finally:
            VALUES["model_downloads"] = original
        section = script[script.index("# One line per file"):script.index("# Optional: a chat template")]
        (self.root / "calls").unlink(missing_ok=True)
        (self.root / "section.sh").write_bytes(("set -euo pipefail\n" + section.replace("/models", "./models")).encode())
        result = subprocess.run([self.bash, "-c", 'export PATH="./fake-bin:$PATH"; exec bash ./section.sh'],
                                cwd=self.root, env=dict(os.environ, FREE=str(free)), capture_output=True, text=True, timeout=60)
        calls = self.root / "calls"
        return result, calls.read_text().split() if calls.exists() else []

    def cached(self):
        return sorted(p.name for p in (self.root / "models").iterdir())

    NAMES = [f"set-0000{n}-of-00003.gguf" for n in (1, 2, 3)]

    def test_downloads_all_parts_once(self):
        result, calls = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cached(), self.NAMES)
        self.assertEqual(len(calls), 3)
        self.assertEqual((self.root / "models" / self.NAMES[2]).read_bytes(), self.content[2])
        result, calls = self.prepare(free=0)  # Fully cached: no space or network needed.
        self.assertEqual((result.returncode, calls), (0, []))

    def test_only_the_missing_part_is_fetched_and_resumed(self):
        self.prepare()
        (self.root / "models" / self.NAMES[1]).unlink()
        part = self.root / "models" / (self.NAMES[1] + ".part")
        part.write_bytes(self.content[1][:700])
        part.with_name(part.name + ".sha256").write_text(hashlib.sha256(self.content[1]).hexdigest() + "\n")
        # Exactly the remaining bytes plus the reserve are free.
        result, calls = self.prepare(free=len(self.content[1]) - 700 + 4294967296)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["m-00002-of-00003.gguf"])
        self.assertEqual(self.cached(), self.NAMES)

    def test_space_for_the_whole_model_is_checked_first(self):
        # Room for any single part, but not for all of them.
        result, calls = self.prepare(free=sum(map(len, self.content)) - 1 + 4294967296)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Insufficient free model disk space", result.stdout)
        self.assertEqual((calls, self.cached()), ([], []))

    def test_corrupt_cached_part_stops_before_any_download(self):
        self.prepare()
        (self.root / "models" / self.NAMES[0]).unlink()
        (self.root / "models" / self.NAMES[2]).write_bytes(b"GGUF" + b"x" * 3000)
        result, calls = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("quarantined", result.stdout)
        self.assertEqual(calls, [])
        self.assertNotIn(self.NAMES[2], self.cached())
        self.assertTrue(any(".corrupt." in n for n in self.cached()))

    def test_wrong_remote_content_is_never_promoted(self):
        (self.root / "remote/m-00002-of-00003.gguf").write_bytes(self.content[1][:-1] + b"!")
        result, _ = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed integrity check", result.stdout)
        self.assertEqual(self.cached(), self.NAMES[2:])  # Verified parts stay for the next attempt.

    def test_the_first_file_is_checked_last(self):
        """The server loads it first and should still find it in memory."""
        self.stub("head", '#!/bin/bash\necho "${@: -1}" >> checked\nexec /usr/bin/head "$@"\n')
        self.prepare()
        (self.root / "checked").unlink()
        self.prepare()
        self.assertEqual([p.rsplit("/", 1)[1] for p in (self.root / "checked").read_text().split()], self.NAMES[::-1])

    def test_single_file_model_unchanged(self):
        data = self.content[0]
        sha = hashlib.sha256(data).hexdigest()
        result, calls = self.prepare(f"{sha} {len(data)} {sha}.gguf https://huggingface.co/x/y/resolve/r/m-00001-of-00003.gguf")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.cached(), len(calls)), ([sha + ".gguf"], 1))


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 required")
class PreflightTests(unittest.TestCase):
    def test_download_list_and_mismatches(self):
        m = validate(manifest())
        data = terraform_vars(m, estimate(m, PROFILE, 61440, 49152, 200))
        cases = [data]
        for change in (lambda d: d["model_parts"].reverse(), lambda d: d["model_parts"].pop(),
                       lambda d: d.update(model_size_bytes=1), lambda d: d.update(model_sha256="f" * 64),
                       lambda d: d.pop("model_parts")):
            bad = copy.deepcopy(data)
            change(bad)
            cases.append(bad)
        single = dict(data, model_url="https://huggingface.co/example/mock/resolve/" + "a" * 40 + "/model.gguf")
        single.pop("model_parts")
        cases.append(single)
        script = "$ErrorActionPreference = 'Stop'\n" + function("preflight.ps1", "Get-ModelDownloads") + """
foreach ($m in ('@CASES@' | ConvertFrom-Json)) {
    try { $d = @(Get-ModelDownloads $m.model_url $m.model_sha256 $m.model_size_bytes $m.model_parts); "$($d.Count) $($d[-1].Size) $($d[-1].Url.Split('/')[-1])" }
    catch { 'REJECTED' }
}
""".replace("@CASES@", json.dumps(cases))
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "t.ps1"
            path.write_bytes(script.encode("utf-8"))
            out = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(path)], capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr.decode(errors="replace"))
        self.assertEqual(out.stdout.decode().splitlines(),
                         ["3 12000000000 m-00003-of-00003.gguf"] + ["REJECTED"] * 5 + ["1 32010000000 model.gguf"])


if __name__ == "__main__":
    unittest.main()
