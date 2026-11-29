terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
provider "aws" {
  region  = "eu-north-1"
  profile = var.aws_profile
  default_tags {
    tags = { Project = "sec-ai-eval-infra", ManagedBy = "Terraform" }
  }
}
data "aws_subnet" "selected" {
  id = var.subnet_id
}
data "aws_ssm_parameter" "dlami" {
  count = var.compute_enabled && var.ami_id == null ? 1 : 0
  name  = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"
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
  }
}
resource "aws_instance" "llm" {
  count                       = var.compute_enabled ? 1 : 0
  ami                         = var.ami_id != null ? var.ami_id : data.aws_ssm_parameter.dlami[0].value
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  associate_public_ip_address = var.associate_public_ip
  vpc_security_group_ids      = [aws_security_group.llm.id]
  iam_instance_profile        = var.ssm_instance_profile
  instance_market_options {
    market_type = "spot"
    spot_options {
      max_price                      = var.spot_max_price
      spot_instance_type             = "one-time"
      instance_interruption_behavior = "terminate"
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
  user_data = templatefile("${path.module}/bootstrap.sh.tftpl", {
    volume_id      = aws_ebs_volume.models.id
    model_url      = var.model_url
    model_filename = var.model_filename
    model_sha256   = var.model_sha256
    image          = var.llama_image
    context_size   = var.context_size
    gpu_layers     = var.gpu_layers
  })
  user_data_replace_on_change = true
  tags                        = { Name = "sec-ai-eval-spot" }
  lifecycle {
    precondition {
      condition     = data.aws_subnet.selected.availability_zone == "eu-north-1a"
      error_message = "Select an authorized subnet in eu-north-1a."
    }
    ignore_changes = [ami]
  }
}
resource "aws_volume_attachment" "models" {
  count       = var.compute_enabled ? 1 : 0
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.models.id
  instance_id = aws_instance.llm[0].id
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
