# v0.2 deployment safety

## Guardrails
- The AWS provider refuses an account other than expected_account_id, including storage-only plans.
- Compute requires an explicit AMI, 40-character Hugging Face revision, model SHA256 and official llama.cpp image digest.
- The operator must verify AMI publisher, model license and provenance, and image CUDA compatibility. A digest is not a signature.
- G/VT Spot only; eu-north-1a retained to preserve EBS placement. No new IAM roles, VPCs or AWS budget resources.

## IAM and networking
Use an approved dedicated instance profile with EC2 trust and only managed-instance SSM permissions (AmazonSSMManagedInstanceCore or an approved equivalent). No client-data access, EC2 termination permission, broad IAM permissions or static keys. Restrict operator iam:PassRole to this role and iam:PassedToService=ec2.amazonaws.com; scope SSM start-session to project instances and approved documents; allow operators to terminate project compute. Administrators must independently review SCP, endpoint policy, session permissions and egress. Preflight cannot prove effective access. Do not copy policies blindly into a corporate account.

## Cost and lifecycle
Defaults: USD 0.60/h Spot maximum, 8 hours maximum guest runtime, 30 minutes idle, USD 5 estimated per-launch compute allowance. Terraform rejects an hourly cap times duration above the allowance. This is NOT a total billing cap, excludes disk, network, snapshots and boot/shutdown overhead, and does not limit repeated applies. Set budget alerts separately, review credits, and manually terminate from AWS if necessary.

The instance uses terminate on guest poweroff. A systemd deadline timer is armed before bootstrap, and a periodic watchdog checks a persisted deadline and llama.cpp request gauges plus token counters. Missing or unsupported metrics reset idle detection; the deadline still applies. Idle detection is sampled and best-effort, and may interrupt a request racing with shutdown. While an SSM session is open on the instance (ssm-session-worker present, i.e. the operator tunnel or a shell), the idle bound is connected_idle_timeout_minutes (default 120, at most 480, never below idle_timeout_minutes) so that long local tool work without inference is not cut off; the runtime deadline is unaffected. Set idle_timeout_minutes=0 for long unattended evaluations if approved. Prepare is bounded to 90 minutes; preparation or inference service failure triggers shutdown. A guest failure before the timer is armed or a hung OS can defeat guest timers; an independent cloud-side termination scheduler is deferred pending IAM approval. Monitor actual instance state. No auto-relaunch.

After shutdown, retain the EBS volume; set compute_enabled=false, review terraform plan and apply to reconcile. The volume attachment uses skip_destroy: disabling compute terminates the instance instead of calling DetachVolume on a running guest with the filesystem mounted. Rendered user data is normalized to LF and rejected if it contains CR, because a CRLF script from a Windows checkout would never run and no guest timer would be armed. Never reapply a compute-enabled configuration without a fresh approval, since Terraform can replace a terminated instance. Root logs disappear on termination; use approved external evidence collection if needed. No client prompts in logs.

## Migration
Back up state and private variables securely. Add expected_account_id to existing private tfvars, not to Git. Keep compute_enabled=false when reconciling existing resources. Review any plan for unexpected changes, especially EBS replacement. Only enable compute with immutable references and reviewed preflight output. Account-specific values must remain private.

## Acceptance checks before production use
1. Wrong account and missing pins rejected; compute-disabled plan shows no instance.
2. Excessive session allowance and non-G/VT instance type rejected.
3. Approved one-time Spot launch, correct SSM access, model checksum and health.
4. Force controlled bootstrap failure and verify EC2 terminates, disk remains.
5. Verify timeout and idle behavior on a synthetic request; missing metrics must not cause premature idle shutdown.
6. Confirm actual EC2 termination and no replacement after compute=false reconciliation.
7. Test a new launch with retained model disk and inspect cost records.
Live checks need explicit authorization and incur costs.
