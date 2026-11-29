variable "expected_account_id" {
  type        = string
  description = "Approved AWS account ID; keep in private tfvars."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_account_id))
    error_message = "Specify the approved 12-digit AWS account ID."
  }
}

variable "aws_profile" {
  type        = string
  default     = null
  description = "Optional local AWS CLI profile; null uses the default credential chain."
}
variable "subnet_id" {
  type        = string
  description = "Approved existing subnet in eu-north-1a with outbound connectivity."
}
variable "ssm_instance_profile" {
  type        = string
  description = "Approved existing EC2 instance profile with SSM permissions."
}
variable "associate_public_ip" {
  type    = bool
  default = false
}
variable "compute_enabled" {
  type    = bool
  default = false
}
variable "ami_id" {
  type    = string
  default = null
  validation {
    condition     = var.ami_id == null ? true : can(regex("^ami-[a-f0-9]{8,17}$", var.ami_id))
    error_message = "Specify an immutable AMI ID."
  }
}
variable "instance_type" {
  type    = string
  default = "g7.4xlarge"
}
variable "spot_max_price" {
  type    = string
  default = "0.60"
  validation {
    condition     = can(tonumber(var.spot_max_price)) && try(tonumber(var.spot_max_price) > 0, false)
    error_message = "Specify a positive USD hourly price."
  }
}
variable "models_disk_gib" {
  type    = number
  default = 200
  validation {
    condition     = var.models_disk_gib >= 40 && var.models_disk_gib <= 1024 && floor(var.models_disk_gib) == var.models_disk_gib
    error_message = "Model disk must be an integer between 40 and 1024 GiB."
  }
}
variable "model_url" {
  type    = string
  default = ""
  validation {
    condition     = var.model_url == "" || can(regex("^https://huggingface\\.co/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/resolve/[a-fA-F0-9]{40}/[A-Za-z0-9._/-]+[.]gguf$", var.model_url))
    error_message = "Use a Hugging Face GGUF URL pinned to a full 40-character commit SHA."
  }
}
variable "model_filename" {
  type    = string
  default = "Qwen3.8-27B-Q8_0.gguf"
  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]+\\.gguf$", var.model_filename))
    error_message = "Use a simple GGUF filename."
  }
}
variable "model_sha256" {
  type        = string
  default     = ""
  description = "Expected SHA256 from trusted model metadata; mandatory for compute."
  validation {
    condition     = var.model_sha256 == "" || can(regex("^[a-fA-F0-9]{64}$", var.model_sha256))
    error_message = "Use an empty string or 64 hex characters."
  }
}
variable "llama_image" {
  type    = string
  default = ""
  validation {
    condition     = var.llama_image == "" || can(regex("^ghcr\\.io/ggml-org/llama\\.cpp@sha256:[a-f0-9]{64}$", var.llama_image))
    error_message = "Use the official llama.cpp container pinned by SHA256 digest."
  }
}
variable "context_size" {
  type    = number
  default = 32768
  validation {
    condition     = var.context_size >= 2048 && var.context_size <= 262144 && floor(var.context_size) == var.context_size
    error_message = "Context must be an integer between 2048 and 262144."
  }
}
variable "gpu_layers" {
  type    = string
  default = "auto"
  validation {
    condition     = can(regex("^(auto|all|[0-9]+)$", var.gpu_layers))
    error_message = "Use auto, all or a nonnegative layer count."
  }
}

variable "max_runtime_hours" {
  type    = number
  default = 8
  validation {
    condition     = var.max_runtime_hours >= 1 && var.max_runtime_hours <= 24 && floor(var.max_runtime_hours) == var.max_runtime_hours
    error_message = "Maximum runtime must be an integer from 1 to 24 hours."
  }
}
variable "idle_timeout_minutes" {
  type    = number
  default = 30
  validation {
    condition     = var.idle_timeout_minutes >= 0 && var.idle_timeout_minutes <= 180 && floor(var.idle_timeout_minutes) == var.idle_timeout_minutes
    error_message = "Use 0 to disable idle shutdown or an integer up to 180 minutes."
  }
}
variable "session_compute_cap_usd" {
  type        = number
  default     = 5
  description = "Estimated Spot compute allowance per launch, not an AWS billing cap."
  validation {
    condition     = var.session_compute_cap_usd > 0 && var.session_compute_cap_usd <= 200
    error_message = "Session compute allowance must be greater than zero and at most USD 200."
  }
}
