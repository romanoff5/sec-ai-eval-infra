# v0.4 model management

## Scope and trust boundary
The public catalog (models/registry.json) lists planning candidates and runtime profiles; none is a verified artifact or a recommendation to deploy. Use any GGUF, in one file or split into parts, from an approved Hugging Face repository with a compatible pinned official llama.cpp CUDA image. The operator must independently verify repository revision, artifact SHA256, exact bytes, license, model limits, architecture metadata and image support. The local CLI validates syntax and consistency, not authenticity. No downloads, AWS calls, credentials or automatic deploys from the CLI.

Current scope: one NVIDIA GPU, x86_64, GGUF in one file or 2-16 parts, one inference slot, q8_0 K/V cache unless the profile sets another. Multi-GPU tensor splitting, vLLM and other engines are deferred. The example manifest intentionally contains invalid placeholders. Do not treat Qwen candidate names as verified file listings.

## Profiles
- quality-16k: Q8_0, 16384 tokens
- quality-32k: Q8_0, 32768 tokens
- quality-64k: Q8_0, 65536 tokens
- balanced-32k: Q6_K, 32768 tokens
- performance-32k: Q4_K_M, 32768 tokens
- balanced-64k: Q6_K, 65536 tokens
- balanced-128k: Q6_K, 131072 tokens (hybrid-attention models with small KV, e.g. Qwen3.8-27B: about 28.2 GiB full-GPU estimate, fits a 32 GiB GPU; dense models usually do not)
- performance-128k: Q4_K_M, 131072 tokens
- long-context-64k: Q4_K_M, 65536 tokens

Claude Code needs at least 116384 tokens of server context, so only the 128k profiles work with `llm.ps1 claude`. The smaller profiles are for API and evaluation use; `llm.ps1 start` refuses them without `-AllowSmallContext`.

Quantization describes model weights, not the KV cache. All profiles use q8_0 K/V unless `kv_type` is set. The declared model context limit must cover the selected profile.

## Private workflow (PowerShell)
1. Use the approved AWS account/profile and obtain actual nominal instance specs from EC2 describe-instance-types. Allow headroom for OS, driver and existing workloads; the CLI takes operator-supplied available hardware assumptions in MiB (RAM/VRAM) and GiB (disk).
For example, after verifying the account with STS (read-only):

~~~powershell
aws sts get-caller-identity --profile YOUR_PROFILE
aws ec2 describe-instance-types --profile YOUR_PROFILE --region eu-north-1 --instance-types g7.4xlarge --query "InstanceTypes[0].{RAMMiB:MemoryInfo.SizeInMiB,GPUs:GpuInfo.Gpus}" --output json
~~~

2. Create private/ and copy models/manifest.example.json to private/model.manifest.json. Fill trusted metadata. For standard dense GQA, use kv.kind=dense-gqa with layers, kv_heads, head_dim_k, head_dim_v. For hybrid, recurrent or MLA architectures, use kv.kind=manual with a conservative bytes_per_token and fixed_bytes derived from trusted runtime/model metadata. Do not apply a dense formula to an unsupported architecture.
3. List and estimate (numbers below are illustrative planning inputs, not verified instance specs):

~~~powershell
New-Item -ItemType Directory -Force private | Out-Null
Copy-Item models/manifest.example.json private/model.manifest.json
# Edit the private manifest before proceeding.
python model_manager.py list
python model_manager.py estimate --manifest private/model.manifest.json --profile quality-32k --ram-mib 60000 --vram-mib 30000 --disk-gib 200
~~~

4. Export only after reviewing the estimate:

~~~powershell
python model_manager.py export --manifest private/model.manifest.json --profile quality-32k --ram-mib 60000 --vram-mib 30000 --disk-gib 200 --out private/model.tfvars.json
~~~

FULL_GPU_ESTIMATE selects gpu_layers=all. HYBRID_REVIEW selects gpu_layers=auto only after explicit --allow-hybrid during export. REJECT never exports. A hybrid estimate does not establish a viable layer placement or performance. The output cannot overwrite an existing file, cannot be an auto-loaded tfvars file and never sets compute_enabled or account fields. Use a fresh output filename for a different profile.

## Runtime options

A profile can carry `runtime_options`, which set the llama-server options below in both modes. Without them the server command stays as it is. The names and ranges are in [runtime-options.json](../models/runtime-options.json); a wrong name or value is refused at export, at `llm_local.py start` and in the Terraform plan.

| Option | llama-server flag | Values |
|---|---|---|
| `batch_size`, `ubatch_size` | `--batch-size`, `--ubatch-size` | 32-16384, 32-8192 |
| `threads` | `--threads` | 1-256 |
| `kv_type` | `--cache-type-k` and `--cache-type-v` | `f16`, `q8_0` (default), `q4_0` |
| `cpu_moe_layers` | `--n-cpu-moe` | 1-512; more than the model has means all |
| `prompt_cache_ram_mib` | `--cache-ram` | 0-65536 (llama-server uses 8192 by default) |

Set them during export, so that the sizing takes them into account:

~~~powershell
python model_manager.py export --manifest MANIFEST --profile performance-128k --ram-mib 48000 --vram-mib 8188 --disk-gib 150 --allow-hybrid --option cpu_moe_layers=512 --option threads=8 --out PROFILE.tfvars.json
~~~

`kv_type` changes the KV estimate. For `kv.kind=manual`, state `bytes_per_token` for q8_0: `f16` scales it up, and `q4_0` is not credited. `cpu_moe_layers` always counts as partial offload and needs `--allow-hybrid`. A changed option runs the full API suite again before the next session. Quality and speed of a new combination still need a live check.

## Updating llama.cpp

Local mode pins a build in [local-runtime.json](../models/local-runtime.json); AWS pins a container image digest in each manifest. Use the same build for both. Container images are published about once a day, so most builds have none; look for a `server-cuda-bNNNNN` tag first.

1. Put the new build and its checksums into `models/local-runtime.json`, then run `llm_local.py fetch`. The previous build stays in `homeDir\runtime-bNNNNN`.
2. Run `llm_local.py start`, `wait`, and `verify` three times. Then set `"reasoning": "auto"` in a copy of the profile and repeat. Every check must pass each time; `multiple_tools` also fails on duplicated tool calls.
3. Run `python client_check.py local`, with `--agent pentest:injection-tester` if you use plugins. It lets Claude Code fix a small module and work through a compaction, and checks the results itself. For AWS, use `client_check.py aws` with an open tunnel.
4. Export the AWS profiles again with the digest of the same build, and run the API suite in the next approved session.
5. To go back, restore `models/local-runtime.json` from Git. The old build is still on disk, so nothing is downloaded.

Keep thinking off unless every run with it on passed.

## Split models (manifest schema 2)
Large models are often published as several files named `<name>-0000N-of-0000M.gguf`. Copy models/manifest.split.example.json and list every part in order, each with its own SHA256 and exact size. Schema 1 manifests and existing single-file profiles are unchanged.

- **Identity.** `model_sha256` is the SHA256 over the ordered part checksums (each in lowercase, followed by a newline). Python, Terraform and preflight each compute it, so a missing, reordered or changed part is rejected before anything is paid for.
- **Cache.** Parts are stored as `/models/<identity>-0000N-of-0000M.gguf`, because llama.cpp finds the other parts from the name of the first. The guest checks cached parts and total free space before it downloads anything, fetches only missing parts and resumes partial ones.
- **Location.** `subdir` holds one repository folder, if the files are in one.
- **Part count.** The part list travels in EC2 user data, which is limited to 16 KiB. With long file names about 4 parts fit; Terraform rejects a larger configuration at plan time.

`lazy_bytes` is optional. Some models carry a large lookup table that recent llama.cpp builds read from disk on demand (`--lazy-mode auto`, for tensors over 4 GiB), so it need not fit on the GPU. Set it to the size of that table, rounded down. The estimate then reports `LAZY_TABLE_REVIEW`, and export requires `--allow-lazy`. Use it only when the pinned image supports that mode: b12855 predates Qwen4-35B-A3B support. Build b13642 has the option and is published as a container image; b13645, used in local mode, is not. The three commits between them do not affect this setup. If the table is loaded onto the GPU after all, the model will probably not fit.

Example, sizing only: unsloth's Qwen4-35B-A3B UD-Q4_K_M (2 parts, 32.8 GiB) at 131072 tokens is HYBRID_REVIEW on a 32 GiB card without `lazy_bytes`, and LAZY_TABLE_REVIEW at about 27.3 GiB of VRAM with it (38.1 GiB without). This assumes 10,880 KV bytes per token and 512 MiB of fixed state, and leaves out the sparse-attention index cache. It has not been run.

## Manifests for local mode
Add `"local_only": true` and leave out `image`. The export then works only with `llm_local.py`: it has no container image, so AWS preflight rejects it. Pass this PC's own RAM and VRAM. For a model with `lazy_bytes` that does not fit on the GPU, pass both `--allow-hybrid` and `--allow-lazy`; the on-demand table is then not counted as resident RAM.

## Sizing method
Weights use exact GGUF bytes. For dense GQA, q8_0 stores 34 bytes per 32 values; approximate K/V allocation = context * layers * KV heads * (ceil(K head dimension/32) + ceil(V head dimension/32)) * 34. Manual metadata instead gives context * bytes_per_token + fixed_bytes. Estimate runtime overhead as max(2 GiB, 10% of weights+KV). Full-GPU estimate adds weights, KV and overhead. Host RAM depends on placement: for FULL_GPU_ESTIMATE (host_ram_policy full-offload-mmap) it is max(8 GiB, overhead) + weights/4, because llama.cpp maps the GGUF (the bootstrap never passes --no-mmap or --mlock), weights stream through reclaimable page cache into VRAM and the KV cache lives on the GPU; for HYBRID_REVIEW (conservative-resident) it remains weights + KV + max(8 GiB, overhead) because CPU-resident layers stay in host memory. The full-offload rule was relaxed on 2026-11-30 at the operator's request to allow 27B Q8_0 on 32 GiB-RAM L40S instances; confirm peak RSS and MemAvailable during model load on the first live launch. Hybrid GPU floor is 4 GiB, not a proof of fit. Disk minimum = model bytes + 4 GiB reserve; actual space for existing artifacts/partials is checked at boot. CUDA buffers, tensor alignment, runtime allocation and available device memory vary; measure with the pinned runtime.

## Worked example: Qwen3.8-27B (hybrid attention)
Qwen/Qwen3.8-27B (config.json) has 64 layers of which 16 are full attention (full_attention_interval 4) with 4 KV heads and head_dim 256; the other 48 are linear attention with a fixed-size recurrent state. Do not use dense-gqa with 64 layers: that overstates KV memory four-fold. Use kv.kind=manual:
- bytes_per_token = 16 layers x 4 heads x (8 + 8 q8_0 blocks) x 34 B = 34,816 (about 2.1 GiB at 64K, 8.5 GiB at 256K);
- fixed_bytes = 512 MiB, a conservative allowance for the 48 linear-attention states (about 157 MB in f32).

Sizes and SHA256 come from the Hugging Face LFS metadata of the pinned revision (`/api/models/<repo>/revision/<sha>?blobs=true`). With 31 GiB usable VRAM assumed on the 32 GiB RTX PRO 4500: Q8_0 at 32K is HYBRID_REVIEW (partial CPU offload, not recommended); Q6_K at 64K is FULL_GPU_ESTIMATE on g7.4xlarge; Q4_K_M at 64K is FULL_GPU_ESTIMATE on g7.2xlarge (30 GiB usable RAM assumed). On g6e.xlarge (L40S, about 44 GiB usable VRAM, 30 GiB usable RAM assumed) Q8_0 is FULL_GPU_ESTIMATE at 32K and 64K under the full-offload host rule (about 15 GiB host). Export with `--instance-type` to bind a profile to the hardware it was sized for:

~~~powershell
python model_manager.py export --manifest $HOME\.sec-ai-eval\models\qwen3.8-27b-q6_k.manifest.json --profile balanced-128k --ram-mib 61440 --vram-mib 31744 --disk-gib 200 --instance-type g7.4xlarge --out $HOME\.sec-ai-eval\models\qwen38-27b-q6k-128k.tfvars.json
~~~

## Preflight and launch
Use the exported exact model values in preflight (README example). Preflight checks AWS reported single NVIDIA GPU, nominal RAM/VRAM, reported model length and disk capacity. Guest bootstrap additionally checks actual MemAvailable and GPU free memory, verifies exact model size + GGUF header + SHA256, and checks remaining disk space before downloading. Terraform refuses compute without positive sizing thresholds and sufficient nominal disk. Thresholds are operator-reviewed estimates, not cryptographic evidence of fit. Direct tfvars remain possible but must provide the same verified metadata and thresholds.

Keep compute_enabled=false until reviewed, approved and ready. Use the explicit file in every relevant plan:

~~~powershell
terraform plan -var-file=private/model.tfvars.json -out=launch.tfplan
~~~

Review the plan before applying. Do not run apply merely to test sizing. With different hardware/storage settings pass matching preflight arguments. Do not reuse stale estimates after changing model, profile or hardware.

## Model cache and switching
The cache path is /models/<full-lowercase-sha256>.gguf. Different hashes coexist on retained EBS; identical content can be reused across profiles without downloading again. Legacy descriptive filenames are left untouched and are not automatically migrated. Review actual disk usage; no automatic eviction or deletion of verified files. Corrupt artifacts are quarantined. Switch only after compute=false reconciliation (see reliability.md), verify STORAGE_ONLY, select a new reviewed variable file, preflight and get fresh approval. Changes to user data otherwise cause compute replacement. In v0.5 the API alias binds the complete lowercase artifact SHA256 and configured context. Local readiness checks compare that alias, path and actual context with Terraform outputs. This is not remote attestation. claude-local.ps1 requests a 75% compaction window; real Claude Code compaction remains a live acceptance check. See claude-compatibility.md.

## Validation record
The 14 model manager Python unit tests ran successfully in an offline environment. The local copies of model_manager.py, models/registry.json and tests/test_model_manager.py were verified against their GitHub blob SHA1 values. 13 structural source checks passed; example rendered user data was 13,989 bytes (limit 16,384). Terraform, PowerShell, guest integration and live GPU tests were not run in that environment. Run the full local CI before merge.

## Acceptance checks
Run ci-local.ps1. Offline tests exercise manifest validation, context limits, estimate classifications, export safety and Terraform preconditions. On a separately approved synthetic GPU launch, verify exact pins, model load, runtime memory, actual tokens/sec, API identity, and switching/reuse after termination. No cloud-side resource was created by this implementation.
