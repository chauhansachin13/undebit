variable "name" {
  description = "Prefix for every resource."
  type        = string
  default     = "undebit"
}

variable "region" {
  description = "AWS region (ap-south-1 is Mumbai)."
  type        = string
  default     = "ap-south-1"
}

variable "image_tag" {
  description = "Tag of the backend and web images pushed to ECR."
  type        = string
  default     = "latest"
}

variable "api_desired_count" {
  type    = number
  default = 2
}

variable "llm_env" {
  description = "Non-secret LLM settings for the API and worker, e.g. { UNDEBIT_LLM_MODEL = \"claude-opus-5-5\" }."
  type        = map(string)
  default     = {}
}

variable "anthropic_api_key" {
  description = "Optional. Stored in Secrets Manager; leave empty to run the offline scripted model."
  type        = string
  default     = ""
  sensitive   = true
}

variable "slack_approvers" {
  description = "Slack user IDs allowed to approve, reject or audit. The buttons stay off while this is empty."
  type        = list(string)
  default     = []
}

variable "slack_bot_token" {
  type      = string
  default   = ""
  sensitive = true
}

variable "slack_app_token" {
  type      = string
  default   = ""
  sensitive = true
}
