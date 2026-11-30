variable "cost_budget_usd" {
  description = "Approved USD planning ceiling for the whole live lab session. This is a human guardrail recorded in tags, not an AWS hard spending cap."
  type        = number
  default     = 5.50

  validation {
    condition     = var.cost_budget_usd > 0 && var.cost_budget_usd <= 5.50
    error_message = "This approved session profile is limited to USD 5.50 including reserve."
  }
}

variable "max_session_hours" {
  description = "Whole-session planning lifetime including creation and cleanup. Reserve one hour for cleanup; this tag is not an automated AWS stop condition."
  type        = number
  default     = 2.5

  validation {
    condition     = var.max_session_hours >= 1 && var.max_session_hours <= 3
    error_message = "max_session_hours must be between 1 and 3, including cleanup."
  }
}

variable "session_subnet_cidr" {
  description = "Owner-reserved RFC1918 /20 in the dedicated VPC. Six /24s are allocated per session."
  type        = string
  validation {
    condition     = can(cidrnetmask(var.session_subnet_cidr)) && endswith(var.session_subnet_cidr, "/20")
    error_message = "Reserve an aligned IPv4 /20 in the dedicated VPC."
  }
}
