# Improvement specification

Status, 2026-12-25: steps 1-4 and 9-11 are done. Step 8 is done for local mode; AWS needs the same build. Steps 5 and 6 are built and tested offline, but not proven live. Step 7 needs the operator. Written against commit `9e8008e`, so the problems below describe the code before the change. It covers the open items of the [v1.1 roadmap](v1.1-roadmap.md) and adds what a new review of the code found. IDs such as A03 refer to the [architecture audit](v1.1-architecture-audit.md).

## Where the project stands

- **AWS mode works.** Qwen4 Cyber passed a live session on 2026-12-24: API suite, enforced routing check, coding task, compaction and tunnel loss.
- **Local mode works on Windows**, in the terminal and in VS Code.
- **Plugins** work with a self-hosted model when `claudeConfigDir` is set ([operations](operations.md#plugins-agents-and-mcp-servers)).
- **Not proven live:** an interactive session of several hours (a scripted one of two hours ran), and the name of a Spot interruption in `launch-diagnostics`.
- **No release yet.** `private/acceptance.json` does not exist, so the release gate has no live record for any commit.

## Order of work

| Step | Change | Source | Needs |
|---|---|---|---|
| 1 | Keep the page-fetch tool away from private addresses | New | Done |
| 2 | Repeat the API suite when server options change | New | Done |
| 3 | Run the Linux tests on this PC | A18 | Done |
| 4 | Bring the documents up to date | New | Done |
| 5 | Terminate compute from outside the guest | A03 | Done; both controls ended a real instance |
| 6 | Pin guest packages and restrict the container | A09, A10 | Done; confirmed live |
| 7 | One live acceptance session, then release v1.0 | Release gate | Decision 3, a budget |
| 8 | Update llama.cpp and retest thinking | A07 follow-up | Done in both modes; thinking stays off |
| 9 | Extend the evaluation | A14, TTFT | Done |
| 10 | Runtime profiles | A12 | Done; live check of each new profile |
| 11 | Show disk use and delete saved conversations | A20 | Done |

Steps 5 and 6 come before step 7 because acceptance records are valid only for the exact commit tested. A guest change after the session would mean paying for a second one. Steps 8-11 can follow the release in any order.

## Steps 1-4: done, no AWS cost

### 1. Keep the page-fetch tool away from private addresses

**Problem.** `fetch` in `web_tools.py` is documented as reading public pages, but it checks only that the address starts with `http` or `https`. An offline test on 2026-12-24 read a page from `127.0.0.1`, both directly and through a redirect. The tool runs without a permission prompt.

**Threat.** Text on a web page can steer the model. It could make the model read a service on this PC or the local network, such as a router page, a development server or an open AWS tunnel. A second `fetch` could then send the content out inside an address. The impact is disclosure of internal data without the operator seeing a prompt.

**Requirements**
- Resolve the host and refuse it unless every returned address is public. This includes IPv4 addresses written as IPv6.
- Connect to the address that was checked, so a second DNS answer cannot replace it.
- Repeat the check for every redirect.
- Do not use a system proxy for `fetch`, because the proxy would resolve the name itself.
- Leave `search` unchanged: its address comes from the operator's config.
- Add no exception list. Authorized internal targets can be read with a shell command, which keeps its permission prompt.

**Done when** tests refuse loopback, private, link-local and IPv6 forms, a redirect to loopback, and a name that changes its address between check and connection. A public page still loads.

**Remaining risk.** The model can still send data to a public address. Sensitive work needs `--isolated`, which removes the web tools.

### 2. Repeat the API suite when server options change

**Problem.** A passed API suite is reused for 7 days. The record covers the model, context, build or image, thinking mode and Claude Code version, but not the server options or the chat template. `--moe-cache-fit` caused missed tool calls on 2026-12-23. Adding such an option today would reuse the old PASS. The `vscode` command never runs the full suite at all; it checks only the model identity.

**Requirements**
- Compute one fingerprint from the server options, the extra options and the adjusted chat template. Leave out folder paths and the port.
- Local mode: store it in the runtime state and compare it in `llm_local.py` and `claude-local.ps1`.
- AWS mode: derive it from `models/server-flags.json`, `chat_template.py` and the deployed values.
- `vscode` uses the same record as `claude` and runs the full suite when there is no match. The progress window says so.
- A record without a fingerprint counts as no match.

**Done when** changing any option or the template triggers the suite once in each client, and an unchanged setup still starts with the identity check only.

### 3. Run the Linux tests on this PC

**Problem.** `ci-local.ps1` tests on Windows only. Linux was covered by GitHub Actions, whose minutes are used up, and recent commits carry `[skip ci]`. Local mode claims Linux support and the guest scripts run on Linux.

**Requirements**
- Add an optional step that runs the Python suite for 3.13 and 3.14 in Linux containers, with images pinned by digest.
- Use the same archived commit, mounted read-only, without network access or private files.
- Report the number of skipped tests. A container that runs no tests is a failure.
- Record the Linux versions in a separate evidence field, so the release gate's check list stays the same.
- Without Docker, print a warning and record that Linux was not tested.

**Done when** the evidence file of a commit lists both Linux versions, and a deliberately broken Linux path makes the run fail.

### 4. Bring the documents up to date

Several statements predate the live session or later changes:

| Document | Statement to correct |
|---|---|
| `v1.1-architecture-audit.md` | A19 is listed as open, but the preparation script is now compressed |
| `CHANGELOG.md` | Browser restrictions and split models are marked as not run live |
| `operations.md`, `reliability.md`, `release-validation.md` | Launcher, GPU and SSM are described as never run live |
| `threat-model.md` | Uses the old `-Isolated` option and does not describe local mode in its scope |
| `models/registry.json` | Lists only Qwen3.8 candidates, not the Qwen4 model in use |

**Requirements.** Keep live results in one place, `claude-compatibility.md`, and link to it from the others. Do not mark anything as live without a recorded result.

`AGENTS.md` names g7.4xlarge as the first candidate, while the live session used g7.2xlarge. That file is the maintainer's to change.

## Steps 5-7: AWS, each with its own approval

### 5. Terminate compute from outside the guest

**Problem.** The deadline, idle and health checks all run inside the guest. If it hangs, the instance is billed until someone notices.

**Proposed design**
- **Deadline:** a one-time EventBridge Scheduler entry terminates the instance at the maximum runtime plus 30 minutes. It is created with the instance and removed by `stop`.
- **Hung guest:** a CloudWatch alarm terminates the instance after repeated failed instance status checks.
- **Role:** an administrator creates the scheduler's role and passes its name in the private config, as with the SSM profile. It may only terminate instances that carry the project tag.
- **Budget alert:** set up once by the operator in AWS Budgets. Alerts can arrive late and do not stop anything.

**Requirements**
- Confirm in the AWS documentation that both actions work for one-time Spot instances before writing code.
- Extend the plan review in `llm.ps1`: it currently rejects a stop plan that deletes anything except the instance, attachment and launch template.
- `preflight` fails without the role. `status` shows whether both controls exist for the running instance.
- The controls never start compute and never touch the model disk.

**Done when** mocked tests cover the plan, and in step 7 an instance whose own timers are turned off is terminated from outside with the disk intact.

**Remaining risk.** If the apply fails after the instance starts but before the schedule exists, only the guest timers protect the budget. `status` must report this case.

**Built.** The AWS documentation confirms both actions for any instance metric and API call of this kind; it does not mention Spot. `stop` already terminates one-time Spot instances with the same API call. The setup is in [operations](operations.md#termination-from-outside-the-guest-administrator-creates-one-role).

### 6. Pin guest packages and restrict the container

**Problem.** Docker and the NVIDIA toolkit are installed at each launch in whatever version is current. An upstream change can break a paid launch or bring in untrusted code. The container also has no fixed user, read-only filesystem or memory limit, and it can open outbound connections.

**Requirements**
- Use a reviewed AMI that already contains the driver, Docker and the toolkit. Stop with a clear reason if one is missing, instead of installing it.
- Record the driver, Docker and toolkit versions in the guest report.
- Run the container as a non-root user with a read-only root filesystem, a small temporary folder and a memory limit derived from the profile.
- Block new outbound connections from the container. It needs none, because the guest downloads the model.
- Stay within the 16 KiB user data limit.

**Done when** a live launch passes the full API suite with these limits, and a connection attempt from inside the container fails.

**Built.** Decision 2 is settled by the AMI already in use: Amazon's Deep Learning Base image includes all three. The memory limit is the memory available at the launch minus 1 GiB, and never less than the profile asks for. Connections are blocked with firewall rules on the guest, because a Docker network without internet access cannot publish the API port.

### 7. One live acceptance session, then release v1.0

**Precondition.** The termination role exists, steps 5 and 6 are merged, local CI passes on the exact commit, and that commit is frozen.

| Test | Expected result |
|---|---|
| Normal launch, API suite, routing check with `claudeConfigDir` | Pass, as on 2026-12-24 with `--bare` |
| A plugin agent on synthetic data | Runs on the self-hosted model, no other endpoint |
| Interactive work for at least two hours, with compaction | No loss of context facts, no unexpected shutdown |
| Long local tool run with an open tunnel | Not cut off before the connected idle limit |
| Idle shutdown and deadline, with short limits | Instance terminated, disk kept, reason shown by `launch-diagnostics` |
| Guest timers turned off | Terminated by the scheduled deadline from step 5, disk intact |
| Guest frozen, for example with a kernel crash | Terminated by the alarm from step 5 |
| `diagnostics -Remote`, and a connection attempt from inside the container | User, read-only filesystem and memory limit shown; the attempt fails |
| Spot interruption through AWS FIS | Clean stop, no relaunch, disk reused at the next start |
| Synthetic benchmark and report | Import and dashboard work |

The tests end the instance several times, so this is a series of short launches. At the configured limits, one launch costs at most USD 4.80 of compute (USD 0.60 for 8 hours). Disk, public IP, transfer and FIS charges are extra. Agree on a total budget first and stop at the first material failure.

**Result, 2026-12-25.** Four launches, about USD 2.05 of compute. Two items were not run: two hours of interactive work (a scripted session of 37 minutes ran instead), and the Spot interruption, which needs one more IAM role. One item passed only in part: after the idle shutdown, `launch-diagnostics` said that the guest had ended itself, but not why, because the console copy at AWS was older than the shutdown. The guest's own deadline was not waited for; the outside deadline was tested. Everything else in the table passed. Compaction failed at first and was fixed ([details](claude-compatibility.md#text-after-a-tool-result-live-finding-2026-12-25)). The code changed during the sessions, so this is not release evidence for one commit.

**Second round, 2026-12-25.** Two launches, about USD 1.90 with the FIS charge (estimate). The Spot interruption passed: the guest stopped itself, nothing was started again, and the next start used the model on the disk. A scripted session of two hours kept the connection and all recalled facts through 42 compactions, but the model undid one of its own requirements ([details](claude-compatibility.md#live-aws-sessions-llamacpp-b13681-2026-12-25)). The guest's shutdown reason was missing again.

**Done when** `release_gate.py` returns `RELEASE_REVIEW_READY` for the commit. The maintainer then decides on the tag.

## Steps 8-11: after the release

### 8. Update llama.cpp and retest thinking

**Problem.** AWS runs b13642 and local mode b13645. Thinking is off in both, because the builds send stream blocks in the wrong order. That may cost answer quality; it has not been measured.

**Requirements**
- Pin both modes to the same llama.cpp release.
- Test a candidate locally first, which is free: the full suite three times with thinking on and three times with it off, plus a coding task.
- Check for duplicated tool calls, the second defect found with b12855.
- Write down the upgrade procedure, including how to go back to the previous build.

**Prepared.** The upgrade procedure is in [model management](model-management.md#updating-llamacpp). The build is b13681, the newest on 2026-12-25 that also exists as a container image (`sha256:c6ad467a2ce52c369a72e9f81140c0ebfd725b176f1351dfdb247d8d96d79f47`).

**Result.** Local mode now uses b13681. With thinking off every check passed three times; with thinking on `streaming` failed three times, so thinking stays off ([details](claude-compatibility.md#llamacpp-b13681-live-in-local-mode-2026-12-25)). For AWS, export the profiles again with this image before the acceptance session.

**Done when** both modes run the same release. Turn thinking on only if all runs pass.

### 9. Extend the evaluation

**Problem.** The importer accepts one dataset hash, so adding a case makes old journals unreadable. The benchmark also cannot run against local mode: it expects the AWS server name and a container image. The 24 cases include no long context or tool use. In our small test the model obeyed 0 of 16 simple injections, but its author measured 18.4 percent on a larger set.

**Requirements**, in this order:
1. A registry of datasets by hash, each with its scoring version. Existing journals import with the same results.
2. A journal format that records the mode and the build, so local runs work without AWS.
3. New synthetic cases: prompt injection, false positives, code review, remediation, tool selection and long context. Tool requests are scored and never executed.
4. Time to first token and memory use, labelled as measured. Estimates stay separate.

**Done when** an old and a new journal import into the same database, and a local run produces a report.

**Done.** A journal recorded with the previous code gives identical results. The first run with the real local model passed 18 of 21 tasks.

This stays optional research and does not block operational use.

### 10. Runtime profiles

**Problem.** Batch size, threads, KV type, expert offload and prompt cache are fixed for AWS. In local mode they are free text in `extraServerArgs`.

**Requirements.** Add these as optional profile fields with allowed ranges, used by both modes. Without them, the server command stays identical to today's. The sizing in `model_manager.py` must take the KV type into account. Step 2 must be done first, so that a changed profile is tested.

**Done when** a test shows an unchanged default command, and out-of-range values are refused before any paid step.

### 11. Show disk use and delete saved conversations

**Problem.** Unused and quarantined models are never listed. In local mode, `promptCacheMiB` stores conversations unencrypted, and deleting them after an assessment is a manual step.

**Requirements**
- `models` lists local files with their size and marks those that no profile uses. It deletes nothing.
- `llm.ps1 diagnostics -Remote` does the same for the AWS disk while an instance is running.
- A new `clear-prompts` command deletes only the prompt cache, asks first, and refuses while the server is running.

**Done when** tests show that `clear-prompts` leaves models and settings untouched.

## Decisions needed

| # | Question | Recommendation |
|---|---|---|
| 1 | Create the IAM role for the scheduler | Yes. The code is ready, and preflight fails without the role |
| 2 | Which AMI contains the driver, Docker and the toolkit? | Settled: the one in use |
| 3 | What is the total budget for the acceptance launches? | Set it now, using current Spot prices |
| 4 | Should the inference server require an API key (A04)? | Not now. The API is reachable only through loopback and SSM, and browsers are blocked. The remaining risk is another program on your own PC. Revisit this if the PC is shared |

## Not planned

- A second AWS region (A15), several GPUs, or another inference engine: there is no current need.
- Automatic switching between local mode and AWS, automatic relaunch, and automatic deletion of models: these conflict with `AGENTS.md`.
- Strata: rejected in the audit.
- The Linux build of local mode on a real GPU: wait until someone needs it.

## Rules for every step

- One reviewable change per step, with tests for the failure cases and updated documents.
- `ci-local.ps1` passes on the exact commit. No remote CI until the Actions limit resets.
- Report offline and live results separately. No paid action without approval for that action.
