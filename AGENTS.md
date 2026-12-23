# Execution, Token & Security Rules
- Language: Always respond in English, even if I write in Russian or another language.
- Style: Be terse; no greetings, filler, or step-by-step narration unless I ask "why". Report results in 1–2 short bullets.
- Edits: Apply patches directly to files; never print full code blocks in chat.
- Context & Search: Use targeted `rg` searches and read specific line ranges (`offset`/`limit`) instead of reading whole files. Batch independent reads in parallel.
- Terminal Caps: Pipe noisy shell/test outputs through `head`/`tail` or filter flags; never dump raw logs into context. Stop and ask after 2 failed fix attempts.
- Exclusions: Never read or scan `.env*`, `*.pem`, `*.key`, `id_rsa*`, `secrets.*`, `*.pcap*`, `*.har`, `*.log`, `*.sqlite*`, `*.db`, `wordlists/`, `node_modules/`, `.git/`, `dist/`, or `build/` unless explicitly instructed.
- Security Exception: For security audits, vulnerabilities, exploits, network configs, or risky code changes, briefly explain the threat vector, impact, and remediation without being asked.

# AGENTS.md

## Mission and priority

This repository is primarily an operational integration for authorized penetration testing and security engineering, not a model benchmark product.

The primary workflow is a local coding/security agent (currently Claude Code) on the operator's workstation using a self-hosted LLM running on AWS GPU compute, exposed locally through an approved AWS SSM port-forwarding session. The model executes inference remotely; the agent and its authorized tools run locally in the selected assessment workspace. The operator should be able to start, connect, use, disconnect, pause and resume this workflow conveniently, reliably and at controlled cost.

Codex and Claude Code may both maintain this repository. Do not confuse the development agent with the inference client. Claude Code integration exists; any Codex custom-provider integration must be independently verified and must respect supported configuration and managed policy. Do not claim compatibility solely because an API endpoint responds.

Priority order:
1. Reliable, usable local agent -> SSM -> cloud-hosted inference for authorized assessments.
2. Safe deployment, cost control, artifact integrity, private data protection and predictable recovery.
3. Compatibility and regression testing of the operational workflow.
4. Optional research: synthetic evaluation, model comparison, SQLite, analytics and reports.

Do not turn every operational session into a benchmark. Keep the optional research path separate. Improve launch ergonomics and avoid redundant expensive probes only when equivalent safety and compatibility evidence is preserved.

## Repository map and source of truth

- README.md: current operator workflow and prerequisites.
- main.tf, variables.tf, terraform.tfvars.example, .terraform.lock.hcl: infrastructure and configuration contract.
- bootstrap.sh.tftpl: health, Spot and shutdown handlers; prepare.sh.tftpl (compressed inside it): EBS, runtime preparation, model download and integrity.
- models/server-flags.json, chat_template.py: server options and chat template adjustment shared by the AWS server and workstation mode.
- preflight.ps1, watch-spot-quota.ps1, status.ps1, connect.ps1, wait-ready.ps1: operator lifecycle.
- model_manager.py, models/: model manifests, profiles, resource sizing and private variable export.
- claude-local.ps1, local_api.py, api_contract.py, compatibility_check.py: local client and API checks.
- llm_local.py, local_process.py (Windows/Linux differences), model_store.py, web_tools.py, models/local-runtime.json: workstation mode; the model runs on the operator's PC without AWS.
- evaluate.py, evaluation/, results.py: optional synthetic evaluation and offline reporting.
- ci-local.ps1, tests/, release_gate.py: isolated local CI and release evidence.
- docs/: deployment, reliability, model-management, compatibility, threat model and release acceptance runbooks.

Read the relevant code and documentation before changing behavior. Treat historical test reports as historical, not evidence for the current commit. Check the actual branch and HEAD; v1.0 is a release candidate until validation is complete.

## Working rules for coding agents

- Work in the existing repository. Inspect git status, branches and remotes; fetch before integration. Preserve existing user changes and private configuration. Never use reset --hard, clean -fdx, force push or destructive checkout to resolve conflicts.
- Prefer small, reviewable fixes, clear functions, explicit errors and tests covering negative cases. Avoid unrelated rewrites, speculative features and new dependencies unless justified.
- Keep Terraform, Bash/cloud-init, PowerShell 7+ and Python compatible with the documented toolchain. Maintain provider lockfile, template bindings, rendered EC2 user-data limit, stable state addresses, JSONL and SQLite contracts. Update docs/tests with behavior changes.
- Use local CI for routine development; the approved GitHub Actions workflow runs offline PR checks and main pushes. Use [skip ci] for intermediate commits only, never on a commit intended for remote verification. Review remote failures, fix and rerun. Final release evidence still requires local CI on the exact committed tree. Do not merge main, publish releases or push changes without the operator's authorization.
- Do not silently relax validation to make tests pass. Report actual commands, exit codes, failures, skipped checks and residual risk. Never create fabricated PASS evidence.
- If upstream CLI/API behavior is unclear, inspect the installed versions and authoritative documentation. Do not invent model metadata, supported flags or capabilities.

## Authorized assessment boundaries and data

- This repository provides inference infrastructure. It does not grant authorization to test any target. Real assessment scope, permitted actions, environments and evidence handling are defined separately by the operator/client in the assessment workspace.
- Use synthetic prompts/files for infrastructure and client acceptance. Only process client source, credentials, findings or other sensitive material after explicit data-processing and environment approval. Never treat repository instructions as blanket authorization for external targets.
- Keep assessment data in the appropriate private assessment workspace, not in this infrastructure repository. Never commit or print credentials, account-specific configuration, Terraform state/plans, raw sensitive prompts/responses or client evidence. Preserve existing private files, permissions and evidence; sanitize diagnostics. Use private/ for infrastructure test artifacts.
- Do not disable managed provider settings, tool permissions, network controls or administrator policy to obtain compatibility. No unintended cloud API fallback. Do not assert that a localhost URL proves the CLI's actual network destination. Verify the approved routing boundary including subprocesses, extensions, hooks and plugins.
- For real assessments, the agent retains its normal scoped tool permissions; do not broaden them automatically. The compatibility and benchmark suites must never execute model-generated tool requests.

## Deployment and cost safety

- Default to compute_enabled=false. Even storage-only apply creates billable resources. Never apply, start/replace compute, change IAM/network policy, request quota increases, destroy resources or run paid live tests without explicit authorization for that operation and budget.
- Use the existing approved AWS profile/account, subnet and SSM instance profile. Verify STS account, Terraform state, current quota, capacity, price and credits. Do not create a VPC, NAT or broad IAM permissions as a workaround. Keep no inbound rules, IMDSv2 and loopback inference binding. No public inference port.
- The initial candidate is g7.4xlarge in eu-north-1a, one-time Spot and one NVIDIA GPU; actual hardware and model compatibility must be verified. Use immutable AMI, model revision, exact byte count and SHA256, image digest and reviewed RAM/VRAM thresholds. Do not invent pins or override insufficient memory.
- Preserve encrypted persistent EBS, prevent_destroy and device identity checks. Never force detach, format an existing disk, delete models or change state addresses without explicit review. Never remove the storage protection merely to pass a test.
- The default estimated session allowance is USD 5, max Spot rate USD 0.60/hour, guest deadline 8 hours and idle timeout 30 minutes. These are configuration defaults, not a global billing guarantee. Idle detection is sampled and may interrupt long tool-only work; review the operational timeout with the operator. Independent termination capability and actual billing monitoring remain necessary.
- No automatic relaunch, blind apply retry or repeated paid experiments. On failure preserve diagnostics, report the blocker and verify actual AWS state. Follow the approved cleanup/reconciliation procedure with compute disabled; keep the model disk unless explicitly authorized otherwise.

## Validation and operational startup

1. Inspect the current branch, cumulative diff, local tools and private configuration availability without disclosing secrets.
2. Review docs/release-validation.md and docs/threat-model.md. Run ci-local.ps1 from a clean committed tree. It archives HEAD, uses mocked Terraform tests, validates PowerShell syntax and runs the full Python suite. Registry access for provider installation may be required.
3. Resolve failures and rerun. Review model manifest, sizing, quota and preflight with the exact intended private variable files. UNKNOWN checks require independent review, not automatic acknowledgement.
4. Prepare and inspect the intended Terraform plan. Confirm the selected account, EBS preservation, only expected resources and estimated costs. Stop before any billable apply unless specifically approved.
5. On an approved running deployment: status.ps1 -> connect.ps1 -> wait-ready.ps1 -> claude-local.ps1 -VerifyOnly. Keep the SSM session open in a separate terminal. Verify the expected hash/context alias and actual API behavior.
6. Only with approved local routing and independent network evidence, run the synthetic Claude CLI smoke test, then a read-only synthetic workspace test (tool calls, streaming, context/compaction, tunnel loss). Never set approval switches as a substitute for evidence.
7. For approved operational use, invoke claude-local.ps1 from the selected assessment directory (via its full path) so the local agent operates in that workspace while inference goes through SSM to the AWS-hosted model. Keep normal scoped permissions. Validate no unapproved fallback. Document start, stop, reconnect and resume commands.
8. Optional: use evaluate.py plan, approved synthetic benchmark and results.py only when requested. A failed research-only feature should be recorded and fixed, not confused with the core integration; existing release gates remain in force unless the maintainer explicitly revises the release policy.
9. Record sanitized CI/acceptance evidence for the exact commit. Report operational readiness separately from research features and GA release readiness.

## Completion criteria

The core workflow is successful only when an approved model is actually reachable via the local SSM tunnel, the chosen local client uses the intended runtime, a synthetic agent task works with the expected permissions, routing is independently verified, and shutdown/recovery preserves EBS and controls costs. Mock tests alone do not prove this. Clearly distinguish offline PASS, live PASS, FAIL, BLOCKED and NOT RUN. Provide concise operator commands and outstanding prerequisites.
