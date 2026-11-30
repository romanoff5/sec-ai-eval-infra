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
    condition     = length(aws_instance.llm) == 0 && length(aws_volume_attachment.models) == 0 && length(aws_launch_template.llm) == 0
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
