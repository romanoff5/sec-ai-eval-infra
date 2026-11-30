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

## CLI acceptance
Review the installed Claude Code version and effective managed/user/project settings with the administrator. Verify the approved network boundary prevents unintended external inference and other unapproved external connections; preserve required SSM connectivity. The wrapper does not implement that network boundary. Only after approval and independent verification run:

~~~powershell
.\claude-local.ps1 -SyntheticSmoke -ApprovedLocalRouting -NetworkIsolationVerified
~~~

The smoke mode uses a new temporary directory, a synthetic prompt, tools disabled and one turn. User/managed settings can still apply; inspect the retained directory and approved network evidence. The wrapper restores process environment after exit. It makes no persistent changes to Claude settings. Do not override controls if the CLI refuses routing or authentication.

For an authorized interactive session on a synthetic repository first:

~~~powershell
.\claude-local.ps1 -ApprovedLocalRouting -NetworkIsolationVerified
~~~

From another approved test directory, invoke the script via its full path (or `llm.ps1 claude`). The current directory remains the working directory for interactive mode. The wrapper runs the full API suite before starting the CLI the first time for each model alias + runtime image digest + Claude Code version, records that PASS in private/compat-state/, and for up to 7 days afterwards verifies only runtime identity; -FullCheck forces the suite and any failure deletes the record. It also caps CLAUDE_CODE_MAX_OUTPUT_TOKENS at min(16384, context/4) so responses stay inside the self-hosted window. Environment variable names used by the wrapper were confirmed present in Claude Code 2.1.311; their effect is a live acceptance item. There is no automatic cloud fallback in the wrapper. An external routing override or tunnel loss is not automatically monitored after launch; stop the session if routing is uncertain. Before client work, separately verify:
- CLI smoke returns READY and independent network evidence confirms the intended destination.
- A simple read-only tool reads a synthetic file and correctly returns its marker, without external actions.
- Streaming output and multiple tool interactions behave correctly with the exact installed CLI.
- Manual /compact and automatic compaction retain an agreed synthetic marker. The wrapper requests a 75% compaction window; actual behavior is not established by that setting.
- Tunnel interruption causes failure rather than external inference; after an explicitly approved reconnection repeat readiness and compatibility tests.
- Record CLI version, exact image digest, model checksum, context, probe results and independent network evidence. Review the result before client use.

## Offline validation record
23 compatibility unit tests executed successfully with mocked transport and synthetic fixtures. The four local Python files were verified against GitHub blob SHA1 before execution. No AWS resources were created and no live inference or Claude CLI was run. Terraform and PowerShell validation still require a local environment with those tools.

References (current upstream behavior may differ from the pinned runtime):
- https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
- https://code.claude.com/docs/en/settings
- https://code.claude.com/docs/en/how-claude-code-works
