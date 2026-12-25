terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
provider "aws" {
  region              = "eu-north-1"
  profile             = var.aws_profile
  allowed_account_ids = [var.expected_account_id]
  # Fail fast. RunInstances InsufficientInstanceCapacity is an HTTP 5xx that the SDK
  # retries with backoff; with the default of 25 a live Spot launch kept retrying for
  # over 30 minutes, ignoring the instance create timeout. No blind launch retries.
  max_retries = 3
  default_tags {
    tags = { Project = "sec-ai-eval-infra", ManagedBy = "Terraform" }
  }
}
data "aws_subnet" "selected" {
  id = var.subnet_id
}
resource "aws_security_group" "llm" {
  name_prefix = "sec-ai-eval-"
  description = "No inbound; outbound package downloads and SSM"
  vpc_id      = data.aws_subnet.selected.vpc_id
  egress {
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    protocol    = "tcp"
    from_port   = 80
    to_port     = 80
    cidr_blocks = ["0.0.0.0/0"]
  }
}
resource "aws_ebs_volume" "models" {
  availability_zone = data.aws_subnet.selected.availability_zone
  type              = "gp3"
  size              = var.models_disk_gib
  encrypted         = true
  tags              = { Name = "sec-ai-eval-models" }
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_subnet.selected.availability_zone == var.authorized_az
      error_message = "Storage and compute require a subnet in the explicitly authorized AZ."
    }
  }
}
locals {
  model_api_alias = "local-${lower(var.model_sha256)}-c${var.context_size}"
  # llama.cpp opens part 1 and derives its siblings from the name, so cached parts share the
  # model identity as prefix: <id>-00001-of-0000N.gguf. A single file stays <sha256>.gguf.
  model_part_count = length(var.model_parts)
  model_cache_file = local.model_part_count == 0 ? "${lower(var.model_sha256)}.gguf" : format("%s-00001-of-%05d.gguf", lower(var.model_sha256), local.model_part_count)
  # One line per file: sha256 size cache-name url
  model_downloads = join("\n", tolist(local.model_part_count == 0 ? [
    "${lower(var.model_sha256)} ${var.model_size_bytes} ${local.model_cache_file} ${var.model_url}"
    ] : [for i, p in var.model_parts : join(" ", [
      p.sha256, p.size_bytes,
      replace(local.model_cache_file, "-00001-of-", format("-%05d-of-", i + 1)),
      replace(var.model_url, "-00001-of-", format("-%05d-of-", i + 1)),
  ])]))
  # Shared with workstation mode. Options come after the common flags, so a KV type set here wins.
  server_flags    = jsondecode(file("${path.module}/models/server-flags.json"))
  runtime_options = jsondecode(file("${path.module}/models/runtime-options.json"))
  runtime_args = flatten([for name, value in var.runtime_options : [
    for flag in try(local.runtime_options[name].flags, []) : [flag, value]
  ]])
  server_args = concat(local.server_flags, local.runtime_args)
  # Normalize line endings: a CRLF checkout would otherwise produce a "#!/bin/bash<CR>" shebang
  # that never runs, leaving the instance without its deadline, idle and Spot handlers.
  # server_flags and chat_template are shared with workstation mode (llm_local.py).
  prepare = replace(templatefile("${path.module}/prepare.sh.tftpl", {
    volume_id        = aws_ebs_volume.models.id
    model_downloads  = local.model_downloads
    model_filename   = local.model_cache_file
    min_host_ram_mib = var.min_host_ram_mib
    min_gpu_vram_mib = var.min_gpu_vram_mib
    image            = var.llama_image
    chat_template    = file("${path.module}/chat_template.py")
  }), "\r\n", "\n")
  bootstrap = replace(templatefile("${path.module}/bootstrap.sh.tftpl", {
    prepare              = base64gzip(replace(local.prepare, "/\\n *# [^\\n]*/", "")) # Comments stay out: user data is limited to 16 KiB.
    model_filename       = local.model_cache_file
    model_alias          = local.model_api_alias
    image                = var.llama_image
    server_flags         = join(" ", local.server_args)
    context_size         = var.context_size
    reasoning            = var.reasoning
    gpu_layers           = var.gpu_layers
    max_runtime_hours    = var.max_runtime_hours
    idle_timeout_minutes = var.idle_timeout_minutes
    session_idle_minutes = var.connected_idle_timeout_minutes
  }), "\r\n", "\n")
  # Base64 length minus padding gives the exact UTF-8 byte count.
  bootstrap_base64 = base64encode(local.bootstrap)
  bootstrap_bytes  = floor(length(local.bootstrap_base64) * 3 / 4) - (endswith(local.bootstrap_base64, "==") ? 2 : endswith(local.bootstrap_base64, "=") ? 1 : 0)
}
# Guest poweroff must terminate (RunInstances default is stop). Setting
# instance_initiated_shutdown_behavior on aws_instance makes provider 6.74 call
# ModifyInstanceAttribute right after RunInstances, which EC2 rejects for Spot
# (UnsupportedOperation) and leaves a running, tainted, unattached instance. The
# launch template passes it in RunInstances only; the postcondition verifies it.
resource "aws_launch_template" "llm" {
  count                                = var.compute_enabled ? 1 : 0
  name_prefix                          = "sec-ai-eval-"
  instance_initiated_shutdown_behavior = "terminate"
}
resource "aws_instance" "llm" {
  count                       = var.compute_enabled ? 1 : 0
  ami                         = var.ami_id
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  associate_public_ip_address = var.associate_public_ip
  vpc_security_group_ids      = [aws_security_group.llm.id]
  iam_instance_profile        = var.ssm_instance_profile
  launch_template {
    id      = aws_launch_template.llm[0].id
    version = aws_launch_template.llm[0].latest_version
  }
  timeouts {
    create = "${var.instance_create_timeout_minutes}m"
  }
  # Spot is the default. On-demand is an explicit operator opt-in (purchase_option plus
  # llm.ps1 -AllowOnDemand) with its own reviewed hourly price for the cost cap.
  dynamic "instance_market_options" {
    for_each = var.purchase_option == "spot" ? [1] : []
    content {
      market_type = "spot"
      spot_options {
        max_price                      = var.spot_max_price
        spot_instance_type             = "one-time"
        instance_interruption_behavior = "terminate"
      }
    }
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    http_endpoint               = "enabled"
  }
  root_block_device {
    volume_type           = "gp3"
    volume_size           = 80
    encrypted             = true
    delete_on_termination = true
  }
  user_data                   = local.bootstrap
  user_data_replace_on_change = true
  tags                        = { Name = "sec-ai-eval-spot" }
  lifecycle {
    precondition {
      condition     = data.aws_subnet.selected.availability_zone == var.authorized_az
      error_message = "Select a subnet in the explicitly authorized AZ."
    }
    precondition {
      condition     = var.ami_id != null && var.model_url != "" && var.model_sha256 != "" && var.llama_image != ""
      error_message = "Compute requires an explicitly pinned AMI, model revision, SHA256 and image digest."
    }
    precondition {
      condition     = var.termination_role != ""
      error_message = "Compute requires termination_role, so the instance can be terminated from outside the guest (docs/operations.md)."
    }
    precondition {
      condition     = var.model_size_bytes > 0 && var.min_host_ram_mib > 0 && var.min_gpu_vram_mib > 0 && var.model_size_bytes + 4 * 1073741824 <= var.models_disk_gib * 1073741824
      error_message = "Compute requires reviewed model sizing and sufficient EBS capacity (including 4 GiB reserve)."
    }
    precondition {
      condition = alltrue([for name, value in var.runtime_options : (
        !contains(keys(local.runtime_options), name) ? false :
        can(local.runtime_options[name].values) ? contains(local.runtime_options[name].values, value) :
        can(regex("^[0-9]{1,6}$", value)) && try(tonumber(value) >= local.runtime_options[name].min && tonumber(value) <= local.runtime_options[name].max, false)
      )])
      error_message = "runtime_options has an unknown name or a value outside the range in models/runtime-options.json."
    }
    precondition {
      # The part count in the URL, the total size and the ordered checksums must all agree.
      condition = local.model_part_count == 0 ? !can(regex("-[0-9]{5}-of-[0-9]{5}[.]gguf$", var.model_url)) : (
        endswith(var.model_url, format("-00001-of-%05d.gguf", local.model_part_count)) &&
        length(regexall("-00001-of-", var.model_url)) == 1 &&
        sum(concat([0], var.model_parts[*].size_bytes)) == var.model_size_bytes &&
        sha256(join("", [for p in var.model_parts : "${p.sha256}\n"])) == lower(var.model_sha256)
      )
      error_message = "A split model needs every part in model_parts, matching the URL part count, total size and model_sha256."
    }
    precondition {
      condition     = !strcontains(local.bootstrap, "\r")
      error_message = "Rendered EC2 user data must use LF line endings only."
    }
    precondition {
      condition     = local.bootstrap_bytes <= 16384
      error_message = "Rendered EC2 user data exceeds the 16 KiB raw byte limit."
    }
    precondition {
      condition     = (var.purchase_option == "spot" ? tonumber(var.spot_max_price) : try(tonumber(var.on_demand_price_usd), 1000000)) * var.max_runtime_hours <= var.session_compute_cap_usd
      error_message = "Hourly price (Spot max or reviewed On-Demand price) multiplied by runtime exceeds per-session compute allowance; On-Demand requires on_demand_price_usd."
    }
    precondition {
      condition     = can(regex("^(g[0-9][a-z0-9]*|vt[0-9][a-z0-9]*)[.]", var.instance_type))
      error_message = "This pilot supports only G/VT instances."
    }
    precondition {
      condition     = var.idle_timeout_minutes == 0 || var.connected_idle_timeout_minutes >= var.idle_timeout_minutes
      error_message = "connected_idle_timeout_minutes must be at least idle_timeout_minutes."
    }
    postcondition {
      condition     = self.instance_initiated_shutdown_behavior == "terminate"
      error_message = "Launched instance does not terminate on guest poweroff; run llm.ps1 stop immediately."
    }
  }
}
resource "aws_volume_attachment" "models" {
  count       = var.compute_enabled ? 1 : 0
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.models.id
  instance_id = aws_instance.llm[0].id
  # Never DetachVolume from a running guest: a mounted ext4 volume can stick in
  # "busy" or lose unflushed writes. On compute=false Terraform only forgets the
  # attachment, then terminates the instance; the guest unmounts during its own
  # shutdown and EC2 detaches the (non delete-on-termination) volume afterwards.
  skip_destroy = true
}
# Both controls act from outside the guest, so a hung guest cannot disable them. They only
# terminate this instance; the model disk is a separate resource and is never touched.
# plantimestamp() is fixed in the saved plan; llm.ps1 start refuses to apply an old plan.
resource "aws_scheduler_schedule" "deadline" {
  count                        = var.compute_enabled ? 1 : 0
  name                         = "sec-ai-eval-deadline-${aws_instance.llm[0].id}"
  description                  = "Terminate the evaluation instance after its own deadline"
  schedule_expression          = "at(${formatdate("YYYY-MM-DD'T'hh:mm:ss", timeadd(plantimestamp(), "${var.max_runtime_hours * 60 + 30}m"))})"
  schedule_expression_timezone = "UTC"
  action_after_completion      = "DELETE"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances"
    role_arn = "arn:aws:iam::${var.expected_account_id}:role/${var.termination_role}"
    input    = jsonencode({ InstanceIds = [aws_instance.llm[0].id] })
  }
}
resource "aws_cloudwatch_metric_alarm" "hung_guest" {
  count               = var.compute_enabled ? 1 : 0
  alarm_name          = "sec-ai-eval-hung-guest-${aws_instance.llm[0].id}"
  alarm_description   = "Terminate the evaluation instance when it stops answering EC2 status checks"
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed_Instance"
  dimensions          = { InstanceId = aws_instance.llm[0].id }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 15
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "missing"
  alarm_actions       = ["arn:aws:automate:eu-north-1:ec2:terminate"]
}
output "instance_id" {
  value = try(aws_instance.llm[0].id, null)
}
output "models_volume_id" {
  value = aws_ebs_volume.models.id
}
output "aws_profile" {
  value = var.aws_profile != null ? var.aws_profile : ""
}

output "model_id" {
  value = var.compute_enabled ? var.model_id : null
}
output "model_cache_filename" {
  value = var.compute_enabled ? local.model_cache_file : null
}
output "model_source_filename" {
  value = var.compute_enabled ? var.model_filename : null
}
output "model_context_size" {
  value = var.compute_enabled ? var.context_size : null
}

output "model_api_alias" {
  value = var.compute_enabled ? local.model_api_alias : null
}
output "llama_image" {
  value = var.compute_enabled ? var.llama_image : null
}
output "llama_reasoning" {
  value = var.compute_enabled ? var.reasoning : null
}
# Covers what the deployed server was started with, for the cached API compatibility evidence.
output "server_options_sha256" {
  value = var.compute_enabled ? sha256(jsonencode([
    local.server_args, var.gpu_layers, var.reasoning,
    replace(file("${path.module}/chat_template.py"), "\r\n", "\n"),
  ])) : null
}
output "model_artifact_sha256" {
  value = var.compute_enabled ? lower(var.model_sha256) : null
}
output "expected_account_id" {
  value     = var.expected_account_id
  sensitive = true
}
