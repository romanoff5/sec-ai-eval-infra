# Terraform >= 1.7. Mocked provider; never calls AWS.
mock_provider "aws" {
  mock_data "aws_subnet" {
    defaults = {
      vpc_id            = "vpc-0123456789abcdef0"
      availability_zone = "eu-north-1a"
    }
  }
}

variables {
  expected_account_id  = "123456789012"
  subnet_id            = "subnet-0123456789abcdef0"
  ssm_instance_profile = "mock-ssm"
  termination_role     = "mock-terminate"
  ami_id               = "ami-0123456789abcdef0"
  model_url            = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/model.gguf"
  model_filename       = "model.gguf"
  model_size_bytes     = 29120000000
  min_host_ram_mib     = 40960
  min_gpu_vram_mib     = 4096
  model_sha256         = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  llama_image          = "ghcr.io/ggml-org/llama.cpp@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}

run "storage_only" {
  command = plan
  assert {
    condition     = length(aws_instance.llm) == 0 && length(aws_volume_attachment.models) == 0 && length(aws_launch_template.llm) == 0 && length(aws_scheduler_schedule.deadline) == 0 && length(aws_cloudwatch_metric_alarm.hung_guest) == 0
    error_message = "Compute-disabled plan must not launch or attach compute."
  }
}

run "pinned_compute" {
  command = plan
  variables {
    compute_enabled = true
  }
  assert {
    condition     = length(aws_instance.llm) == 1 && length(aws_launch_template.llm) == 1 && aws_launch_template.llm[0].instance_initiated_shutdown_behavior == "terminate"
    error_message = "Pinned compute must use terminate on guest poweroff."
  }
}

run "external_termination_controls" {
  command = plan
  variables {
    compute_enabled   = true
    max_runtime_hours = 3
  }
  assert {
    # The deadline is the guest limit plus 30 minutes, counted from the plan.
    condition = (
      timecmp("${substr(aws_scheduler_schedule.deadline[0].schedule_expression, 3, 19)}Z", timeadd(plantimestamp(), "210m")) <= 0 &&
      timecmp("${substr(aws_scheduler_schedule.deadline[0].schedule_expression, 3, 19)}Z", timeadd(plantimestamp(), "205m")) >= 0
    )
    error_message = "The outside deadline must follow the guest deadline by 30 minutes."
  }
  assert {
    condition = (
      aws_scheduler_schedule.deadline[0].action_after_completion == "DELETE" &&
      aws_scheduler_schedule.deadline[0].schedule_expression_timezone == "UTC" &&
      aws_scheduler_schedule.deadline[0].target[0].arn == "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances" &&
      aws_scheduler_schedule.deadline[0].target[0].role_arn == "arn:aws:iam::123456789012:role/mock-terminate"
    )
    error_message = "The schedule must terminate through the reviewed role and remove itself."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.hung_guest[0].metric_name == "StatusCheckFailed_Instance" &&
      aws_cloudwatch_metric_alarm.hung_guest[0].treat_missing_data == "missing" &&
      one(aws_cloudwatch_metric_alarm.hung_guest[0].alarm_actions) == "arn:aws:automate:eu-north-1:ec2:terminate"
    )
    error_message = "A hung guest must be terminated; missing data must not."
  }
}

run "missing_termination_role" {
  command = plan
  variables {
    compute_enabled  = true
    termination_role = ""
  }
  expect_failures = [aws_instance.llm]
}

run "missing_checksum" {
  command = plan
  variables {
    compute_enabled = true
    model_sha256    = ""
  }
  expect_failures = [aws_instance.llm]
}

run "moving_model_revision" {
  command = plan
  variables {
    model_url = "https://huggingface.co/example/mock/resolve/main/model.gguf"
  }
  expect_failures = [var.model_url]
}

run "moving_container_tag" {
  command = plan
  variables {
    llama_image = "ghcr.io/ggml-org/llama.cpp:server-cuda"
  }
  expect_failures = [var.llama_image]
}

run "session_cost_exceeded" {
  command = plan
  variables {
    compute_enabled         = true
    session_compute_cap_usd = 1
  }
  expect_failures = [aws_instance.llm]
}

run "wrong_quota_family" {
  command = plan
  variables {
    compute_enabled = true
    instance_type   = "p5.48xlarge"
  }
  expect_failures = [aws_instance.llm]
}

run "missing_model_sizing" {
  command = plan
  variables {
    compute_enabled  = true
    model_size_bytes = 0
  }
  expect_failures = [aws_instance.llm]
}

run "insufficient_disk" {
  command = plan
  variables {
    compute_enabled  = true
    model_size_bytes = 214748364800
  }
  expect_failures = [aws_instance.llm]
}

run "content_addressed_cache" {
  command = plan
  variables {
    compute_enabled = true
  }
  assert {
    condition     = output.model_cache_filename == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.gguf"
    error_message = "Cache path must use the full content checksum."
  }
}

run "api_alias_binds_hash_and_context" {
  command = plan
  variables {
    compute_enabled = true
    context_size    = 16384
  }
  assert {
    condition     = output.model_api_alias == "local-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-c16384"
    error_message = "API alias must bind the full artifact SHA256 and context."
  }
  assert {
    condition     = can(regex("^[a-f0-9]{64}$", output.server_options_sha256))
    error_message = "The cached API evidence needs a fingerprint of the server options."
  }
}

run "placeholder_account_rejected" {
  command = plan
  variables {
    expected_account_id = "000000000000"
  }
  expect_failures = [var.expected_account_id]
}

run "invalid_subnet_rejected" {
  command = plan
  variables {
    subnet_id = "subnet-REPLACE"
  }
  expect_failures = [var.subnet_id]
}

run "storage_wrong_az_rejected" {
  command = plan
  override_data {
    target = data.aws_subnet.selected
    values = {
      availability_zone = "eu-north-1b"
    }
  }
  expect_failures = [aws_ebs_volume.models]
}

run "compute_disable_never_detaches_running_guest" {
  command = plan
  variables {
    compute_enabled = true
  }
  assert {
    condition     = aws_volume_attachment.models[0].skip_destroy == true && aws_volume_attachment.models[0].force_detach != true
    error_message = "Disabling compute must terminate the instance, not detach a mounted model volume."
  }
}

run "connected_idle_cannot_undercut_idle_limit" {
  command = plan
  variables {
    compute_enabled                = true
    idle_timeout_minutes           = 60
    connected_idle_timeout_minutes = 30
  }
  expect_failures = [aws_instance.llm]
}

run "connected_idle_upper_bound" {
  command = plan
  variables {
    connected_idle_timeout_minutes = 481
  }
  expect_failures = [var.connected_idle_timeout_minutes]
}


run "explicit_alternate_az_allowed" {
  command = plan
  variables {
    authorized_az = "eu-north-1b"
  }
  override_data {
    target = data.aws_subnet.selected
    values = {
      availability_zone = "eu-north-1b"
    }
  }
  assert {
    condition     = aws_ebs_volume.models.availability_zone == "eu-north-1b"
    error_message = "A fresh storage plan must respect the explicitly authorized AZ."
  }
}

run "invalid_create_timeout" {
  command = plan
  variables {
    instance_create_timeout_minutes = 31
  }
  expect_failures = [var.instance_create_timeout_minutes]
}

run "on_demand_requires_reviewed_price" {
  command = plan
  variables {
    compute_enabled = true
    purchase_option = "on-demand"
  }
  expect_failures = [aws_instance.llm]
}

run "on_demand_price_respects_session_cap" {
  command = plan
  variables {
    compute_enabled         = true
    purchase_option         = "on-demand"
    on_demand_price_usd     = "1.20"
    max_runtime_hours       = 8
    session_compute_cap_usd = 5
  }
  expect_failures = [aws_instance.llm]
}

run "on_demand_within_cap_plans" {
  command = plan
  variables {
    compute_enabled         = true
    purchase_option         = "on-demand"
    on_demand_price_usd     = "1.20"
    max_runtime_hours       = 4
    session_compute_cap_usd = 5
  }
  assert {
    condition     = length(aws_instance.llm) == 1
    error_message = "Reviewed On-Demand launch within the cap must plan."
  }
}

run "purchase_option_is_restricted" {
  command = plan
  variables {
    purchase_option = "reserved"
  }
  expect_failures = [var.purchase_option]
}

run "reasoning_mode_is_restricted" {
  command = plan
  variables {
    reasoning = "on"
  }
  expect_failures = [var.reasoning]
}

run "default_server_command_is_unchanged" {
  command = plan
  variables {
    compute_enabled = true
  }
  assert {
    condition     = join(" ", local.server_args) == "--cors-origins localhost --no-ui --no-slots --parallel 1 --metrics --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 --jinja"
    error_message = "Without runtime_options the server command must stay the same."
  }
}

run "runtime_options_reach_the_server" {
  command = plan
  variables {
    compute_enabled = true
    runtime_options = { threads = 8, kv_type = "f16", ubatch_size = 2048 }
  }
  assert {
    condition     = endswith(join(" ", local.server_args), "--jinja --cache-type-k f16 --cache-type-v f16 --threads 8 --ubatch-size 2048")
    error_message = "Options must follow the common flags, sorted by name as in model_manager.py."
  }
}

run "runtime_option_out_of_range" {
  command = plan
  variables {
    compute_enabled = true
    runtime_options = { batch_size = 16385 }
  }
  expect_failures = [aws_instance.llm]
}

run "runtime_option_unknown" {
  command = plan
  variables {
    compute_enabled = true
    runtime_options = { host = "0.0.0.0" }
  }
  expect_failures = [aws_instance.llm]
}

run "runtime_option_injection" {
  command = plan
  variables {
    compute_enabled = true
    runtime_options = { kv_type = "q8_0 --host 0.0.0.0" }
  }
  expect_failures = [aws_instance.llm]
}

run "split_model_plans" {
  command = plan
  variables {
    compute_enabled  = true
    model_url        = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/Q4/m-00001-of-00003.gguf"
    model_size_bytes = 27010000000
    model_sha256     = "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
    model_parts = [
      { sha256 = "1111111111111111111111111111111111111111111111111111111111111111", size_bytes = 10000000 },
      { sha256 = "2222222222222222222222222222222222222222222222222222222222222222", size_bytes = 20000000000 },
      { sha256 = "3333333333333333333333333333333333333333333333333333333333333333", size_bytes = 7000000000 },
    ]
  }
  assert {
    condition     = output.model_cache_filename == "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb-00001-of-00003.gguf" && output.model_artifact_sha256 == "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
    error_message = "A split model must be cached and identified by the ordered part checksums."
  }
  assert {
    condition = split("\n", local.model_downloads)[2] == join(" ", [
      "3333333333333333333333333333333333333333333333333333333333333333", "7000000000", "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb-00003-of-00003.gguf",
      "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/Q4/m-00003-of-00003.gguf",
    ])
    error_message = "Every part needs its own checksum, size, cache name and URL."
  }
}

run "split_model_reordered_parts" {
  command = plan
  variables {
    compute_enabled  = true
    model_url        = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/Q4/m-00001-of-00003.gguf"
    model_size_bytes = 27010000000
    model_sha256     = "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
    model_parts = [
      { sha256 = "2222222222222222222222222222222222222222222222222222222222222222", size_bytes = 20000000000 },
      { sha256 = "1111111111111111111111111111111111111111111111111111111111111111", size_bytes = 10000000 },
      { sha256 = "3333333333333333333333333333333333333333333333333333333333333333", size_bytes = 7000000000 },
    ]
  }
  expect_failures = [aws_instance.llm]
}

run "split_model_missing_part" {
  command = plan
  variables {
    compute_enabled  = true
    model_url        = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/Q4/m-00001-of-00003.gguf"
    model_size_bytes = 20010000000
    model_sha256     = "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
    model_parts = [
      { sha256 = "1111111111111111111111111111111111111111111111111111111111111111", size_bytes = 10000000 },
      { sha256 = "2222222222222222222222222222222222222222222222222222222222222222", size_bytes = 20000000000 },
    ]
  }
  expect_failures = [aws_instance.llm]
}

run "split_model_wrong_total" {
  command = plan
  variables {
    compute_enabled  = true
    model_url        = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/Q4/m-00001-of-00003.gguf"
    model_size_bytes = 27010000001
    model_sha256     = "8f5e74ae47c610bd7254240bb986d4c37b65e4617a0e947b36bde875e1de4adb"
    model_parts = [
      { sha256 = "1111111111111111111111111111111111111111111111111111111111111111", size_bytes = 10000000 },
      { sha256 = "2222222222222222222222222222222222222222222222222222222222222222", size_bytes = 20000000000 },
      { sha256 = "3333333333333333333333333333333333333333333333333333333333333333", size_bytes = 7000000000 },
    ]
  }
  expect_failures = [aws_instance.llm]
}

run "split_url_without_parts" {
  command = plan
  variables {
    compute_enabled = true
    model_url       = "https://huggingface.co/example/mock/resolve/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/m-00001-of-00003.gguf"
  }
  expect_failures = [aws_instance.llm]
}
