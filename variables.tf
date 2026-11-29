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
}
variable "model_url" {
  type    = string
  default = "https://huggingface.co/bartowski/Qwen3.8-27B-GGUF/resolve/main/Qwen3.8-27B-Q8_0.gguf"
  validation {
    condition     = can(regex("^https://huggingface\\.co/[A-Za-z0-9._/-]+$", var.model_url))
    error_message = "Use an HTTPS Hugging Face model URL without shell metacharacters."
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
  description = "Optional expected SHA256 from trusted model metadata; strongly recommended."
  validation {
    condition     = var.model_sha256 == "" || can(regex("^[a-fA-F0-9]{64}$", var.model_sha256))
    error_message = "Use an empty string or 64 hex characters."
  }
}
variable "llama_image" {
  type    = string
  default = "ghcr.io/ggml-org/llama.cpp:server-cuda"
  validation {
    condition     = can(regex("^ghcr\\.io/ggml-org/llama\\.cpp[:@][A-Za-z0-9:._-]+$", var.llama_image))
    error_message = "Use the official llama.cpp container tag or digest."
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
