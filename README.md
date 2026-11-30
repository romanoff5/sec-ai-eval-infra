# sec-ai-eval-infra

AWS infrastructure for connecting a local coding/security agent to a self-hosted cloud GPU language model for authorized penetration testing and security engineering.

**Primary workflow:** local Claude Code (agent and authorized tools on the workstation) -> local SSM port-forward -> llama.cpp inference on AWS EC2 Spot. The objective is convenient, reliable, cost-controlled operational use in an approved assessment workspace. Synthetic benchmarks, model comparison and reporting are optional research capabilities, not the primary workflow.

Coding agents maintaining this repository should read [AGENTS.md](AGENTS.md). [CLAUDE.md](CLAUDE.md) imports the shared instructions. Codex can maintain the project; direct Codex inference-provider compatibility is not established by this repository.

## Pilot configuration

EC2 g7.4xlarge, Stockholm eu-north-1a, one-time Spot ($0.60/h maximum), Qwen3.8-27B Q8 GGUF, llama.cpp CUDA, 32K context, encrypted persistent model disk, SSM-only access. No inbound security-group rules. No AWS resources are provisioned by cloning this repository.

## Private configuration and credentials

Keep the public repository free of corporate identifiers, account-specific settings, credentials, state, plans and client data.

- Authenticate using the organization's approved AWS CLI login/SSO profile. Do not copy temporary credentials or long-lived access keys into GitHub.
- Copy terraform.tfvars.example to terraform.tfvars (ignored), or keep the real file outside this repository and pass -var-file explicitly on every plan.
- Required account-specific fields: expected_account_id, aws_profile, subnet_id, ssm_instance_profile. VPC is derived from the subnet; no separate VPC ID is required.
- Back up the private configuration in an approved password manager secure note, encrypted storage or an authorized private repository. Do not store AWS session caches in Git.
- Keep Terraform state and plans in restricted, encrypted storage; back up state securely. For shared or repeatable deployments, use an approved private encrypted S3 backend with versioning and locking, configured outside the public source tree. Do not commit state even to a private repository.
- GitHub Actions deployment is not enabled. If approved later, use AWS OIDC with a dedicated least-privilege role and restricted GitHub environment, not static AWS keys. Account-specific environment secrets and Terraform backend configuration should be managed separately; never expose them to untrusted pull request code.

## Prerequisites

Install Terraform, AWS CLI and Session Manager plugin. Use an approved account, subnet and existing SSM instance profile with managed-instance permissions. The caller needs permitted EC2/EBS/SSM actions and iam:PassRole for the approved role. SCP, quota, credits and capacity can block deployment. The subnet needs approved egress to Ubuntu/NVIDIA/Hugging Face/GHCR and SSM. Existing NAT or approved public IP/IGW egress is required; creating a NAT solely for this pilot can be expensive. No client data until authorized.

~~~powershell
aws login --profile YOUR_PROFILE
aws iam list-instance-profiles --profile YOUR_PROFILE
Copy-Item terraform.tfvars.example terraform.tfvars
notepad terraform.tfvars
~~~

At least 16 available regional G/VT Spot vCPUs are needed for the pilot, in addition to approval and capacity. Preflight checks total quota and recent usage when the Service Quotas usage metric is available; absent/stale metrics are UNKNOWN. Do not apply with insufficient quota. Check actual billing credits and current Spot price. Pin AMI ID, model revision + trusted SHA256 and image digest for reproducibility. Compute now requires immutable AMI, model revision, SHA256 and container digest; no moving defaults are used.

## Model selection (v0.4)

Use [Model Management](docs/model-management.md) to create a private manifest from independently verified metadata, estimate memory and export a non-auto model.tfvars.json. The public catalog contains unverified candidates and profiles, not deployable pins. Compute now requires exact model bytes and reviewed RAM/VRAM thresholds. Single NVIDIA GPU, single-file GGUF and Q8_0 KV cache only.

## Provision

Set compute_enabled=true only when authorized and ready. Before enabling compute, run preflight with the exact values from private tfvars:

~~~powershell
$m = Get-Content .\private\model.tfvars.json -Raw | ConvertFrom-Json
.\preflight.ps1 -Profile YOUR_PROFILE -ExpectedAccountId APPROVED_ACCOUNT_ID -SubnetId subnet-REPLACE -InstanceProfile APPROVED_PROFILE -AmiId APPROVED_AMI -ModelUrl $m.model_url -ModelSha256 $m.model_sha256 -Image $m.llama_image -ModelSizeBytes $m.model_size_bytes -MinHostRamMib $m.min_host_ram_mib -MinGpuVramMib $m.min_gpu_vram_mib
~~~

For nondefault instance, storage, price, runtime or public IP settings, pass the corresponding options. Exit 1 = FAIL; exit 2 = UNKNOWN requiring review; exit 0 = checks passed or unknowns explicitly acknowledged. Account, instance type, memory, offering, total quota, subnet, AMI and profile checks must pass even with -AcknowledgeUnverifiedChecks. Only use that switch after independent review of the remaining UNKNOWN checks. This is a read-only check, not an authorization or capacity guarantee.

~~~powershell
terraform init
terraform fmt -check
terraform validate
terraform plan -var-file=private/model.tfvars.json -out=launch.tfplan
terraform apply launch.tfplan
~~~

Review the plan before applying. With compute_enabled=false the security group and model storage are still created and storage is billable. No IAM role or VPC creation. The bootstrap verifies the EBS serial and actual mounted device, checks existing ext4 offline, refuses unexpected disk signatures and never formats an existing ext4 filesystem. It downloads the model once and starts the server under systemd. SHA256 is mandatory for compute and verified for both cached and newly downloaded models. Root and container cache are disposable.

## Connect and test

Check the actual EC2, EBS attachment and SSM status first (read-only):

~~~powershell
.\status.ps1 -ExpectedAccountId APPROVED_ACCOUNT_ID
~~~

Once status is SSM_READY, in the Terraform directory run:

~~~powershell
.\connect.ps1
~~~

The script uses the AWS profile from Terraform state unless -Profile is specified, and verifies the caller account against state before opening the tunnel. Keep the tunnel open and in another PowerShell:

~~~powershell
.\wait-ready.ps1
.\claude-local.ps1 -VerifyOnly
~~~

v0.5 verifies the expected model hash-based alias, model path and actual context using the local inference API before making synthetic compatibility requests. The checks cover token counting, Messages, SSE streaming, single/multiple tools and tool-result roundtrips. No generated tool calls are executed. An optional overflow probe is separate from the default suite.

For CLI smoke testing or interactive Claude Code, read [Claude Code compatibility and approval requirements](docs/claude-compatibility.md). Only use an approved local-routing configuration and independently verified outbound isolation. The launcher will not override a host-managed provider or a conflicting explicit provider configuration; stop and consult the administrator if settings conflict. The launcher does not itself enforce the firewall or prove the route used by Claude Code. The loopback-only API is protected by SSM access; the placeholder auth token is not an API secret. Never expose port 8080 publicly.

For diagnostics use an authorized SSM session, journalctl -u local-llm, nvidia-smi and docker logs. If out of memory, reduce context to 16384 or explicitly lower gpu_layers. Dense Q8 models offload layers, not sparse experts.

## Synthetic security evaluation (v0.6)

The bundled 24-case pilot evaluates candidate-finding triage across eight security domains. It supports a completely offline plan, deterministic fixture scoring, per-category metrics, repeated trials and private append-only JSONL reports. It does not execute generated tools or scan real systems.

~~~powershell
python evaluate.py plan
python evaluate.py plan --category application --repeats 2
~~~

For an approved live run against an existing local SSM tunnel, follow [the evaluation framework protocol](docs/evaluation-framework.md). No public/cloud API endpoint, automatic deployment or fallback is supported. A live benchmark consumes already-running EC2 time. The public dataset is a smoke-test baseline, not a held-out test of general security skill.

## Pause, resume and upgrade

Set compute_enabled=false, review plan and apply to remove compute and detach disk. The protected model disk remains billed. Select and validate the model configuration, set true and apply the reviewed plan to resume. To switch model/profile, first reconcile compute=false, then use an explicitly selected model variable file and fresh approval; retained content-addressed GGUF files are reused only when checksum and size match. To change instance type, first disable compute and apply, then change instance_type and spot_max_price, enable compute and apply. Keep the same AZ/subnet. One-time Spot does not automatically resume after interruption. v0.3 polls IMDSv2 for interruption notices, stops services and syncs EBS on a best-effort basis; use the [reliability and recovery runbook](docs/reliability.md) before reconciling and relaunching. An ordinary destroy is deliberately blocked by the model volume's prevent_destroy; for final cleanup, snapshot if needed, explicitly remove the guard and review the destroy plan. Remove unused snapshots too. Spot price maximum is not a total budget cap. Configure budget alerts. v0.2 adds a per-launch estimated compute allowance and guest-side timers (8-hour runtime and 30-minute inference-idle timeout by default). Read [deployment safety](docs/deployment-safety.md) before launch. Termination does not automatically modify Terraform desired state; disable compute and reconcile before any subsequent apply.

## Offline results and reporting (v0.7)

After an approved benchmark, import the private JSONL journal into SQLite and generate an offline comparison dashboard:

~~~powershell
python results.py import private/eval-app-01.jsonl
python results.py compare
python results.py dashboard --out private/dashboard-01.html
Start-Process private/dashboard-01.html
~~~

Python 3.9+; no inference, AWS calls or web server. The importer validates the current bundled dataset, reconstructs metrics and separates comparison cohorts; incomplete results require explicit opt-in. See [Observability and Reporting](docs/observability-reporting.md) for recovery, latency, cost and interpretation limitations.

## Release candidate and validation gates (v1.0)

This is a release candidate, not a validated GA release. Review the [threat model](docs/threat-model.md) and [release validation runbook](docs/release-validation.md). Local CI now uses an isolated archive of the exact committed source, excludes private working-tree configuration/state, and creates commit-bound evidence only after every check passes. Python 3.9+, Terraform 1.7+, PowerShell 7+, Git and Bash are required.

~~~powershell
.\ci-local.ps1
python release_gate.py --ci private/ci-REPLACE.json
~~~

Live acceptance remains mandatory for release review. Use docs/acceptance.example.json as the private checklist template. No automatic release, deployment or live test is triggered by the gate.

## Fast GitHub CI

The [offline CI workflow](.github/workflows/ci.yml) runs on pull requests and pushes to main; once present on the default branch it also supports workflow_dispatch for a full run. Change classification selects Terraform, Python/Bash or PowerShell checks; unknown paths and workflow changes run all checks. Jobs run in parallel after the scope check, with exact-lockfile Terraform provider caching and cancellation of superseded runs. CI uses read-only repository permissions, no AWS secrets, no cloud deployment, no inference and no customer data. Intermediate commits may use [skip ci], but do not skip the final verification commit. Review the stable "CI result" check and the per-job results before merging. A scoped CI pass does not replace full local release evidence.

## Validation status

v1.0 release candidate (includes unmerged v0.2–v0.7 changes). Nine release-gate unit tests passed locally. Earlier test reports are historical and do not establish validation of the current commit; actual model/Claude Code compatibility, network isolation and compaction still require live acceptance. AWS launch, shutdown behavior, GPU runtime, metrics, and Claude Code compatibility require live validation. Terraform provider lockfile is retained. No live security testing or deployment is included. Run `./ci-local.ps1` with Terraform >= 1.7, Python and Bash for offline validation (initial provider installation requires registry access).
