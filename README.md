# sec-ai-eval-infra

Reproducible AWS infrastructure for evaluating self-hosted language models on authorized security engineering and code-analysis tasks.

## Pilot configuration

EC2 g7.4xlarge, Stockholm eu-north-1a, one-time Spot ($0.60/h maximum), Qwen3.8-27B Q8 GGUF, llama.cpp CUDA, 32K context, encrypted persistent model disk, SSM-only access. No inbound security-group rules. No AWS resources are provisioned by cloning this repository.

## Private configuration and credentials

Keep the public repository free of corporate identifiers, account-specific settings, credentials, state, plans and client data.

- Authenticate using the organization's approved AWS CLI login/SSO profile. Do not copy temporary credentials or long-lived access keys into GitHub.
- Copy terraform.tfvars.example to terraform.tfvars (ignored), or keep the real file outside this repository and pass -var-file explicitly on every plan.
- Required account-specific fields: aws_profile, subnet_id, ssm_instance_profile. VPC is derived from the subnet; no separate VPC ID is required.
- Back up the private configuration in an approved password manager secure note, encrypted storage or an authorized private repository. Do not store AWS session caches in Git.
- Keep Terraform state and plans in restricted, encrypted storage; back up state securely. For shared or repeatable deployments, use an approved private encrypted S3 backend with versioning and locking, configured outside the public source tree. Do not commit state even to a private repository.
- GitHub Actions deployment is not enabled. If approved later, use AWS OIDC with a dedicated least-privilege role and restricted GitHub environment, not static AWS keys. Account-specific environment secrets and Terraform backend configuration should be managed separately; never expose them to untrusted pull request code.

## Prerequisites

Install Terraform, AWS CLI and Session Manager plugin. Use an approved account, subnet and existing SSM instance profile with managed-instance permissions. The caller needs permitted EC2/EBS/SSM actions and iam:PassRole for the approved role. SCP, quota, credits and capacity can block deployment. The subnet needs approved egress to Ubuntu/NVIDIA/Hugging Face/GHCR and SSM. Existing NAT or approved public IP/IGW egress is required; creating a NAT solely for this pilot can be expensive. No client data until authorized.

~~~powershell
aws login --profile YOUR_PROFILE
aws iam list-instance-profiles --profile YOUR_PROFILE
.\preflight.ps1 -Profile YOUR_PROFILE -SubnetId subnet-REPLACE -InstanceProfile APPROVED_PROFILE
Copy-Item terraform.tfvars.example terraform.tfvars
notepad terraform.tfvars
~~~

At least 16 available regional G/VT Spot vCPUs are needed for the pilot, in addition to approval and capacity. The preflight checks total quota, not remaining usage. Do not apply with insufficient quota. Check actual billing credits and current Spot price. Pin AMI ID, model revision + trusted SHA256 and image digest for reproducibility. Default references are moving upstream versions for the pilot and must be verified before use.

## Provision

Set compute_enabled=true only when authorized and ready.

~~~powershell
terraform init
terraform fmt -check
terraform validate
terraform plan -out=launch.tfplan
terraform apply launch.tfplan
~~~

Review the plan before applying. With compute_enabled=false the security group and model storage are still created and storage is billable. No IAM role or VPC creation. The bootstrap waits for the precise EBS serial, refuses unexpected disk signatures and never formats an existing ext4 filesystem. It downloads the model once and starts the server under systemd. The optional checksum is enforced when supplied. Root and container cache are disposable.

## Connect and test

In the Terraform directory run:

~~~powershell
.\connect.ps1
~~~

The script uses the AWS profile from Terraform state unless -Profile is specified. Keep the tunnel open and in another PowerShell:

~~~powershell
Invoke-RestMethod http://127.0.0.1:8080/health
$body = @{model='local-qwen'; max_tokens=128; messages=@(@{role='user';content='Reply with the word READY and nothing else.'})} | ConvertTo-Json -Depth 8
Invoke-RestMethod -Uri http://127.0.0.1:8080/v1/messages -Method Post -Headers @{'anthropic-version'='2023-06-01'} -ContentType 'application/json' -Body $body
~~~

For diagnostics use an authorized SSM session, journalctl -u local-llm, nvidia-smi and docker logs. If out of memory, reduce context to 16384 or explicitly lower gpu_layers. Dense Q8 models offload layers, not sparse experts.

Run claude-local.ps1 from your local project directory with the tunnel running. Verify model routing, ordinary read-only file/tool calls, tool results, streaming and compaction on a synthetic repository. Managed Enterprise settings may override model configuration; do not bypass admin controls. The loopback-only API is protected by SSM access; the placeholder auth token is not an API secret. Never expose port 8080 publicly.

## Pause, resume and upgrade

Set compute_enabled=false, review plan and apply to remove compute and detach disk. The protected model disk remains billed. Set true and apply to resume. To change instance type, first disable compute and apply, then change instance_type and spot_max_price, enable compute and apply. Keep the same AZ/subnet. One-time Spot does not automatically resume after interruption. An ordinary destroy is deliberately blocked by the model volume's prevent_destroy; for final cleanup, snapshot if needed, explicitly remove the guard and review the destroy plan. Remove unused snapshots too. Spot price maximum is not a total budget cap. Configure budget alerts.

## Validation status

Starter configuration only; not yet validated against AWS, tested on GPU, or verified with Claude Code. Verify model URL, supported runtime, AMI and exact CLI behavior, then record immutable references and Terraform provider lockfile after successful validation. No live security testing or deployment is included.
