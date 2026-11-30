# Daily operations (llm.ps1)

`llm.ps1` is the operator interface for the primary workflow: local Claude Code in an authorized assessment workspace, inference on an AWS GPU through an SSM tunnel. It wraps the existing scripts (status, preflight, connect, wait-ready, claude-local) and Terraform; it adds no AWS permissions, never retries a failed apply and never relaunches compute after a failure, Spot interruption or deadline.

## One-time setup

1. Install Terraform >= 1.7, AWS CLI v2, the **AWS Session Manager plugin**, Python 3.9+, PowerShell 7+ and Claude Code. On Windows use Git Bash for offline tests (WSL bash is refused).
2. Keep private files outside Git, e.g. `$HOME\.sec-ai-eval\`:
   - infrastructure tfvars (subnet, instance profile, instance type, public IP decision, limits);
   - model profiles `models\<name>.tfvars.json` exported by `model_manager.py export` (see model-management.md);
   - `llm.config.json` from [llm.config.example.json](llm.config.example.json).
3. `llm.config.json` fields: `expectedAccountId` (approved account), `profile` (AWS CLI profile), `infraVarFile`, `modelsDir`, `defaultModel`, `amiId` (reviewed immutable AMI), `localPort` (default 8080; choose another port if a local proxy such as Burp uses 8080), `routingEvidenceRef`.
4. `routingEvidenceRef` stays empty until the Claude Code routing and egress boundary has been independently verified (claude-compatibility.md). `llm.ps1 claude` refuses to launch while it is empty. It records where that evidence is kept; it is not a substitute for it.

## Daily workflow

Run from any directory, using the script's full path (or add the repository to PATH):

~~~powershell
llm.ps1 status                    # read-only: NO_STATE, STORAGE_ONLY, WAIT, SSM_READY, RECONCILE_REQUIRED, UNSAFE
llm.ps1 start                     # or: llm.ps1 resume -Model qwen38-27b-q6k-64k
~~~

`start` runs preflight, saves a plan under `private/plans/`, rejects plans that would modify or delete the model volume, prints the launch limits and estimated maximum compute cost, and applies only after you type `START`. It then polls (read-only) until SSM is online. Preflight exit 2 (UNKNOWN items) stops the launch; after reviewing those items, rerun with `-AcknowledgeUnverifiedChecks`. `resume` additionally requires retained storage (`STORAGE_ONLY`) so it can never create a second model volume.

Terminal 1 (keep open):

~~~powershell
llm.ps1 connect
~~~

Terminal 2, from the assessment workspace:

~~~powershell
llm.ps1 wait
llm.ps1 claude
~~~

`claude` verifies runtime identity (model SHA256 alias, path, context). The full synthetic API suite runs the first time for each combination of model alias, runtime image digest and Claude Code version, and again after 7 days or with `-FullCheck`; otherwise only identity is checked. Extra CLI arguments follow `--`, e.g. `llm.ps1 claude -- --continue`.

When finished:

~~~powershell
llm.ps1 stop                      # reviewed plan, type STOP (or -Yes); terminates compute, keeps the model EBS
llm.ps1 status                    # expect STORAGE_ONLY
~~~

Resume later with `llm.ps1 resume`; the verified GGUF on the retained volume is reused when its SHA256 and size match, so nothing is downloaded again. Switching models works the same way (`-Model other-profile`): each artifact is cached as `/models/<sha256>.gguf` and kept.

## Runtime limits and long tool-only work

| Control | Default | Behavior |
|---|---|---|
| Hard runtime deadline | 8 h (`max_runtime_hours`) | Guest timer and persisted deadline; terminates regardless of activity |
| Inference idle, no SSM session | 30 min (`idle_timeout_minutes`) | No tokens processed and no open SSM session |
| Inference idle, SSM session open | 120 min (`connected_idle_timeout_minutes`, max 480) | Tunnel/shell open but no tokens processed, e.g. long local tool runs |
| Estimated per-launch compute | USD 5 (`session_compute_cap_usd`) | Terraform rejects Spot max price x deadline above it |

An open tunnel is evidence that the operator is still connected, not that work is ongoing, so it only extends the idle bound; it never disables it, and the deadline always applies. `connect` sends a loopback `/health` request every 4 minutes so the account's Session Manager idle-session timeout does not drop a quiet tunnel; `/health` does not count as inference activity. If the tunnel drops while the instance is running, `connect` reopens it up to 3 times (tunnel only, no compute changes).

## Troubleshooting

- `llm.ps1 diagnostics` checks local tools, AWS state, the tunnel port and runtime identity. `-Remote` adds guest service status, recent `local-llm` journal lines, GPU memory and disk usage via SSM Run Command (needs `ssm:SendCommand`; read-only commands).
- Port in use: another tunnel or a local proxy owns `localPort`. Change `localPort` in the config.
- `launch_dry_run FAIL ... organization SCP`: the AWS Organization forbids this launch (for example a `DenySpotMarket` statement with `ec2:InstanceMarketType = spot`). A new role or user in the member account cannot override an SCP; only the organization administrator can change the policy or exempt the account. Decode the message from a failed call with `aws sts decode-authorization-message` to see the matched statement.
- `RECONCILE_REQUIRED` after interruption, deadline or idle shutdown: run `llm.ps1 stop` to reconcile state, then `llm.ps1 status` (expect `STORAGE_ONLY`) before `resume`.
- Never force-detach the model volume or rerun a failed apply blindly; see reliability.md.

## Validation status

The launcher is validated offline (PowerShell parse, read-only `status`/`models`/`preflight`/`plan` against the real account). `start`, `connect`, `claude`, `stop` and `resume` against live compute require the approved live acceptance in release-validation.md.
