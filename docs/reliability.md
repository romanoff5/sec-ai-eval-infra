# v0.3 infrastructure reliability

## Lifecycle
Storage only -> explicit approved launch -> EBS verification -> runtime preparation -> inference loading -> ready -> shutdown / interruption -> reconcile -> explicit approved launch.

Guest preparation is bounded to 90 minutes; llama.cpp readiness has a separate 15-minute startup budget. The readiness check requires a JSON status of "ok", not just an open port. After readiness, five consecutive sampled health failures trigger termination; missing metrics disable idle detection only. The runtime deadline remains independent of inference. These checks are best effort. A hung OS or a failure before the guest timers are armed is covered by the two controls outside the guest ([operations](operations.md#termination-from-outside-the-guest-administrator-creates-one-role)).

Limits of the outside controls: if an apply fails after the instance starts but before they exist, only the guest timers limit the cost, and `status` reports them as `MISSING`. `stop` removes them just before it terminates the instance, so check `status` if a stop fails. They have been tested only with mocked AWS so far.

## Spot interruption
The guest polls the EC2 IMDSv2 spot/instance-action endpoint every five seconds after each completed poll. HTTP 404 is normal; other errors are unknown, not an interruption. A valid action causes best-effort service stop and filesystem sync, then guest poweroff. The guest handler needs no new IAM permissions. No force detach or auto-relaunch. AWS can interrupt before this completes; an in-flight inference response may be lost. Partial downloads remain resumable when the revision/checksum match. No prompt or generated text is intentionally persisted by the interruption handler. Root logs are disposable; inspect journal before termination where possible. AWS notice reference: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html

## EBS and cache recovery
The bootstrap verifies the EBS serial and actual mount major/minor, refuses other mount devices or partitions, and distinguishes blkid no-signature from errors. Only an unmounted disk with no recognized signatures is eligible for formatting. Existing ext4 is checked offline with e2fsck -p; return code >1 fails closed. Never manually run filesystem repair against a mounted disk. The verified model is promoted atomically from a checksum-bound .part after filesystem sync; interrupted or transient downloads are retained. A rejected HTTP range triggers one fresh download; corrupt final files are renamed to a quarantine name, then preparation fails. Review quarantined files, disk free space, and trusted model reference before a new launch. A failed checksum never becomes a usable model. v0.4 uses SHA256-addressed cache filenames and verifies the exact expected byte length as well; legacy named files are not automatically migrated or deleted. See model-management.md. Quarantine consumes storage; remove only after approved review.

## Operator recovery (no automatic apply)
1. Use the same approved AWS profile and private configuration. Run status.ps1 -ExpectedAccountId APPROVED_ACCOUNT_ID. The operator needs read-only EC2 DescribeInstances/DescribeVolumes (`launch-diagnostics` also DescribeSpotInstanceRequests), SSM DescribeInstanceInformation and STS identity access. The script checks actual AWS state against Terraform outputs and returns STORAGE_ONLY, SSM_READY, WAIT, RECONCILE_REQUIRED, UNSAFE, or UNKNOWN. SSM_READY is not inference readiness.
2. On interruption, wait for the instance to be terminated and the disk to be available. Missing or inaccessible resources remain UNKNOWN. Inspect AWS console/state; do not force detach or manually create a replacement.
3. Set compute_enabled=false in private tfvars (or run `llm.ps1 stop`, which saves and reviews the plan). Review terraform plan -out=reconcile.tfplan. Ensure the intended disk is retained and no new EC2 or replacement EBS is proposed. Only apply the reviewed plan after explicit approval.
4. Run status again; verify STORAGE_ONLY. Run v0.2 preflight with the exact intended launch configuration and re-check credits, quota, price and capacity.
5. Obtain fresh launch approval, set compute_enabled=true, review plan and apply. Use the same AZ and volume. Never retry a failed apply blindly.
6. Once status is SSM_READY, start connect.ps1 and run wait-ready.ps1 in another PowerShell (PowerShell 7+). v0.5 wait-ready.ps1 verifies expected model identity; run the full synthetic compatibility suite separately before any CLI use. Client data remains prohibited until approved.

## Stop and detach behavior
The attachment resource uses skip_destroy, so compute=false removes it from state and terminates the instance; the guest unmounts /models during its own shutdown and EC2 then detaches the volume. Status can show the volume as in-use for a short time after termination; rerun status until STORAGE_ONLY.

## Automatic upgrades are off on the guest
On 2026-12-24 Ubuntu's `apt-daily-upgrade` ran during a paid session, and needrestart restarted the model server. The service counted as failed, so the guest powered off after 15 minutes. `prepare.sh` now masks the apt timers first, waits for an upgrade that is already running, and keeps needrestart from restarting services. The trade-off is that security updates released after the AMI are not installed. The guest accepts no inbound connections and lives for at most `max_runtime_hours`; use a current reviewed AMI.

## Replacing the model disk
EBS is billed for its size, not its contents, and a volume cannot shrink. To move to a smaller disk or stop paying between long breaks, with separate approval because deletion is permanent:

1. Confirm that `llm.ps1 status` shows `STORAGE_ONLY` and that the volume holds only models that can be downloaded again.
2. Copy `terraform.tfstate` to a private folder.
3. Delete exactly the volume whose ID is in the state with `aws ec2 delete-volume`, then run `terraform state rm aws_ebs_volume.models`. This leaves `prevent_destroy` in place for the next disk.
4. `llm.ps1 status` now shows `NO_STORAGE`. Set `models_disk_gib` in the infrastructure tfvars. The next approved `start` creates the disk and downloads the model.

## Live acceptance tests (not executed automatically)
- Verify original EBS survives Spot interruption and is reattached without formatting.
- Check normal launch, slow model loading, persistent health failure and missing metrics.
- Check interrupted model download, incorrect checksum, rejected range, wrong mount identity and ext4 failure.
- Exercise AWS FIS Spot interruption only after separate authorization and budget approval; inspect actual state and confirm no relaunch.
- Verify manual reconciliation with compute=false and that existing EBS is retained.

Run ci-local.ps1 first (on Windows use Git Bash and PowerShell 7+). Unit tests use fake commands and do not touch IMDS, AWS, Docker or real disks. The GPU runtime and SSM worked in the live session of 2026-12-24 ([Claude compatibility](claude-compatibility.md)); the scheduled deadline, the idle shutdown and a hung guest on 2026-12-25. So did a Spot interruption sent with AWS FIS, on the same day.


## Spot interruption test (manual, separately authorized)

AWS Fault Injection Service (FIS) can send the same two-minute notice as a real interruption. The test needs a role that may interrupt only instances with the project tag. It costs about USD 0.20 on top of the running instance, and it ends that instance.

1. Replace `000000000000` with the account ID in private copies of [spot-test-trust.json](iam/spot-test-trust.json), [spot-test-policy.json](iam/spot-test-policy.json) and [spot-test-template.json](spot-test-template.json). Create the role `sec-ai-eval-spot-test` from the first two, with `aws iam create-role` and `put-role-policy`.
2. Start a normal session and send a request.
3. Run `aws fis create-experiment-template --region eu-north-1 --cli-input-json file://private/spot-test-template.json`, then `aws fis start-experiment --region eu-north-1 --experiment-template-id ID`.
4. Expected: the guest stops the server, writes the model disk out and shuts down before AWS ends it. `launch-diagnostics` names the FIS experiment, which it reads from the Spot request; run it soon, because AWS keeps the request only for a few hours. If AWS has no new console copy, the line "Spot interruption" appears after the next start. No instance is started again. After `llm.ps1 stop`, `status` shows `STORAGE_ONLY`, and the next start finds the model on the disk.
5. Delete the experiment template and the role. The first experiment also creates the role `AWSServiceRoleForFIS`; if nothing else uses FIS, delete it with `aws iam delete-service-linked-role`.

## Explicit AZ migration (manual, separately authorized)

A model EBS volume is AZ-scoped. Changing subnet or authorized_az in an existing state is not a migration: preflight rejects a mismatched volume and Terraform prevent_destroy plus the reviewed-plan guard reject volume replacement. Do not remove these protections.

1. Reconcile compute with the original configuration; confirm STORAGE_ONLY and record the original encrypted volume ID, state location, AZ and approved account. Back up the private state securely.
2. Review alternative Spot quotes, quota, subnet/egress, IAM profile and expected storage/snapshot cost. Obtain separate approval for the new AZ and paid storage actions.
3. Keep the old volume/state intact. Use a separate, isolated deployment state for the new AZ. For an empty cache, a fresh encrypted disk is sufficient. For a populated cache, take an encrypted EBS snapshot after the original is detached and available, then restore into the new AZ via an approved storage procedure; adoption/import of that restored volume requires a separate reviewed Terraform plan. No automatic snapshot, restore, state removal or import is implemented here.
4. Verify the new plan, expected volume ID, encryption, AZ, no replacement of the old volume and model SHA256 after boot. Only launch compute after a new explicit START approval.
5. Keep the original until the new deployment passes acceptance. Deleting the old volume or snapshots requires separate approval. Never force detach, disable prevent_destroy or reuse a stale plan merely to move zones.
