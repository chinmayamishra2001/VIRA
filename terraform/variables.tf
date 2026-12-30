# ---------------------------------------------------------------- general

variable "aws_region" {
  description = "AWS region of the UAT VPC."
  type        = string
}

variable "environment" {
  description = "Environment name, used in resource names and tags."
  type        = string
  default     = "uat"
}

variable "name" {
  description = "Application name, used in resource names."
  type        = string
  default     = "vira"
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------- existing network

variable "vpc_id" {
  description = "Existing UAT VPC."
  type        = string
}

variable "private_subnet_ids" {
  description = "Existing private subnets (two or more AZs, routed through a NAT gateway) for the internal load balancer, the ECS task and the EFS mount targets."
  type        = list(string)
}

# ---------------------------------------------------------------- existing database

variable "db_security_group_id" {
  description = "Security group of the existing RDS / SQL Server. When set, an inbound rule for TCP 1433 from the VIRA task is added to it. Leave null if another team manages that group; then ask them to allow the output task_security_group_id."
  type        = string
  default     = null
}

variable "db_port" {
  description = "SQL Server port."
  type        = number
  default     = 1433
}

# ---------------------------------------------------------------- CloudFront

variable "cloudfront_price_class" {
  description = "CloudFront edge locations to use. PriceClass_All includes the African edges (Lagos, Johannesburg, Nairobi) nearest VIRA's users; PriceClass_100 is North America and Europe only."
  type        = string
  default     = "PriceClass_All"
}

# ---------------------------------------------------------------- image build (CodeBuild)

variable "github_repository_url" {
  description = "HTTPS URL of the GitHub repository CodeBuild builds the image from."
  type        = string
  default     = "https://github.com/BQUBE-AI/VIRA_Test.git"
}

variable "github_branch" {
  description = "Branch CodeBuild builds by default (build-image.ps1 can override it per build)."
  type        = string
  default     = "tadesina"
}

# ---------------------------------------------------------------- container

variable "image_tag" {
  description = "Tag of the VIRA image in ECR to run. Tags are immutable: push a new tag for every release."
  type        = string
}

variable "container_port" {
  description = "Port VIRA listens on inside the container."
  type        = number
  default     = 8082
}

variable "task_cpu" {
  description = "Fargate task CPU units (1024 = 1 vCPU). LibreOffice and page rendering need room."
  type        = number
  default     = 1024
}

variable "task_memory" {
  description = "Fargate task memory in MiB."
  type        = number
  default     = 4096
}

variable "desired_count" {
  description = "Number of tasks. Keep at 1: VIRA holds background jobs and caches in memory, and two copies would repeat that work."
  type        = number
  default     = 1

  validation {
    condition     = var.desired_count <= 1
    error_message = "VIRA must run as a single task (0 to stop it, 1 to run it)."
  }
}

variable "timezone" {
  description = "TZ for times shown in emails and pages."
  type        = string
  default     = "Africa/Lagos"
}

variable "enable_teams_endpoint" {
  description = "Allow Teams (Azure Bot Service) to reach /api/messages. False for a web-only UAT: the load balancer then answers 404 on that path. The web app does not use it."
  type        = bool
  default     = false
}

variable "environment_variables" {
  description = "Non-secret settings passed to the container as plain environment variables (e.g. MSSQL_SERVER, MSSQL_DATABASE, MSSQL_USER, VIRA_ADMINS, VIRA_MAIL_FROM, FRESHSERVICE_DOMAIN). Never put keys or passwords here; they go in Secrets Manager."
  type        = map(string)
  default     = {}
}

variable "secret_keys" {
  description = "Keys read from the Secrets Manager secret into environment variables of the same name. Every key listed must exist in the secret's JSON, or the task won't start."
  type        = list(string)
  default = [
    "MICROSOFT_APP_ID",
    "MICROSOFT_APP_PASSWORD",
    "MICROSOFT_APP_TENANT_ID",
    "GEMINI_API_KEY",
    "FRESHSERVICE_API_KEY",
    "AZURE_SEARCH_API_KEY",
    "MSSQL_PASSWORD",
    "VIRA_WEB_SECRET",
    "VIRA_WEBHOOK_KEY",
    "SHAREPOINT_CERT_PEM", # certificate + key for the hourly SharePoint group sync (scripts/new-sharepoint-cert.py)
  ]
}

variable "idp_jwt_secret_arn" {
  description = "Only to override: the secret VIRA reads the IDP's JWT_SECRET from at run time. Empty (default): the IDP's own secret for var.environment (local.idp_secrets in main.tf: uat/test -> omniparse-idp/app, prod -> omniparse-idp/app-prod). \"off\" turns per-person IDP sign-in off."
  type        = string
  default     = ""
}

variable "idp_jwt_secret_field" {
  description = "The JSON field holding the key in that secret (the IDP's own secrets call it JWT_SECRET)."
  type        = string
  default     = "JWT_SECRET"
}

variable "idp_jwt_secret_kms_key_arn" {
  description = "Only if the IDP secret is encrypted with a customer-managed KMS key: that key's ARN, so the task role may decrypt it. Leave empty for the default aws/secretsmanager key."
  type        = string
  default     = ""
}

variable "log_retention_days" {
  description = "CloudWatch log retention for the container logs."
  type        = number
  default     = 30
}

variable "enable_ecs_exec" {
  description = "Allow `aws ecs execute-command` into the running task for troubleshooting."
  type        = bool
  default     = true
}
