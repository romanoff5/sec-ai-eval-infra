# Changelog

## Unreleased — v1.1 groundwork
- Fixed: `launch-diagnostics` names a Spot interruption. It called one a normal guest shutdown, because the guest shuts itself down when the notice arrives. Needs the read-only permission `ec2:DescribeSpotInstanceRequests`. Not verified live yet.
- Fixed: the reason for a guest shutdown is also kept on the model disk, and the next guest shows it. Changes user data. Verified live on 2026-12-25 with an idle shutdown.
- Fixed: for a running guest, `launch-diagnostics` no longer says that the shutdown reason is missing.
- Changed: the guest no longer writes systemd status lines to the console, so that the reason for a shutdown is not pushed out. In a live test the reason was still missing, because AWS had no new console copy.
- Added: files and steps for a Spot interruption test with AWS FIS. Passed live on 2026-12-25: clean stop, no relaunch, disk reused.
- **Fixed: long sessions could fail.** llama-server puts text that follows a tool result before that result, so the model often answered Claude Code's request for a summary with a tool call. 4 of 5 automatic compactions failed on AWS (live, 2026-12-25). The adjusted chat template restores the order in both modes. The next start runs the full API check once.
- Changed: an AWS launch verifies the model files in reverse order and downloads the container image at the same time. The server then finds the first file in memory: loading took 36 seconds instead of 3.5 minutes on a live guest. Changes user data.
- Verified live on AWS (2026-12-25): both outside controls, the idle shutdown, the container limits and llama.cpp b13681.
- Added: `llm.ps1 work` runs a whole session in one terminal and offers to stop compute at the end.
- Added: `status` shows how long the instance has run, an estimate of the compute cost and when the session ends itself.
- Added: `client_check.py local|aws` tests the real client: a coding task, compaction and optionally a plugin agent.
- Added: a warning when plugins, hooks or MCP servers in `claudeConfigDir` changed after the routing check.
- Added: `launch-diagnostics` says who ended the instance: the guest, the AWS schedule, the hung-guest alarm, a Spot interruption, or a person or tool with its role.
- Added: `fetch` can return the links of a page, so an agent can follow documentation. A page over 3 MiB is refused instead of cut without a notice.
- Fixed: `connect.ps1` allowed three reconnects for the whole day. The count now starts again after a tunnel has worked for five minutes.
- Fixed: `diagnostics -Remote` showed no server log on a healthy guest.
- Fixed: the `fetch` web tool returned PDF and image files as unreadable text; it now refuses them.
- **Action needed before the next AWS launch:** an administrator creates one IAM role and `termination_role` is set in the infrastructure tfvars ([operations](docs/operations.md#termination-from-outside-the-guest-administrator-creates-one-role)). Preflight fails without it.
- Added: two controls outside the guest terminate an instance whose own timers do not work: a scheduled deadline 30 minutes after `max_runtime_hours`, and an alarm on failed EC2 status checks. `status` shows both. Tested with mocked AWS only.
- Changed: the guest installs no packages. The AMI must contain the NVIDIA driver, Docker and the container toolkit, and the guest records their versions. Changes user data; not run live yet.
- Security: the inference container runs as a non-root user with a read-only filesystem and a memory limit, and cannot open connections. Changes user data; not run live yet.
- Changed: `start` refuses a reviewed plan that is older than 15 minutes.
- Added: `runtime_options` in a model profile set batch size, threads, KV type, MoE offload and prompt cache in both modes, within checked ranges. The sizing takes the KV type into account.
- Added: `llm_local.py models` and `llm.ps1 diagnostics -Remote` list model files and mark those that no profile uses. `llm_local.py clear-prompts` deletes saved conversations after a confirmation.
- Added: dataset registry and a second dataset with 21 tasks; `evaluate.py run --local` evaluates the model on this PC; time to first token and peak memory are measured. Journals made before still import with the same results.
- Changed: local mode uses llama.cpp b13681. Tested live on Windows with thinking off; thinking stays off, because streaming still fails with it on. Run `llm_local.py fetch` once.
- Fixed: the dataset hash depended on the line endings of the checkout, so a journal made on Windows could not be imported on Linux.
- Security: the `fetch` web tool reads public addresses only. Before, it also read pages on this PC and the local network, without a permission prompt, so text on a web page could have made the model read an internal service. Redirects are checked too, and the system proxy is not used.
- Added: `claudeConfigDir` in both private configs starts Claude Code with a separate settings folder instead of `--bare`, so plugins, agents, skills and MCP servers work with a self-hosted model. Routing evidence records the mode; reports taken with `--bare` do not cover it.
- Fixed: the cached API check now also covers the server options and the chat template, and `llm_local.py vscode` uses it. Before, a changed option such as `--moe-cache-fit` could reuse an old PASS for 7 days. The next start runs the full check once.
- Added: `ci-local.ps1` runs the Python suite on Linux in Docker containers when Docker is available, and records it in the evidence file.
- Added: v1.1 architecture audit and roadmap (docs/v1.1-architecture-audit.md, docs/v1.1-roadmap.md).
- Fixed: `llm.ps1 start`/`resume` refuse a profile whose context Claude Code would reject, before any paid step (`-AllowSmallContext` for API/evaluation use); `-Model auto` skips such profiles. Example config and README now use a 128K profile; added `performance-128k`.
- Fixed: `start` without local state refuses to create a second deployment when project-tagged instances or volumes exist (`-AllowSecondDeployment` for a reviewed separate one). Added read-only `llm.ps1 orphans`.
- Fixed: `status.ps1` checks the configured authorized AZ instead of a fixed eu-north-1a.
- Security: llama-server runs with `--cors-origins localhost --no-ui --no-slots`, so web pages cannot read the unauthenticated API through the tunnel. Requires an image that supports these flags (documented at b12855); changes user data. Run live on 2026-12-24 with image b13642.
- Added: local mode (`llm_local.py`): runs a pinned llama.cpp build and verified model files on a Windows PC, without AWS or Terraform, and starts Claude Code with web search (SearXNG) and page-fetch tools. The server alias prefix keeps local and AWS sessions apart. `-Isolated` restores the firewall and evidence requirements.
- Changed: local mode is now `python llm_local.py <command>` for Windows and Linux and replaces `llm-local.ps1`; the commands keep their names, and options use the `--name` form. Private configuration and models stay as they are. The Linux build is pinned but has only been tested with a stand-in server.
- Changed: the AWS server uses the same options file (`models/server-flags.json`) and chat template adjustment as local mode. The preparation script moved to `prepare.sh.tftpl` and is compressed in the user data, so models with up to 16 files fit; before, only 4 did. Run live on 2026-12-24 with 2 files.
- Added: `llm_local.py vscode` opens VS Code in a separate profile where the Claude Code extension uses the local model, and starts the model first if needed (`--desktop` shows progress in a window and reopens the last project, for a desktop shortcut; `stop --desktop` is its counterpart). With `searchContainer` set it also starts the SearXNG container. New conversations there start in manual mode, and a `CLAUDE.md` with short notes for the local model is created once. `start` adjusts the Qwen4 chat template (`chat_template.py`) so effort levels and tool-search results no longer fail with HTTP 400/500.
- Removed: `desktop-config`. Claude Desktop accepts only Anthropic models in its third-party inference mode, so the file could not be used.
- Fixed: the local-mode example config no longer uses `--moe-cache-fit`, which gave wrong output with build b13645; it uses `--cpu-moe`. Added the `performance-192k` runtime profile, run live in local mode only.
- Fixed: with server reasoning `off`, Claude Code no longer sends an effort level or thinking request, which the Qwen4 template rejects with HTTP 500. Applies to both modes; run live in local mode only.
- Added: split GGUF models (manifest schema 2, `model_parts`): identity over the ordered part checksums, per-part verification, space check for the whole model before any download, resume of missing parts only, one repository subfolder. Optional `lazy_bytes` sizing needs `--allow-lazy`. Single-file profiles and caches are unchanged; user data changes. Run live on 2026-12-24 with 2 files.
- Changed: `ci-local.ps1` runs the Python suite on 3.13 and 3.14 in parallel when installed and records the versions in the evidence file.
- Added: `promptCacheMiB` in the local mode config keeps already read prompts on disk, so a saved chat continues faster after a restart. Off by default, because the files contain the conversations.
- Changed: on Windows, `llm_local.py stop` lets the server exit normally before forcing it.
- Changed: the `multiple_tools` check accepts the two calls in one reply or in consecutive replies, because Qwen4 Cyber usually calls one tool at a time. Duplicate, missing or wrong calls still fail.
- Verified live on AWS (2026-12-24): Qwen4 Cyber with split files and image b13642, enforced routing evidence, a Claude Code task, compaction and tunnel loss. Results are in docs/claude-compatibility.md.
- Fixed: Ubuntu's automatic upgrade restarted the model server and ended a paid session (live, 2026-12-24). The guest now turns it off before installing packages. Changes user data; confirmed in the next session.
- Added: before every power-off the guest writes a short, sanitized reason to the EC2 console, and `llm.ps1 launch-diagnostics` shows it. The report worked live on 2026-12-24. Changes user data.
- Added: `start` and `stop` copy the Terraform state before and after each apply (`stateBackupDir`), and `status` warns when the current state has no copy.
- Fixed: a state without a model disk is reported as `NO_STORAGE` instead of `UNKNOWN`. `start` can create a new disk after the usual checks, and `stop` no longer plans one. The runbook for replacing the disk is in docs/reliability.md.
- Added: F1, cost per confirmed detection and cost per million output tokens in evaluation reports.

## Unreleased — integration stabilization
- Security P1: require local schema-v2 enforced routing evidence bound to the exact client executable/runtime and active persistent program-specific Windows Firewall rule; remove acknowledgement-only bypass and keep interactive sessions non-elevated. Administrator manages the exact-program rule separately, leaving other tools and SSM unaffected. No full process-tree isolation is claimed.
- Added: exact-pool Spot price gate and informational alternatives, explicit authorized AZ, retained EBS/AZ checks, existing SG dry-run parity, bounded provider create timeout and read-only launch failure diagnostics.
- Fixed: Claude Code runs with `--bare` (no user/plugin hooks, OAuth/keychain reads, prefetches or CLAUDE.md discovery). A plugin SessionStart hook injected a mid-conversation system message (HTTP 500 from the chat template) and unrelated user-level context reached the prompt. Contexts below Claude Code's 100k compaction floor are refused. routing-check records timeouts, connection attempts, a stderr tail and a debug log; operator scripts require PowerShell 7.
- Added: `llm.ps1 routing-check [-EnforceOutboundBlock]`: tool-less Claude CLI request with process-tree TCP capture, optional temporary firewall block and llama.cpp token proof; writes a JSON report for `routingEvidenceRef`, which `llm.ps1 claude` validates (PASS, same Claude Code version).
- Added: `reasoning` profile setting (`auto` default, `off` passes `--reasoning off` to llama-server). llama.cpp b12855 with reasoning on misorders Anthropic stream blocks and turns tool calls drafted inside reasoning into real calls; `off` passed the full live suite. Reasoning mode is bound into the cached compatibility evidence.
- Added: opt-in On-Demand (`purchase_option = "on-demand"` in a profile plus `llm.ps1 -AllowOnDemand`), with reviewed `on_demand_price_usd` checked against the AWS Price List, the On-Demand G/VT quota and the per-launch cost cap. Spot remains the default; auto-selection never picks On-Demand.
- Added: `llm.ps1 -Model auto` picks the cheapest eligible operator-approved profile by current Spot price, placement score and quota; no automatic fallback after a failed launch.
- Added: `balanced-128k` runtime profile (Q6_K, 131072 tokens).
- Fixed: Spot launch left a running, tainted, unattached instance: provider 6.74 follows RunInstances with ModifyInstanceAttribute for `instance_initiated_shutdown_behavior`, which EC2 rejects for Spot. The setting now comes from a per-launch `aws_launch_template` (RunInstances only), with a postcondition that the launched instance terminates on guest poweroff.
- Fixed: provider `max_retries = 3` so a capacity-rejected Spot launch fails fast; the create timeout never bounded RunInstances retries (live launch retried InsufficientInstanceCapacity for over 30 minutes).
- Security: require an actual AWS-managed SSM-only instance profile (no extra/inline policies); generic acknowledgement no longer overrides profile failures or missing price data.
- Added: behavioral offline tests for pricing, profile policies, retained volume and AWS failure categories; manual AZ migration runbook.
- Fixed: Windows local CI recorded a mocked Terraform test PASS after running zero tests (path filter separator); now counts executed runs.
- Fixed: Windows checkouts rendered CRLF EC2 user data that never executes (no guest deadline/idle/Spot handlers); .gitattributes plus Terraform normalization and precondition.
- Fixed: disabling compute detached a mounted model volume from a running guest; attachment now uses skip_destroy and EC2 detaches after shutdown.
- Fixed: offline tests used the WSL bash launcher on Windows and CRLF-translated pipes; Git Bash is resolved explicitly.
- Fixed: JSON nesting limit relied on RecursionError, which Python 3.14 no longer raises.
- Added: llm.ps1 unified operator CLI, docs/operations.md, session-aware idle bound, tunnel keepalive/reconnect, configurable local port, compatibility evidence reuse, instance-role least-privilege preflight check, balanced-64k profile and --instance-type export.
- CI: node24 action pins, Python 3.13 and 3.14, mocked-test run count assertion.
- Added: mandatory RunInstances dry-run preflight check; a live apply had failed on an organization SCP (DenySpotMarket) only after the model volume was created.

## v1.0-rc — unreleased
- Isolated commit-bound local CI, evidence format, release gate and live acceptance checklist.
- Terraform version/inputs, storage AZ and rendered user data guardrails.
- Bootstrap mount/cache robustness and bounded container logging/PIDs.
- State-bound status account check.
- Threat model and explicit residual risks.
- Release gate unit tests; full target-environment CI and live validation pending.

## v0.7 — implementation candidate
Offline SQLite, journal validation, cohort reporting, latency/cost analytics and static HTML.
## v0.6 — implementation candidate
Synthetic candidate-finding triage dataset, deterministic scoring and local evaluation runner.
## v0.5 — implementation candidate
Model identity, Anthropic-compatible API tests and guarded Claude CLI launcher.
## v0.4 — implementation candidate
Model manifest, resource sizing, profiles and checksum-addressed GGUF cache.
## v0.3 — implementation candidate
Spot interruption, EBS validation, readiness/health checks and recovery.
## v0.2 — implementation candidate
Account guardrails, immutable artifacts, bounded bootstrap, estimated session cost and preflight.
## v0.1
Initial Terraform, Spot, EBS and SSM pilot.
