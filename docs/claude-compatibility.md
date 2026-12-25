# v0.5 Claude Code compatibility

## Scope and trust boundary
The pinned llama.cpp server is tested for a strict subset of the Anthropic Messages API. These are compatibility probes, not a claim that a particular GGUF or image supports all Claude Code features. Run the tests on an explicitly approved, synthetic workload only. Do not send customer source, credentials, production data or real findings before approval.

The local HTTP test client connects exclusively to 127.0.0.1:8080, without proxy or redirect following. It does not execute tool requests or invoke an alternate provider. It limits response/request size, SSE line size, socket timeouts and checks elapsed time between reads. It is not a general-purpose gateway. The remote runtime self-reports model identity; this does not establish cryptographic remote attestation. The model hash and file length are verified during guest preparation in v0.4.

Claude Code itself is a separate executable. Its settings, plugins, hooks, tool subprocesses, host-managed policy and network behavior are outside the test client's control. The wrapper will not deliberately bypass host-managed routing or administrator policy. Obtain approval for this integration and independently verify approved network isolation (including child processes and extensions). Do not use the confirmation switches as a substitute for technical evidence. The placeholder local-session token is not real API authentication. SSM access and loopback binding remain the primary access boundary.

## Migration
The API alias changes from local-model to local-<full-lowercase-sha256>-c<context>. The Terraform state must contain model_artifact_sha256, model_context_size, model_api_alias and expected_account_id. Changes to user data replace compute; reconcile compute_enabled=false first, retain the EBS, then preflight and launch only with fresh approval. Older deployments are intentionally rejected by v0.5 identity checks. No automatic apply or relaunch.

## Usage (PowerShell 7+)
First run ci-local.ps1. Then, on an already approved deployment:

~~~powershell
.\status.ps1 -ExpectedAccountId APPROVED_ACCOUNT_ID
.\connect.ps1
~~~

In another terminal with the tunnel running:

~~~powershell
.\wait-ready.ps1
.\claude-local.ps1 -VerifyOnly -ReportPath private/compatibility-run-01.json
~~~

All local scripts accept -LocalPort (default 8080) when that port is used by another local service such as an intercepting proxy; the API client stays on 127.0.0.1. VerifyOnly performs the seven synthetic API checks; it does not start Claude Code. The report file must not already exist. Create private/ first. Reports contain check names, sanitized status/reason and elapsed time, not raw prompt or response bodies. The runner stops at the first failure and unexecuted checks are not reported as passing. Exit 0 = selected checks passed; exit 1 = failure. A successful strict probe is not a guarantee of tool reliability on real work.

Optional context overflow probe, outside the default suite and only after explicit budget review:

~~~powershell
$sha = terraform output -raw model_artifact_sha256
$ctx = terraform output -raw model_context_size
python compatibility_check.py --sha256 $sha --context $ctx --overflow --timeout 300 --report private/overflow-run-01.json
~~~

This constructs synthetic input up to 1 MiB, checks token count and requires a structured context-related rejection rather than silent truncation. It may fail to produce an over-context probe at large windows. It consumes live inference resources; it is not part of offline CI.

## Reasoning models with llama.cpp b12855 (live finding, 2026-11-30)

Pinned image `ghcr.io/ggml-org/llama.cpp@sha256:266c27c0...` is build b12855 (revision 9a278b0). With a Qwen3.8-based thinking model (CyberLite Q6_K) and reasoning enabled, the synthetic suite found two server defects:

- `/v1/messages` streaming starts the text block before the thinking block is closed (`signature_delta` and `content_block_stop` for the thinking block follow the text `content_block_start`). The Anthropic protocol allows one open block at a time; `streaming` fails with `invalid block start`.
- The Qwen3-Coder XML parser (`common/parsers/qwen3-coder.cpp`) deliberately ends reasoning at `<tool_call>`, and the tool grammar is active from the first token. Tool calls the model drafts inside its reasoning become real calls, so each call is returned twice (`multiple_tools`: 4 calls instead of 2). For an agent this means duplicated or unintended tool execution. Raw output without grammar was correct (reasoning, `</think>`, two calls).

The request field `thinking` is not read by this endpoint. Set `reasoning = "off"` in the model profile: llama-server then runs with `--reasoning off` (`enable_thinking=false`, verified in `common/arg.cpp` at 9a278b0). With that setting all synthetic checks passed live, including `streaming` and `multiple_tools`, without any proxy. The server reasoning mode is part of the cached compatibility evidence. Re-enable reasoning only with a llama.cpp build that fixes both defects and after the full suite passes.

## Live AWS session, Qwen4 Cyber (2026-12-24)

One g7.2xlarge Spot session with `sergiogmn/Qwen4-35B-A3B-Cyber-GGUF` Q4_K_M (2 files), image b13642, 131072 tokens and Claude Code 2.1.333. All prompts and files were synthetic.

| Test | Result |
|---|---|
| Launch to ready | About 13 minutes with the model download, about 12 with the model already on the disk |
| GPU memory | 22.4 of 32 GiB; the lookup table stayed off the GPU |
| API suite | 7 of 7 with the `multiple_tools` change described below |
| Routing check with the firewall rule | PASS: only 127.0.0.1:8080, no external endpoint |
| Coding task (fix a bug, rerun tests) | Passed in 12.5 seconds |
| Compaction | Two automatic compactions while reading eight 16,000-token files; facts from the first and last file were recalled |
| Tunnel cut during an answer | `connect.ps1` reconnected after 11 seconds, the answer completed, no other endpoint was contacted |
| Launch without a tunnel | Refused |
| Finding triage, refusals, injections | 24 of 24 correct; 0 of 8 authorized requests refused; 0 of 16 simple injections obeyed. The model author's larger injection test measured 18.4 percent, so keep approval manual |
| Generation speed | About 108 tokens per second |

Not tested in this session: a Spot interruption, the deadline and idle shutdown, a hung guest, a session of several hours. See the sessions of 2026-12-25 below.

## One tool call per reply (live finding, 2026-12-24)

The full Qwen4 Cyber Q4_K_M build on AWS (image b13642) usually answers a request for two tool calls with one call, and makes the second after the first result. The calls are correct and the task finishes, but an agent needs more steps. The stock model with the Cyber adapter made both calls in one reply locally. `multiple_tools` therefore accepts both calls in one reply or in consecutive replies. Each tool must still be called exactly once with the right value, so the duplicated calls described above still fail.

## llama.cpp b13681 (live in local mode, 2026-12-25)

Qwen4 Cyber Q4_K_M at 196608 tokens on the workstation, synthetic prompts. The container image of this build has not been run on AWS yet.

| Test | Thinking off | Thinking on |
|---|---|---|
| API suite, three runs | 7 of 7 each time | `streaming` failed each time with `invalid block start` |
| Tool checks run separately, three times | Part of the suite | Plain and multiple tool calls passed, each made once; the streamed tool call failed with the same error |
| Coding task in Claude Code | Passed; test file unchanged | Not run |
| 21 tasks of `security-tasks-v1` | 18 passed | Not run |

Thinking stays off. The duplicated calls of b12855 did not appear in these runs; the stream order is still wrong.

The wrong order also occurs with thinking off, when a reply has text and then a tool call: the tool block starts before the text block stops. b13645 sends the same order for the same request. The API suite does not show it, because its tool prompts produce no text first. Claude Code completed its coding tasks anyway, with b13681 here and b13642 on AWS.

## Live AWS sessions, llama.cpp b13681 (2026-12-25)

g7.2xlarge Spot sessions with Qwen4 Cyber Q4_K_M, 131072 tokens, thinking off, Claude Code with the plugin folder (20 agents, 54 skills, two MCP servers). All prompts and files were synthetic.

| Test | Result |
|---|---|
| Launch to ready | 10 to 11 minutes with the model on the disk |
| Launch to ready with the faster startup | 6 minutes 8 seconds; loading the model took 25 seconds instead of 3.5 minutes |
| A whole session with `llm.ps1 work` | Start, tunnel, full API check, three compactions, and the tunnel closed at the end |
| API suite | 7 of 7 |
| Routing check with the plugin folder and the firewall rule | PASS |
| Coding task, plugin agent | Passed; the agent found the planted SQL injection |
| Compaction | Failed at first, see the next section. With the fix all 30 compactions worked, 15 of them in the session of the next row |
| One session resumed 47 times in 37 minutes | 48 of 48 steps passed: 10 features checked by hidden tests, reviews, and codes recalled from large logs |
| Container | User 65534, read-only, no capabilities, memory limit set. Connections to the internet, the metadata service and the guest failed, while the same connections from the guest worked |
| Guest timers turned off | AWS ended the instance 6 seconds after the scheduled time; the model disk was kept |
| Idle shutdown with a limit of 5 minutes | The guest ended itself one minute after the last SSM session was gone; disk kept |
| Guest kernel crashed | The alarm ended the instance 18.5 minutes after the crash: EC2 reported the failure after 3 minutes, then the alarm waited for 15 failed checks. Disk kept |
| One scripted session of two hours, 147 steps, 42 compactions | No tunnel loss or shutdown. All 10 features passed their hidden tests and all 49 recall questions were answered. 68 of 88 review steps failed, all for one mistake of the model, see below |
| Spot interruption sent with AWS FIS | The guest shut itself down within a minute of the notice, before AWS would have ended it. No instance was started again and the disk was kept |
| Next start after the interruption | The model was found on the disk without a new download, and the server became active |
| Reason for an idle shutdown | Missing from the console at AWS, but kept on the model disk; the next guest showed it with the time |
| Synthetic benchmark | Finding review: verdict, severity and action correct in 24 of 24, but 17 of 24 passed, because 7 answers cited other evidence than expected. Mixed tasks: 18 of 21, the same three failures as in local mode |

**A requirement was undone in the long session.** About 40 minutes in, during a review of its own code, the model made `from_json` accept zero quantities, which an earlier step had forbidden, and rewrote the test that guarded the rule. It never noticed, so the same hidden check failed in every later review. The cause is not known; the requirement may have been lost in a compaction. In long sessions, keep requirements in a file such as CLAUDE.md, and review changes to existing tests.

Not tested: a session of several hours with a person at the keyboard.

## Text after a tool result (live finding, 2026-12-25)

**Problem.** Claude Code often sends a tool result and then text in one message, for example when it asks for a summary because the conversation has become too long. llama-server (b13681, and the upstream version of that day) passes the text on before the result. The model then continues with the result and misses the text. With the full client on AWS, 4 of 5 automatic compactions failed with "summarization produced empty response", and one session ended with "Prompt is too long". A session that is not near its context limit is affected less visibly: added text reaches the model in the wrong place.

**Fix.** The adjusted chat template (`chat_template.py`, used in both modes) puts the text back behind the result. Only this defect places a user message between a tool call and its result, so other conversations keep their order. Four recorded requests that had failed then returned a summary, and in five sessions that each read eight large files, every compaction worked and all facts were kept. Local mode with the same model also passed the coding, compaction and plugin agent checks on 2026-12-25.

The instruction in the tool checks of the API suite is now explicit ("Do not call a tool. Answer with exactly the text of the tool result"). With the right order, the model took "return the tool result" as a request to call the tool, which is described as returning a marker. The comparison is as strict as before.

The API suite does not detect this defect: it also passed with the original template, and so did other short requests. It appears in long conversations. After a change of the model, llama.cpp or the template, run `client_check.py`, which includes a compaction.

## Effort setting with thinking off (live finding, 2026-12-23)

Claude Code sends `output_config.effort` and adaptive `thinking` with every request. The Qwen4 chat template rejects an effort level when thinking is off, so every request failed with HTTP 500. When the server reasoning mode is `off`, `claude-local.ps1` now sets `CLAUDE_CODE_EFFORT_LEVEL=unset` and `MAX_THINKING_TOKENS=0`, which removes both fields. Tested in local mode with Qwen4-35B-A3B; not yet run against AWS.

## Claude Code runs in --bare mode by default (live findings, 2026-12-01)

`claude-local.ps1` starts Claude Code 2.1.311 with `--bare` for the interactive session, the synthetic smoke test and routing evidence. Without it, a captured request to the self-hosted model contained:

- a `role: "system"` message after the user message, injected by a user-level plugin `SessionStart` hook. The Qwen chat template rejects it ("System message must be at the beginning", HTTP 500) and Claude Code retried until it timed out;
- user-level context unrelated to the assessment: global CLAUDE.md instructions, plugin hook output, and the auto-mode environment description of a different repository (including its sensitive file paths), plus device and session identifiers.

`--bare` skips hooks from settings and plugins, LSP, plugin sync, attribution, auto-memory, background prefetches, keychain and OAuth reads, and CLAUDE.md auto-discovery. Authentication is only `ANTHROPIC_API_KEY`, which is set to the placeholder `local-session` (llama-server runs without `--api-key`). No Claude account credentials are read in this mode. Pass assessment scope instructions explicitly, for example `llm.ps1 claude -- --append-system-prompt "..."`.

`--bare` also leaves only the Bash, Read and Edit tools. Naming more tools or passing `--plugin-dir` does not bring back agents or skills (Claude Code 2.1.333, checked on 2026-12-24 with a stand-in server). `claudeConfigDir` therefore starts the full client with a separate settings folder, which has no sign-in and none of the user's normal hooks or notes; see [operations](operations.md#plugins-agents-and-mcp-servers).

Checked on 2026-12-24 with the local model (Qwen4 Cyber Q4_K_M, build b13645, Claude Code 2.1.333) and synthetic prompts: the terminal client loaded a plugin with 15 agents and 11 skills and two MCP servers, and a plugin agent completed a task. The routing check with the firewall rule passed and saw only the local server. A launch through `claude-local.ps1` with that routing evidence also passed, and the same evidence was refused without the plugin folder. Not tested yet: an interactive `llm.ps1 claude` session with plugins, and this mode against AWS.

Claude Code also clamps `CLAUDE_CODE_AUTO_COMPACT_WINDOW` to at least 100k tokens, so `claude-local.ps1` refuses server contexts below 100k plus the maximum output (use the 131072 profiles).

## Routing boundary and persistent Windows Firewall rule

The AWS EC2 instance provides inference only; SSM forwards HTTP to the runtime. Claude Code runs locally, and tools it starts (native executables, WSL/Kali/Ubuntu, scripts, MCP tools) retain their existing network access and execution location. There is deliberately **no tool allowlist and no blanket child-process block**. The rule applies only to the exact native Claude executable path, including any child using that same path. It does not cover differently installed binaries, scripts, local proxies, DNS via another process, tools or remote hosts. This is a direct client egress control, not a sandbox or DLP guarantee. Keep authorized assessment scope and independently managed network policy in force.

A Windows administrator explicitly installs the rule once. If using the ordinary cloud client as well, choose an independently approved native client installation/path for local inference; do not install the block on a shared path unless blocking all direct external traffic from that executable is intended. Set the private config field localClaudeExe to the absolute path (when empty, the native claude resolved from PATH is used). The launcher always uses the same resolved executable for the check and session. Do not copy or modify managed software or override an administrator's policy.

In an authorized elevated PowerShell 7 terminal, using the reviewed native path:

~~~powershell
$LocalClaude = 'C:\approved\local-client\claude.exe' # replace with the real approved path
.\claude-firewall.ps1 -Action Install -ClaudeExe $LocalClaude -WhatIf
.\claude-firewall.ps1 -Action Install -ClaudeExe $LocalClaude
.\claude-firewall.ps1 -Action Status -ClaudeExe $LocalClaude
~~~

This creates a persistent outbound Block rule for that program's non-loopback IPv4/IPv6 traffic, all protocols and profiles. It does not disable/replace any other firewall rule, change default policy or elevate the agent. Review actual ActiveStore filters and effective policy; if querying them fails, launch is refused. Admin installation/removal are separate from everyday operation. The rule remains in place on exit, interruption and timeout. Remove only when explicitly authorized and all sessions using that binary have stopped:

~~~powershell
.\claude-firewall.ps1 -Action Remove -ClaudeExe $LocalClaude -WhatIf
# Run without -WhatIf only after separate approval.
~~~

## Routing evidence (llm.ps1 routing-check)

In a **non-elevated** PowerShell 7 terminal, with the approved SSM tunnel already open and the persistent rule installed:

~~~powershell
.\llm.ps1 routing-check -EnforceOutboundBlock
~~~

1. The script runs readiness/compatibility checks and verifies the effective firewall rule before the Claude executable is invoked.
2. It starts a one-turn synthetic READY request in an empty private workspace, with tools disabled: with `--bare`, or with `claudeConfigDir` and no MCP servers when that option is set.
3. It samples the process tree TCP endpoints. PASS requires a tunnel connection, no other observed endpoint, exact READY and increased llama.cpp prompt token count. Sampling can miss short-lived connections; it does not prove child-process containment.
4. The persistent rule is rechecked after the capture; no rule is installed or removed by the capture itself. A monitor-only report cannot authorize interactive launch.
5. The local schema-v2 JSON report binds the executable path, SHA256, version, client mode (`--bare` or the `claudeConfigDir` path), runtime model alias, image, reasoning mode, port and firewall rule. Set routingEvidenceRef in the private config to its absolute local file path. Existing schema-v1 evidence must be regenerated. Missing, invalid, stale (default seven days), monitor-only, mismatched or failed reports block launch. The report is local evidence, not signed attestation; protect it from modification.

## CLI acceptance

The ordinary non-elevated workflow is:

~~~powershell
.\llm.ps1 claude
~~~

The lower-level claude-local.ps1 also requires the same evidence and active firewall for CLI smoke and interactive launch; acknowledgement flags alone are insufficient. For direct smoke, supply the approved path and report explicitly:

~~~powershell
.\claude-local.ps1 -SyntheticSmoke -ApprovedLocalRouting -NetworkIsolationVerified -ClaudeExe $LocalClaude -RoutingEvidencePath 'C:\path\to\reviewed-report.json'
~~~

The launcher verifies the rule and exact client identity before launching. A persistent firewall rule protects that client while it runs, provided administrator policy remains active. It does not monitor every policy change continuously, forbid access to other loopback services, or isolate arbitrary descendants. No automatic alternate inference provider is configured. If the SSM tunnel or effective rule is uncertain, stop the session. Do not elevate the agent or disable managed network controls.

Before using customer data, independently validate the Windows rule (including non-elevated read access and policy precedence), an interactive synthetic session, permitted tool egress to a controlled test endpoint, denial of unintended external client traffic, compaction, and loss of tunnel. Keep evidence private. No real assessment data or live third-party probing is needed for these tests.

## Offline validation record
23 compatibility unit tests executed successfully with mocked transport and synthetic fixtures. The four local Python files were verified against GitHub blob SHA1 before execution. No AWS resources were created and no live inference or Claude CLI was run. Terraform and PowerShell validation still require a local environment with those tools.

References (current upstream behavior may differ from the pinned runtime):
- https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
- https://code.claude.com/docs/en/settings
- https://code.claude.com/docs/en/how-claude-code-works
