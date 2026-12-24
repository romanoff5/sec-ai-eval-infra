"""Offline tests for the model selection, sizing and immutable export contract."""
import contextlib
import copy
import io
import json
import pathlib
import tempfile
import unittest

from model_manager import GIB, MIB, RUNTIME_OPTIONS, estimate, kv_bytes, main, runtime_args, terraform_vars, validate

ROOT = pathlib.Path(__file__).resolve().parents[1]


def manifest():
    return {
        "schema_version": 1, "model_id": "synthetic-27b-q8", "quantization": "Q8_0",
        "repo": "example/mock", "revision": "a" * 40, "filename": "model.gguf",
        "sha256": "b" * 64, "size_bytes": 28 * GIB, "license": "synthetic fixture",
        "metadata_source": "synthetic fixture", "max_context": 65536,
        "image": "ghcr.io/ggml-org/llama.cpp@sha256:" + "c" * 64,
        "kv": {"kind": "dense-gqa", "layers": 32, "kv_heads": 8, "head_dim_k": 128, "head_dim_v": 128}
    }


PROFILE = {"quantization": "Q8_0", "context_size": 32768, "gpu_layers": "auto"}


class ModelTests(unittest.TestCase):
    def test_exact_q8_block_estimate(self):
        m = validate(manifest())
        self.assertEqual(kv_bytes(m, 32768), 32 * 8 * 2 * 136 * 32768)

    def test_manual_kv_state(self):
        m = manifest()
        m["kv"] = {"kind": "manual", "bytes_per_token": 65536, "fixed_bytes": MIB}
        self.assertEqual(kv_bytes(validate(m), 2048), 2048 * 65536 + MIB)

    def test_instance_type_binding(self):
        m = manifest()
        r = estimate(m, PROFILE, 65536, 49152, 200)
        self.assertNotIn("instance_type", terraform_vars(m, r))
        self.assertEqual(terraform_vars(m, r, instance_type="g7.4xlarge")["instance_type"], "g7.4xlarge")
        for bad in ("p5.48xlarge", "g7", "g7.4xlarge\nx", "G7.4XLARGE"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                terraform_vars(m, r, instance_type=bad)

    def test_hybrid_attention_manual_kv_fits_long_context(self):
        # Hybrid linear/full-attention models only cache K/V for full-attention layers;
        # a dense formula over all layers would overstate KV memory several-fold.
        m = manifest()
        m["quantization"] = "Q6_K"
        m["size_bytes"] = 23860565728
        m["max_context"] = 262144
        m["kv"] = {"kind": "manual", "bytes_per_token": 16 * 4 * 2 * 8 * 34, "fixed_bytes": 512 * MIB}
        r = estimate(m, {"quantization": "Q6_K", "context_size": 65536, "gpu_layers": "auto"}, 61440, 31744, 200)
        self.assertEqual(r["status"], "FULL_GPU_ESTIMATE")
        self.assertEqual(r["kv_bytes"], 34816 * 65536 + 512 * MIB)

    def test_balanced_128k_profile_boundary_on_32gib_gpu(self):
        # CyberLite Q6_K (22431000832 bytes, hybrid KV) at 128K: 28882 MiB full-GPU estimate.
        profiles = json.loads((ROOT / "models" / "registry.json").read_text(encoding="utf-8"))["profiles"]
        p = profiles["balanced-128k"]
        self.assertEqual((p["quantization"], p["context_size"]), ("Q6_K", 131072))
        m = manifest()
        m["quantization"] = "Q6_K"
        m["size_bytes"] = 22431000832
        m["max_context"] = 262144
        m["kv"] = {"kind": "manual", "bytes_per_token": 34816, "fixed_bytes": 512 * MIB}
        r = estimate(m, p, 32768, 28882, 200)
        self.assertEqual((r["status"], r["min_gpu_vram_mib"]), ("FULL_GPU_ESTIMATE", 28882))
        self.assertNotEqual(estimate(m, p, 32768, 28881, 200)["status"], "FULL_GPU_ESTIMATE")

    def test_full_gpu(self):
        r = estimate(manifest(), PROFILE, 65536, 49152, 200)
        self.assertEqual(r["status"], "FULL_GPU_ESTIMATE")
        self.assertEqual(r["gpu_layers"], "all")

    def test_hybrid_requires_acknowledgement(self):
        m = manifest()
        r = estimate(m, PROFILE, 65536, 32768, 200)
        self.assertEqual(r["status"], "HYBRID_REVIEW")
        with self.assertRaises(ValueError):
            terraform_vars(m, r)
        self.assertEqual(terraform_vars(m, r, True)["gpu_layers"], "auto")

    def test_insufficient_ram(self):
        # Full offload needs max(8 GiB, overhead) + weights/4 = 8 + 7 GiB for the 28 GiB fixture.
        self.assertEqual(estimate(manifest(), PROFILE, 15359, 49152, 200)["status"], "REJECT")
        self.assertEqual(estimate(manifest(), PROFILE, 15360, 49152, 200)["status"], "FULL_GPU_ESTIMATE")
        # Partial offload keeps CPU layers resident: the full conservative rule still applies.
        self.assertEqual(estimate(manifest(), PROFILE, 16384, 32768, 200)["status"], "REJECT")

    def test_host_ram_policy_depends_on_offload(self):
        full = estimate(manifest(), PROFILE, 65536, 49152, 200)
        self.assertEqual(full["host_ram_policy"], "full-offload-mmap")
        self.assertEqual(full["min_host_ram_mib"], (8 * GIB + 7 * GIB) // MIB)
        hybrid = estimate(manifest(), PROFILE, 65536, 32768, 200)
        self.assertEqual(hybrid["host_ram_policy"], "conservative-resident")
        kv = 32 * 8 * 2 * 136 * 32768
        overhead = max(2 * GIB, (28 * GIB + kv + 9) // 10)
        self.assertEqual(hybrid["min_host_ram_mib"], -(-(28 * GIB + kv + max(8 * GIB, overhead)) // MIB))

    def test_q8_27b_full_offload_fits_l40s_host(self):
        # Qwen3.8-27B Q8_0 (29.0 GB) at 32K on g6e.xlarge: 44 GiB usable VRAM, 30 GiB usable RAM.
        m = manifest()
        m.update(size_bytes=29047085312, max_context=262144)
        m["kv"] = {"kind": "manual", "bytes_per_token": 34816, "fixed_bytes": 512 * MIB}
        r = estimate(m, PROFILE, 30720, 44000, 200)
        self.assertEqual(r["status"], "FULL_GPU_ESTIMATE")
        self.assertLess(r["min_host_ram_mib"], 30720)
        self.assertEqual(estimate(m, PROFILE, 30720, 31744, 200)["status"], "REJECT")

    def test_runtime_options(self):
        self.assertEqual((runtime_args(None), runtime_args({})), ([], []))
        self.assertEqual(runtime_args({"threads": 8, "kv_type": "f16", "ubatch_size": 2048}),
                         ["--cache-type-k", "f16", "--cache-type-v", "f16", "--threads", "8", "--ubatch-size", "2048"])
        for name, rule in RUNTIME_OPTIONS.items():
            wrong = ["f32", "q8_0 --host 0.0.0.0", 8] if "values" in rule else [rule["min"] - 1, rule["max"] + 1, "8", True, 1.5]
            for value in wrong:
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    runtime_args({name: value})
        for bad in ({"host": "0.0.0.0"}, ["threads"], "threads"):
            with self.assertRaises(ValueError):
                runtime_args(bad)

    def test_sizing_uses_the_options(self):
        def sized(m, vram=49152, **options):
            return estimate(m, {**PROFILE, "runtime_options": options}, 65536, vram, 200)
        m, base = manifest(), estimate(manifest(), PROFILE, 65536, 49152, 200)
        self.assertEqual({**sized(m), "runtime_options": {}}, base)
        self.assertEqual(sized(m, kv_type="f16")["kv_bytes"], base["kv_bytes"] * 64 // 34)
        self.assertEqual(sized(m, kv_type="q4_0")["kv_bytes"], base["kv_bytes"] * 18 // 34)
        m["kv"] = {"kind": "manual", "bytes_per_token": 34000, "fixed_bytes": MIB}
        self.assertEqual(sized(m, kv_type="f16")["kv_bytes"], 64000 * 32768 + MIB)
        self.assertEqual(sized(m, kv_type="q4_0")["kv_bytes"], 34000 * 32768 + MIB)
        # A larger KV type can push a model off the GPU.
        self.assertEqual(sized(manifest(), base["full_gpu_estimate_mib"], kv_type="f16")["status"], "HYBRID_REVIEW")
        self.assertEqual(sized(manifest(), cpu_moe_layers=48)["status"], "HYBRID_REVIEW")
        self.assertEqual(sized(manifest(), prompt_cache_ram_mib=12288)["min_host_ram_mib"], base["min_host_ram_mib"] + 4096)
        self.assertEqual(sized(manifest(), prompt_cache_ram_mib=0)["min_host_ram_mib"], base["min_host_ram_mib"])
        self.assertNotIn("runtime_options", terraform_vars(manifest(), base))
        self.assertEqual(terraform_vars(manifest(), sized(manifest(), threads=8))["runtime_options"], {"threads": 8})
        with self.assertRaises(ValueError):
            sized(manifest(), threads=0)

    def test_options_on_the_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, out = pathlib.Path(tmp) / "m.json", pathlib.Path(tmp) / "m.tfvars.json"
            source.write_text(json.dumps(manifest()), encoding="utf-8")
            command = ["export", "--manifest", str(source), "--profile", "quality-32k", "--ram-mib", "65536", "--vram-mib", "49152",
                       "--disk-gib", "200", "--out", str(out), "--option"]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main([*command, "threads=500"]), 1)
                self.assertFalse(out.exists())
                self.assertEqual(main([*command, "threads=8", "--option", "kv_type=f16"]), 0)
            self.assertEqual(json.loads(out.read_text())["runtime_options"], {"threads": 8, "kv_type": "f16"})

    def test_insufficient_disk(self):
        self.assertEqual(estimate(manifest(), PROFILE, 65536, 49152, 30)["status"], "REJECT")

    def test_insufficient_gpu(self):
        self.assertEqual(estimate(manifest(), PROFILE, 65536, 2048, 200)["status"], "REJECT")

    def test_multi_gpu_unsupported(self):
        with self.assertRaises(ValueError):
            estimate(manifest(), PROFILE, 65536, 49152, 200, 2)

    def test_context_limit(self):
        m = manifest()
        m["max_context"] = 16384
        with self.assertRaises(ValueError):
            estimate(m, PROFILE, 65536, 49152, 200)

    def test_quantization_mismatch(self):
        with self.assertRaises(ValueError):
            estimate(manifest(), dict(PROFILE, quantization="Q4_K_M"), 65536, 49152, 200)

    def test_invalid_manifest_inputs(self):
        for key, value in (("revision", "main"), ("sha256", "bad"), ("image", "latest"),
                           ("filename", "../model.gguf"), ("filename", "x-00001-of-00002.gguf"),
                           ("repo", "../example"), ("size_bytes", True), ("license", "")):
            with self.subTest(key=key, value=value):
                m = manifest()
                m[key] = value
                with self.assertRaises(ValueError):
                    validate(m)

    def test_unsupported_kv_layout(self):
        m = manifest()
        m["kv"] = {"kind": "hybrid"}
        with self.assertRaises(ValueError):
            validate(m)

    def test_export_only_model_settings(self):
        m = manifest()
        r = estimate(m, PROFILE, 65536, 49152, 200)
        data = terraform_vars(m, r)
        self.assertNotIn("compute_enabled", data)
        self.assertNotIn("aws_profile", data)
        self.assertEqual(data["model_sha256"], "b" * 64)
        self.assertEqual(data["model_size_bytes"], 28 * GIB)

    def test_export_refuses_overwrite_and_auto_tfvars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            src = root / "manifest.json"
            src.write_text(json.dumps(manifest()), encoding="utf-8")
            args = ["export", "--manifest", str(src), "--profile", "quality-32k",
                    "--ram-mib", "65536", "--vram-mib", "49152", "--disk-gib", "200", "--out"]
            dest = root / "model.tfvars.json"
            self.assertEqual(main(args + [str(dest)]), 0)
            first = dest.read_bytes()
            self.assertEqual(main(args + [str(dest)]), 1)
            self.assertEqual(dest.read_bytes(), first)
            auto = root / "model.auto.tfvars.json"
            self.assertEqual(main(args + [str(auto)]), 1)
            self.assertFalse(auto.exists())


if __name__ == "__main__":
    unittest.main()
