variable "expected_account_id" {
  type        = string
  description = "Approved AWS account ID; keep in private tfvars."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_account_id)) && var.expected_account_id != "000000000000"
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
  description = "Approved existing subnet in the authorized AZ with outbound connectivity."
  validation {
    condition     = can(regex("^subnet-[a-f0-9]{8,17}$", var.subnet_id))
    error_message = "Specify the approved subnet ID."
  }
}
variable "ssm_instance_profile" {
  type        = string
  description = "Approved existing EC2 instance profile with SSM permissions."
  validation {
    condition     = can(regex("^[A-Za-z0-9_+=,.@-]{1,128}$", var.ssm_instance_profile)) && var.ssm_instance_profile != "REPLACE"
    error_message = "Specify an approved existing instance profile name."
  }
}
variable "termination_role" {
  type        = string
  default     = ""
  description = "Existing IAM role name that EventBridge Scheduler uses to terminate the instance; required for compute."
  validation {
    condition     = var.termination_role == "" || (can(regex("^[A-Za-z0-9_+=,.@-]{1,64}$", var.termination_role)) && var.termination_role != "REPLACE")
    error_message = "Specify an approved existing role name, not an ARN."
  }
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
variable "reasoning" {
  type        = string
  default     = "auto"
  description = "llama-server --reasoning: auto (template default) or off. off avoids llama.cpp b12855 Anthropic stream block ordering and parsing of tool calls drafted inside reasoning (see docs/claude-compatibility.md)."
  validation {
    condition     = contains(["auto", "off"], var.reasoning)
    error_message = "reasoning must be auto or off."
  }
}
variable "purchase_option" {
  type        = string
  default     = "spot"
  description = "spot (default) or on-demand. On-demand also requires on_demand_price_usd and llm.ps1 -AllowOnDemand."
  validation {
    condition     = contains(["spot", "on-demand"], var.purchase_option)
    error_message = "purchase_option must be spot or on-demand."
  }
}
variable "on_demand_price_usd" {
  type        = string
  default     = ""
  description = "Reviewed published On-Demand USD hourly price for instance_type in eu-north-1; used for the cost cap."
  validation {
    condition     = var.on_demand_price_usd == "" || can(regex("^[0-9]+([.][0-9]{1,6})?$", var.on_demand_price_usd))
    error_message = "Specify the On-Demand hourly price as a decimal USD amount, or leave empty for Spot."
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
    condition     = var.model_url == "" || (length(var.model_url) <= 512 && can(regex("^https://huggingface\\.co/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/resolve/[a-fA-F0-9]{40}/([A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+[.]gguf$", var.model_url)) && length(regexall("(^|/)[.]{1,2}(/|$)", var.model_url)) == 0)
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
  description = "Expected SHA256 from trusted model metadata; mandatory for compute. For a split model, the SHA256 over the ordered part checksums (model_manager.py computes it)."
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
    condition     = can(regex("^(auto|all|[0-9]{1,4})$", var.gpu_layers))
    error_message = "Use auto, all or a nonnegative layer count."
  }
}

variable "runtime_options" {
  type        = map(string)
  default     = {}
  description = "Optional llama-server settings of the model profile; names and ranges are in models/runtime-options.json."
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
variable "connected_idle_timeout_minutes" {
  type        = number
  default     = 120
  description = "Idle limit while an SSM session (operator tunnel) is open; still bounded by max_runtime_hours."
  validation {
    condition     = var.connected_idle_timeout_minutes >= 1 && var.connected_idle_timeout_minutes <= 480 && floor(var.connected_idle_timeout_minutes) == var.connected_idle_timeout_minutes
    error_message = "Use an integer from 1 to 480 minutes."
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

variable "model_id" {
  type        = string
  default     = "local-model"
  description = "Logical model ID; not proof of actual model identity."
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9._-]{0,79}$", var.model_id))
    error_message = "Use a simple lowercase model ID."
  }
}
variable "model_size_bytes" {
  type        = number
  default     = 0
  description = "Trusted exact GGUF size; required for compute."
  validation {
    condition     = var.model_size_bytes >= 0 && var.model_size_bytes <= 1099511627776 && floor(var.model_size_bytes) == var.model_size_bytes
    error_message = "Specify a nonnegative integer file size in bytes."
  }
}
variable "model_parts" {
  type        = list(object({ sha256 = string, size_bytes = number }))
  default     = []
  description = "Every part of a split GGUF, in order. Empty for a single file. model_url is then the URL of part 1."
  validation {
    condition     = length(var.model_parts) == 0 || (length(var.model_parts) >= 2 && length(var.model_parts) <= 16)
    error_message = "List 2 to 16 parts, or none for a single-file model."
  }
  validation {
    condition     = alltrue([for p in var.model_parts : can(regex("^[a-f0-9]{64}$", p.sha256)) && p.size_bytes > 0 && floor(p.size_bytes) == p.size_bytes])
    error_message = "Each part needs a lowercase SHA256 and a positive integer size."
  }
}
variable "min_host_ram_mib" {
  type        = number
  default     = 0
  description = "Reviewed minimum available host memory estimate."
  validation {
    condition     = var.min_host_ram_mib >= 0 && var.min_host_ram_mib <= 1048576 && floor(var.min_host_ram_mib) == var.min_host_ram_mib
    error_message = "Specify an integer memory requirement in MiB."
  }
}
variable "min_gpu_vram_mib" {
  type        = number
  default     = 0
  description = "Reviewed minimum free memory on the single GPU."
  validation {
    condition     = var.min_gpu_vram_mib >= 0 && var.min_gpu_vram_mib <= 1048576 && floor(var.min_gpu_vram_mib) == var.min_gpu_vram_mib
    error_message = "Specify an integer GPU memory requirement in MiB."
  }
}

variable "authorized_az" {
  type        = string
  default     = "eu-north-1a"
  description = "Explicitly approved Stockholm AZ; changing it does not authorize EBS replacement."
  validation {
    condition     = can(regex("^eu-north-1[a-z]$", var.authorized_az))
    error_message = "Specify an approved eu-north-1 Availability Zone."
  }
}

variable "instance_create_timeout_minutes" {
  type        = number
  default     = 5
  description = "Wait for a created instance to run; does not bound RunInstances API retries (see provider max_retries)."
  validation {
    condition     = var.instance_create_timeout_minutes >= 2 && var.instance_create_timeout_minutes <= 30 && floor(var.instance_create_timeout_minutes) == var.instance_create_timeout_minutes
    error_message = "Specify an integer instance creation timeout from 2 to 30 minutes."
  }
}
