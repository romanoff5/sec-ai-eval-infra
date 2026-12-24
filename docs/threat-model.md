# Threat model — v1.0 release candidate

## Scope and assets
A single-operator synthetic AI evaluation pilot: local workstation, GitHub source, Terraform state and private variables, existing AWS VPC/account, Spot EC2, encrypted EBS, SSM tunnel, pinned llama.cpp CUDA container, GGUF, local Claude CLI, synthetic benchmark and SQLite/HTML results. Local mode replaces AWS with a pinned llama.cpp build on the workstation and adds web tools. No public inbound endpoint, no production or customer data authorization. The workstation, AWS account administrators and approved model sources are trust dependencies.

## Data flow and trust boundaries
1. GitHub -> reviewed committed source -> isolated local CI. Provider packages are installed from the registry using the lockfile. CI uses mocked AWS and does not apply Terraform.
2. Operator -> AWS control plane via approved credentials -> existing subnet, security group, EC2 and EBS. Account allowlist and AZ checks constrain selection. State/plans remain private.
3. EC2 preparation -> approved Ubuntu/NVIDIA/GHCR/Hugging Face egress. Artifact bytes checked against approved digest/size; OS packages and driver/toolkit installation still depend on upstream package trust.
4. Workstation -> SSM -> loopback inference API. Identity check is based on server-reported properties, not attestation. SSM authorizes tunnel establishment, not individual HTTP requests.
5. Synthetic requests -> model -> validated output -> private JSONL -> local SQLite -> escaped static HTML. No generated tools are executed by the benchmark.
6. Claude CLI and its child processes constitute a separate trust boundary. Managed settings, plugins, hooks, file access and egress must be reviewed independently.

## Risk register
| ID | Threat / impact | Current control | Residual risk / release evidence |
|---|---|---|---|
| T01 | Wrong AWS account or region; cost and data exposure | Provider allowlist, STS checks, fixed region/AZ | Verify actual approved account and permissions; state is not authorization |
| T02 | Excess compute spending | Spot price ceiling, session estimate, guest timers, no auto-relaunch | Guest hang or early bootstrap failure; independent termination procedure/control and billing alerts required |
| T03 | Malicious or changed supply-chain artifact | AMI ID, image digest, revision, GGUF SHA256, provider lock | Digest is not authenticity; publisher, license, OS packages and CUDA compatibility need review |
| T04 | Excessive IAM / lateral access | IMDSv2, no ingress, dedicated SSM-only role requirement | Existing role, egress, route, NACL and session policies not provisioned or proven by code |
| T05 | Local API impersonation or unauthorized requests | SSM tunnel, loopback, model alias/path/context validation | No real HTTP authentication, same-host processes can access endpoint; not remote attestation. llama-server reflects any Origin by default, so the bootstrap sets `--cors-origins localhost --no-ui --no-slots`; this stops browser pages reading responses, not local programs |
| T06 | EBS data loss / wrong disk | Encrypted separate volume, prevent_destroy, serial/mount verification, ext4 checks | Formatting still assumes signature-free managed volume is intended empty; backup and confirm volume identity before first launch |
| T07 | Model or container runtime compromise | Read-only model mount, dropped capabilities, no-new-privileges, PID and log limits | Container runs on shared kernel; outbound access and untrusted model parsing remain risks |
| T08 | Client data leakage through CLI or logs | Synthetic-only benchmark, private paths, fail-closed routing evidence bound to client/runtime, persistent exact-program outbound firewall block | Other executables, descendants, WSL, local proxies and remote hosts remain outside the program rule; independently review authorized tool egress and logs; no sensitive data until separately authorized |
| T09 | Benchmark/result manipulation | Dataset hash, deterministic scoring, journal validation, cohort comparison | Fabricated consistent journal, editable SQLite, public ground truth; no signed evidence or blind benchmark |
| T10 | CI contamination / accidental deployment | Git archive, mock test filter, removed AWS/TF environment, isolated config | Trusted local executable/PATH, source and registry required; not a sandbox for malicious commits |
| T11 | Interrupted compute, stale state, incomplete results | Spot handler, retained EBS, partial journal recovery, manual reconciliation | Best effort shutdown, lost in-flight data, operator must verify actual state and cost |
| T13 | Over-privileged instance role: any host process can obtain role credentials from IMDS | IMDSv2 with hop limit 1 (container cannot reach IMDS), mandatory preflight profile_least_privilege check | Exact AWS-managed SSM core attachment and no inline policies required; trust policy and effective permissions still require operator review |
| T14 | Guest controls silently not armed (CRLF user data from a Windows checkout) | .gitattributes eol=lf, CRLF normalization and a no-CR precondition in Terraform, regression test | Other user-data corruption is still only caught by guest behavior; verify timers on first live launch |
| T16 | Launch blocked by organization policy after storage is created (partial apply) | Mandatory RunInstances dry-run in preflight evaluates IAM, PassRole and SCP for the planned launch shape | Dry run does not evaluate capacity, quota or later API calls (attach, SSM); retained SG is passed when available; a partial apply leaves billable storage that is reconciled with compute=false |
| T15 | Open tunnel extends compute lifetime | Session-aware idle bound is finite (<= 480 min, default 120) and the runtime deadline always applies | A forgotten open tunnel keeps compute up to the connected idle bound; stop compute when done |
| T17 | Local mode: prompt injection from web pages, or prompts sent out by a tool | Shell commands keep their permission prompts; page text is labelled as information; `fetch` refuses addresses that are not public, redirects included; `--isolated` removes the web tools and requires the firewall rule and evidence | Internet access is on by default at the operator's request; the model can still be misled by what it reads and can send data inside a public address. A device with its own public address counts as public |
| T18 | `claudeConfigDir`: a plugin, hook or MCP server in the separate settings folder acts on hostile page or scan content, or sends data out | Opt-in; the normal Claude folder and any folder with a sign-in are refused; routing evidence is bound to the folder path; permission rules in that folder apply | The folder contents are not checked. MCP servers and tools have their own network access. Leave the option empty for data that must not leave the PC or the approved server |
| T12 | Malformed / stalled API response | Body/line limits, socket timeout, schema checks, stop-on-failure | Elapsed checks are not a hard wall-clock deadline; external timeout and instance shutdown remain needed |

## Release policy
The threat model is a source review, not an independent penetration test. The pilot cannot be called validated until the exact commit passes local CI and all live acceptance items in release-validation.md have reviewed evidence. Material residual risks must be accepted by the responsible owner; client data, additional IAM, external services and automatic relaunch are out of scope. Do not circumvent managed controls.

Launch safeguards also require a current exact-pool Spot quote and explicitly authorized AZ. Capacity remains unknown before a real request; provider timeout, per-launch cost estimate and guest shutdown are not absolute account billing caps. Existing EBS cannot be migrated automatically; see reliability.md.

The Claude launcher is non-elevated; a separately authorized administrator installs and removes only the exact-program persistent firewall rule. ActiveStore is checked before launch; the check is not continuous policy attestation and cannot enforce arbitrary child-process network isolation. Routing reports are unsigned local evidence, not a trust anchor.
