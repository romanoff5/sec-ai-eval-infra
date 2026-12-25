# Daily operations (llm.ps1)

`llm.ps1` is the operator interface for the primary workflow: local Claude Code in an authorized assessment workspace, inference on an AWS GPU through an SSM tunnel. It wraps the existing scripts (status, preflight, connect, wait-ready, claude-local) and Terraform; it adds no AWS permissions, never retries a failed apply and never relaunches compute after a failure, Spot interruption or deadline.

## One-time setup

1. Install Terraform >= 1.7, AWS CLI v2, the **AWS Session Manager plugin**, Python 3.9+, PowerShell 7+ and Claude Code. On Windows use Git Bash for offline tests (WSL bash is refused).
2. Keep private files outside Git, e.g. `$HOME\.sec-ai-eval\`:
   - infrastructure tfvars (subnet, authorized_az, instance profile, instance type, public IP decision, limits);
   - model profiles `models\<name>.tfvars.json` exported by `model_manager.py export` (see model-management.md);
   - `llm.config.json` from [llm.config.example.json](llm.config.example.json).
3. `llm.config.json` fields: `expectedAccountId` (approved account), `profile` (AWS CLI profile), `infraVarFile`, `modelsDir`, `defaultModel`, `amiId` (reviewed immutable AMI), `localPort` (default 8080; choose another port if a local proxy such as Burp uses 8080), `routingEvidenceRef`, `localClaudeExe` (optional absolute approved native executable path), `claudeConfigDir` (optional, see [Plugins, agents and MCP servers](#plugins-agents-and-mcp-servers)).
4. Install the exact-program persistent firewall block separately using `claude-firewall.ps1 -Action Install` from an authorized elevated PowerShell. Use an approved separate native executable path when the ordinary cloud client must retain its network access. From non-elevated PowerShell with the tunnel open, run `llm.ps1 routing-check -EnforceOutboundBlock` and set `routingEvidenceRef` to the resulting absolute local schema-v2 JSON path. Both launcher entry points require matching recent enforced evidence and an active rule. No restriction is applied to other assessment tools; see claude-compatibility.md.

### Dedicated guest instance profile (operator creates manually)

In the target member account, open IAM > Roles > Create role > AWS service > EC2. Attach only the AWS-managed policy `AmazonSSMManagedInstanceCore`, name the role (for example `sec-ai-eval-ssm-role`), and verify that the instance profile exists. The EC2 trust principal is `ec2.amazonaws.com`. Do not attach application, administrator, Bedrock, S3 or other data-plane permissions. Set `ssm_instance_profile` in the private infrastructure tfvars to the actual instance profile name (not ARN). The launching operator needs separately authorized `iam:PassRole`; this is not a permission granted to the guest. The preflight requires exactly the AWS-managed SSM core policy and no inline policies; neither unreadable policies nor extra permissions can be bypassed with generic acknowledgement. This checks attached policies, not the complete effective permission set or trust policy.

### Termination from outside the guest (administrator creates one role)

The timers inside the guest stop working if the guest hangs. Two controls outside it therefore exist for every instance, and Terraform creates and removes them with the instance:

- **Deadline.** An EventBridge Scheduler entry terminates the instance 30 minutes after `max_runtime_hours`, counted from the plan.
- **Hung guest.** A CloudWatch alarm terminates it after 15 failed EC2 instance status checks in a row, one per minute.

The scheduler needs one IAM role. Replace `000000000000` with the account ID in copies of [termination-trust.json](iam/termination-trust.json) and [termination-policy.json](iam/termination-policy.json), then run once:

~~~powershell
aws iam create-role --profile YOUR_PROFILE --role-name sec-ai-eval-terminate --assume-role-policy-document file://private/termination-trust.json
aws iam put-role-policy --profile YOUR_PROFILE --role-name sec-ai-eval-terminate --policy-name terminate-project-instance --policy-document file://private/termination-policy.json
~~~

Set `termination_role = "sec-ai-eval-terminate"` in the infrastructure tfvars. The role can only terminate instances with the project tag; preflight fails if it is missing, trusts anything else or allows more. The operator needs `iam:PassRole` for it, `scheduler:CreateSchedule`, `GetSchedule`, `ListSchedules` and `DeleteSchedule`, and `cloudwatch:PutMetricAlarm`, `DescribeAlarms`, `DeleteAlarms` and `TagResource`. The first alarm in an account also needs `iam:CreateServiceLinkedRole`.

`status` shows `external_deadline` and `external_health` as `armed`, `MISSING` or `unknown`, and warns unless both are armed. `start` refuses a reviewed plan older than 15 minutes, because the Spot price and the outside deadline date from the plan.

Set up an AWS Budgets alert once as well. It can arrive late and stops nothing.

### Which AMI

The guest installs nothing. The AMI must contain the NVIDIA driver, Docker and the NVIDIA container toolkit; a missing one stops the launch and appears in `launch-diagnostics`. Amazon's "Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04)" is built for this and was used in the live session of 2026-12-24. Preflight prints the name and owner of the configured AMI. The guest records the installed versions, and `diagnostics -Remote` shows them.

For existing storage, retain its AZ. Example infrastructure settings (review against the private configuration; do not copy credentials):

~~~hcl
authorized_az                   = "eu-north-1a"
instance_create_timeout_minutes = 5
ssm_instance_profile            = "sec-ai-eval-ssm-profile"   # instance profile name, may differ from the role name
~~~

The CLI reads the authorized AZ, subnet and instance profile from infrastructure tfvars, not model profiles. The AZ defaults to eu-north-1a. An explicitly authorized different AZ is supported for fresh storage, but not an implicit migration of an existing disk.

## Automatic candidate selection

`llm.ps1 start -Model auto` (also `resume`, `preflight`, `plan`) chooses among the profiles listed in config `autoCandidates`, which the operator has reviewed for sizing, price limit and budget. For each candidate it reads, without launching anything: the newest Spot price in the authorized AZ, the AWS Spot placement score (1-10) for that AZ, and the instance vCPUs against the Spot G/VT quota. A candidate is eligible when the price is at or below its own `spot_max_price`, the score is at least `autoMinPlacementScore` (default 5) and the vCPUs fit the quota. The cheapest eligible one wins; ties go to the higher score. The selected profile then goes through the unchanged preflight, reviewed plan and typed `START`.

It never raises a price, changes AZ, uses On-Demand or moves storage. If the launch of the selected candidate fails or is interrupted, nothing else is tried automatically; run `status`, reconcile with `stop` if needed, and start again. A placement score is an estimate, not a reservation; scores that cannot be read (permissions or API limits) exclude that candidate.

## On-Demand (opt-in)

Spot is the default and the only market `-Model auto` ever selects. For a short test when Spot capacity is unavailable or keeps being reclaimed, create a separate private model profile with:

~~~json
"purchase_option": "on-demand",
"on_demand_price_usd": "1.974",
"max_runtime_hours": 1,
"session_compute_cap_usd": 2
~~~

and launch it with `llm.ps1 start -Model <profile> -AllowOnDemand`. Both the profile setting and the switch are required. `on_demand_price_usd` is the reviewed hourly price; preflight compares it with the AWS Price List (Linux, shared tenancy, eu-north-1) and fails if it is lower than the published price, and Terraform rejects price x `max_runtime_hours` above `session_compute_cap_usd`. `max_runtime_hours` is also the guest hard deadline, so a 1-hour profile terminates itself after 1 hour. On-Demand G/VT capacity has its own vCPU quota (`L-DB2E81BA`, "Running On-Demand G and VT instances"); preflight fails while it is below the instance vCPUs. Request an increase yourself in Service Quotas; the tooling never requests quotas. The dry run omits Spot market options for On-Demand, and the guest Spot poller is harmless (no interruption notices).

## Daily workflow

Run from any directory, using the script's full path (or add the repository to PATH):

~~~powershell
llm.ps1 status                    # read-only: NO_STATE, NO_STORAGE, STORAGE_ONLY, WAIT, SSM_READY, RECONCILE_REQUIRED, UNSAFE
llm.ps1 start                     # or: llm.ps1 resume -Model qwen38-27b-q6k-128k
~~~

`start` runs preflight, saves a plan under `private/plans/`, rejects plans that would modify or delete the model volume, prints the launch limits and estimated maximum compute cost, and applies only after you type `START`. It then polls (read-only) until SSM is online. Preflight exit 2 (UNKNOWN items) stops the launch; after reviewing those items, rerun with `-AcknowledgeUnverifiedChecks`. `resume` additionally requires retained storage (`STORAGE_ONLY`) so it can never create a second model volume.

Two further checks run before preflight, so nothing is paid for first:

- **Context.** Claude Code needs at least 116384 tokens of server context, so `start` and `resume` refuse smaller profiles and `-Model auto` skips them. `-AllowSmallContext` accepts one for API or evaluation use only.
- **Second deployment.** `NO_STATE` only means that this checkout has no state file, and `NO_STORAGE` that its state holds no model disk. If project-tagged instances or volumes already exist in eu-north-1, `start` stops instead of creating a second billable volume. Run it from the checkout that holds the state. `-AllowSecondDeployment` is for a reviewed separate deployment, such as the AZ migration in reliability.md.

`llm.ps1 orphans` lists project-tagged instances, volumes, snapshots, security groups and launch templates, and schedules and alarms with the project's name prefix, that are missing from this checkout's state. It is read-only, exits 1 when it finds any, and covers eu-north-1 only.

### One terminal

~~~powershell
llm.ps1 work                      # from the assessment workspace; arguments for Claude Code follow --
~~~

`work` starts the instance if it is not running (with the same plan review and `START`), opens the tunnel, waits for the model, runs Claude Code, and closes its tunnel when Claude Code ends. Then it asks whether to stop compute: type `STOP`, or press Enter to keep it running. A tunnel that is already open is used and left open. It checks `routingEvidenceRef` before anything is paid for. After a change of the model, image, server options or Claude Code, open a tunnel, run `routing-check`, and update `routingEvidenceRef` first.

`status` shows how long the instance has been running, the compute cost so far at the current Spot price, and the local time at which the session ends itself. Disk, public IP and transfer are not included.

### Two terminals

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

## Plugins, agents and MCP servers

Claude Code, its plugins and its tools always run on your PC; only the model runs on AWS. By default `llm.ps1 claude` uses `--bare`, which has three tools (Bash, Read, Edit) and no agents, skills or MCP servers. To work with your plugins, set `claudeConfigDir` in `llm.config.json` to a separate Claude settings folder. The folder that `llm_local.py vscode` creates (`homeDir\vscode-claude`) is suitable, and then VS Code, the local terminal and AWS sessions share the same plugins, MCP servers and permission rules. Install plugins there as described in [local mode](local-mode.md#vs-code-graphical).

- The normal `~/.claude` folder is refused, because its sign-in, hooks and personal notes would reach the session.
- Set the option before `routing-check`: evidence taken with `--bare` does not cover it, and the launcher asks for a new check. The check starts no MCP servers.
- The routing evidence records a hash of the hooks, plugins, MCP servers and other settings in the folder. If they change later, `claude` warns before it starts. Saved permission rules do not count.
- The firewall rule still blocks only the Claude executable. MCP servers and shell tools keep their own network access, and the web tools in that folder run without a prompt. For client data that must not reach the internet, leave the option empty.
- Claude Code's own WebSearch and WebFetch do not work with a self-hosted model. Plugin agents that name only those tools have no web access.

## Runtime limits and long tool-only work

| Control | Default | Behavior |
|---|---|---|
| Hard runtime deadline | 8 h (`max_runtime_hours`) | Guest timer and persisted deadline; terminates regardless of activity |
| Outside deadline | 30 min after the hard deadline | EventBridge Scheduler; works when the guest hangs |
| Hung guest | 15 failed status checks | CloudWatch alarm; terminates the instance |
| Inference idle, no SSM session | 30 min (`idle_timeout_minutes`) | No tokens processed and no open SSM session |
| Inference idle, SSM session open | 120 min (`connected_idle_timeout_minutes`, max 480) | Tunnel/shell open but no tokens processed, e.g. long local tool runs |
| Estimated per-launch compute | USD 5 (`session_compute_cap_usd`) | Terraform rejects Spot max price x deadline above it |

An open tunnel is evidence that the operator is still connected, not that work is ongoing, so it only extends the idle bound; it never disables it, and the deadline always applies. `connect` sends a loopback `/health` request every 4 minutes so the account's Session Manager idle-session timeout does not drop a quiet tunnel; `/health` does not count as inference activity. If the tunnel drops while the instance is running, `connect` reopens it up to 3 times (tunnel only, no compute changes).

## Spot price and launch failure handling

Preflight queries Linux/UNIX Spot prices and requires the latest returned price in the exact configured type/AZ pool to be at or below the approved max. Missing/unreadable price data blocks start. Other g6e quotes are informational: price, offering, quota, authorization and capacity are distinct. An acceptable quote or successful dry run does not guarantee capacity. If Terraform state has an existing model volume, preflight also requires it to be encrypted, available and in the configured AZ; it uses the retained security group ID for the RunInstances dry run when available. Before the first storage creation no exact security group ID exists, so dry-run SG parity remains unverified. Dry run is not exact parity for every tag, network interface or later attachment call.

`instance_create_timeout_minutes` (default 5, integer 2–30) bounds only the wait for a created instance to reach running. A rejected launch such as `InsufficientInstanceCapacity` is an AWS API error that the provider retries separately; `max_retries = 3` in the provider makes it fail within seconds instead of retrying with backoff (a live launch once retried for over 30 minutes with the default of 25). Guest deadlines are not a hard wall-clock or billing guarantee. A passing RunInstances dry run does not evaluate capacity. After failure do not rerun blindly or raise the max price. Run `llm.ps1 status`, then `llm.ps1 launch-diagnostics` for recent RunInstances errors matching the selected account/type/subnet. CloudTrail may be delayed or omit request fields. The diagnostic reports classifications, not raw authorization messages. No automatic fallback, retry, price increase, or AZ change.

The per-session compute allowance is an estimate, not a cumulative spending limit. Review remaining credits, AWS Billing/Budgets, EBS, public IP, transfer and snapshot charges before each paid launch. AWS Budgets notifications may lag and do not guarantee a hard cap.

## Troubleshooting

- **The tunnel closed by itself.** `connect` reopens it up to three times in a row; a tunnel that worked for five minutes starts the count again. End it with Ctrl+C: if you close the window instead, AWS keeps the session for 20 more minutes and the idle shutdown comes later. It never starts or replaces compute. If the instance is gone, use `launch-diagnostics`.

- `llm.ps1 diagnostics` checks local tools, AWS state, the tunnel port and runtime identity. `-Remote` adds guest service status, recent `local-llm` journal lines, GPU memory, the container restrictions and disk usage via SSM Run Command. It also lists the files on the model disk and marks those that no profile uses; it deletes nothing (needs `ssm:SendCommand`; read-only commands).
- Port in use: another tunnel or a local proxy owns `localPort`. Change `localPort` in the config.
- `launch_dry_run FAIL ... organization SCP`: the AWS Organization forbids this launch (for example a `DenySpotMarket` statement with `ec2:InstanceMarketType = spot`). A new role or user in the member account cannot override an SCP; only the organization administrator can change the policy or exempt the account. Decode the message from a failed call with `aws sts decode-authorization-message` to see the matched statement.
- **Why did the server shut down?** Run `llm.ps1 launch-diagnostics` within about an hour. It first says who ended the instance: the guest itself, the AWS schedule, the hung-guest alarm, AWS taking the Spot capacity back, or a person or tool with its role. CloudTrail can be up to 15 minutes late. The guest writes a short reason to the EC2 console before it powers off, but AWS often keeps only an older copy without it. A guest that shuts itself down therefore also leaves the reason in `last-shutdown` on the model disk. The next guest takes it off the disk and shows it, with the time, in `launch-diagnostics` and `diagnostics -Remote`. Also, server output is included only if the model never became ready. It needs `ec2:GetConsoleOutput`.
- **State copies.** `start` and `stop` copy `terraform.tfstate` to `stateBackupDir` (default `$HOME\.sec-ai-eval\state-backups`) before and after each apply, and apply nothing if the first copy fails. `status` warns when the current state has no copy. Copies are never deleted. The default folder is on the same PC, so choose another drive to survive a disk failure. State contains account details; keep it private.
- `RECONCILE_REQUIRED` after interruption, deadline or idle shutdown: run `llm.ps1 stop` to reconcile state, then `llm.ps1 status` (expect `STORAGE_ONLY`) before `resume`.
- `UnsupportedOperation: Modifying 'instanceInitiatedShutdownBehavior' is not supported for spot instances`: the instance was launched but Terraform marked it tainted and did not attach the volume. Run `llm.ps1 stop` at once (the guest also powers off after its 15 min volume wait). Current main.tf sets the behavior only through a launch template.
- Never force-detach the model volume or rerun a failed apply blindly; see reliability.md.

## Validation status

Live sessions were run on 2026-12-24 and 2026-12-25; [Claude compatibility](claude-compatibility.md) lists the results. A Spot interruption sent with AWS FIS and a scripted session of two hours are included. Not tested: an interactive session of several hours. A release still needs the live acceptance in release-validation.md.
