# v1.0 release candidate — release gates and acceptance

## Status
Implementation candidate, not GA. No deployment, release tag, merge, or live approval is implied. v0.2–v1.0 are integrated on main; stabilization changes are reviewed as a separate PR against main. Coordinate merge strategy explicitly; after any merge or source change, CI and acceptance records must reference the resulting exact release commit. Do not treat earlier per-version unit-test runs as validation of this commit.

## Gate A — isolated local CI
Requirements: PowerShell 7+, Git, Terraform >=1.7, Python >=3.9 and working Bash (Git Bash on Windows; the WSL System32 launcher is refused; override with SEC_AI_BASH). The mocked Terraform test step fails unless every run block in tests/guardrails.tftest.hcl executes (a path filter that matches nothing previously exited 0 on Windows). Registry access is required for provider installation; the provider lockfile is read-only. Work from a committed, clean tracked tree. ci-local.ps1 archives HEAD into a new temporary directory, does not copy untracked private tfvars/state, removes inherited AWS_/TF_ variables while running, uses empty AWS config/credentials and disabled IMDS, and runs init without backend, fmt, validate, mocked Terraform tests, PowerShell parse and the full Python suite. With Docker available, the suite also runs in Linux containers without network access; the evidence file lists the versions in `linux_python_versions`, which is empty when Linux was not tested. This is isolation from accidental local configuration, not a sandbox for untrusted code or executables. No AWS credentials or apply required. Fix any errors, commit changes, rerun.

~~~powershell
.\ci-local.ps1
~~~

Only a successful run writes a fresh private/ci-*.json with the exact commit. No PASS record is pre-generated. Keep the actual console logs privately. The gate is not proof of authenticity of those logs.

The GitHub Actions offline workflow is an additional independent regression check. It uses path-based selection for PR/main events, full checks for manual dispatch, and a stable aggregate result. A skipped or scoped remote check does not satisfy Gate A. Retain the local exact-commit CI record and complete live acceptance separately.

## Gate B — live acceptance (separate authorization)
Create private/acceptance.json from docs/acceptance.example.json, replace commit with the exact tested HEAD, and record PASS only after evidence review. Each PASS requires a private evidence reference. A FAIL or PENDING remains blocking.

| Check key | Acceptance criteria |
|---|---|
| account_iam_network | Approved account, dedicated least-privilege SSM profile, restricted operator PassRole/SSM, approved subnet and egress; effective permissions reviewed; preflight mandatory checks pass |
| artifact_provenance | Exact AMI publisher, image digest, model revision, license, bytes and SHA256 verified; pinned runtime supports the selected hardware and model |
| budget_and_external_termination | Current credits and price verified; independent approved means to terminate compute if guest hangs; budget alerts and named operator monitor configured; no automatic relaunch |
| storage_preservation | Confirm intended empty managed disk before first format; back up existing models as appropriate; verify serial, mount, encryption, retained volume and checksum reuse; no EBS replacement |
| gpu_bootstrap_readiness | Approved synthetic launch; verify actual free RAM/VRAM, package/runtime startup, model load, readiness and actual inference; inspect logs for sensitive content |
| api_compatibility | v0.5 synthetic identity, messages, token count, SSE and tool-result suite pass with exact pins; review context-overflow behavior separately |
| spot_and_deadline_recovery | Controlled interruption and guest deadline/failure tests demonstrate actual EC2 termination, no automatic replacement, preserved EBS and successful manual reconciliation; independent termination tested |
| cli_routing_compaction | Administrator-approved routing and independently verified egress including child processes; synthetic CLI smoke, read-only tool use, streaming, compaction, tunnel loss fail-closed; no unapproved fallback |
| benchmark_reporting | Synthetic v0.6 benchmark completes with expected report schema; v0.7 import, metrics, dashboard and partial-run handling verified; no claim of real pentest accuracy |
| security_review | Review threat model, residual risks, configuration, dependency findings and private data controls; resolve or explicitly accept outstanding issues through the authorized owner |

All live checks need approved budget and scope. No automatic provisioning in release gate. Use the existing deployment, reliability, model-management, compatibility and evaluation runbooks. Stop after first material failure, preserve diagnostics, and reconcile compute=false. Verify EC2 terminated and EBS retained.

## Gate C — evidence review
~~~powershell
python release_gate.py --ci private/ci-REPLACE.json
python release_gate.py --ci private/ci-REPLACE.json --acceptance private/acceptance.json
~~~

Exit 1 = invalid/stale/missing evidence or dirty tracked tree; exit 2 = offline CI asserted PASS but live checks pending/failed; exit 0 = RELEASE_REVIEW_READY (all required records assert PASS for this HEAD). This is a local evidence-format and completeness check, not signed attestation or automatic release authorization. No tag or publication command exists. Responsible maintainer reviews the actual evidence and separately authorizes release.

## Changes and remaining limits
Terraform now requires >=1.7 to match mocked tests, rejects placeholder account/subnet/profile inputs, validates storage AZ even without compute, normalizes hash case and enforces exact rendered user-data bytes <=16 KiB before EC2 creation. Bootstrap adds mount-directory safety, rechecks free space before fresh download, handles a complete corrupt partial and limits container PIDs/log size. status.ps1 requires the supplied account to match state before AWS queries. The actual Terraform plan may defer the size check until the EBS ID is known. See threat-model.md.

No acceptance record exists for any commit yet. The live session of 2026-12-24 ([Claude compatibility](claude-compatibility.md)) covered part of Gate B, but its results count only for the commit that was tested. Earlier test reports are historical, not current gate evidence.
