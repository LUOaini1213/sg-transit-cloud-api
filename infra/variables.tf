variable "region" {
  type    = string
  default = "ap-southeast-1"
}

variable "project" {
  type    = string
  default = "sg-transit-cloud-api"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "prefix" {
  description = "Short prefix for resource names."
  type        = string
  default     = "sgtc"
}

variable "schedule_enabled" {
  description = "Run the ingestion schedules. Off for tests so runs are deterministic."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "cors_origin" {
  description = "Single browser origin allowed to call the API (empty = no CORS header)."
  type        = string
  default     = ""
}

variable "process_timeout_s" {
  description = "Timeout of the processing Lambda."
  type        = number
  default     = 60
}

variable "queue_visibility_timeout_s" {
  description = "Page queue visibility timeout. AWS recommends 6x the consumer timeout; tests shorten both so the DLQ path runs in about a minute."
  type        = number
  default     = 360
  validation {
    condition     = var.queue_visibility_timeout_s >= var.process_timeout_s
    error_message = "Visibility timeout must be at least the processing Lambda timeout."
  }
}

# The variables below default to what the LocalStack path in CI uses.
# infra/real.tfvars sets them for a run in a real account.

variable "tag_alarms" {
  description = "Tag the alarms. Off on LocalStack 4.14, whose DescribeAlarms fails on tagged alarms."
  type        = bool
  default     = false
}

variable "process_max_concurrency" {
  description = "Most copies of the processing Lambda the queue may start at once (null = no limit). A new AWS account may be limited to 10 concurrent executions for all functions together, and a throttled batch can count as a receive, so without a limit good pages could reach the DLQ."
  type        = number
  default     = null
}

variable "gateway_csp" {
  description = "Content-Security-Policy on responses API Gateway generates itself."
  type        = string
  default     = "default-src ''none''; frame-ancestors ''none''"
}

variable "throttle_rate" {
  description = "Requests per second API Gateway lets through for each method (not for all of them together)."
  type        = number
  default     = 50
}

variable "throttle_burst" {
  description = "Requests per method that may arrive at once on top of the rate."
  type        = number
  default     = 100
}

variable "probe_enabled" {
  description = "Create one probe function per Lambda role. It tries actions the role must not have; see infra/probe/probe.py."
  type        = bool
  default     = false
}

variable "analytics_enabled" {
  description = "Create the SQL layer and its workflow (Athena, Glue Data Catalog, Step Functions); see infra/analytics.tf. LocalStack's community edition has no Athena."
  type        = bool
  default     = false
}
