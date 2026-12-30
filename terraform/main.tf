locals {
  prefix     = "${var.name}-${var.environment}"
  public_url = "https://${aws_cloudfront_distribution.this.domain_name}"

  # Container paths. These win over anything with the same name in var.environment_variables.
  fixed_environment = {
    HOST                      = "0.0.0.0"
    PORT                      = tostring(var.container_port)
    VIRA_PUBLIC_URL           = local.public_url
    FLIPBOOK_STORAGE          = "/data/flipbooks"
    WEBCHAT_STORAGE           = "/data/webchat_files"
    SHAREPOINT_GROUP_MAP_FILE = "/data/sharepoint_group_map.json"
    LIBREOFFICE_PATH          = "/usr/bin/soffice"
    TZ                        = var.timezone
  }

  # Where VIRA reads the IDP's JWT_SECRET at run time (an address, not the key): the IDP's own secret in this same
  # AWS account, TEST or PROD by environment (separate keys). Never copied into VIRA's secret, settings or any env file:
  # the app reads it itself, in memory only (idp_auth.py); the task role may read only this one (iam.tf).
  idp_secrets = {
    uat  = "arn:aws:secretsmanager:eu-west-1:912564796433:secret:omniparse-idp/app-ruu8jV"
    test = "arn:aws:secretsmanager:eu-west-1:912564796433:secret:omniparse-idp/app-ruu8jV"
    prod = "arn:aws:secretsmanager:eu-west-1:912564796433:secret:omniparse-idp/app-prod-NQ7b2L"
  }
  idp_secret_arn  = var.idp_jwt_secret_arn == "off" ? "" : (var.idp_jwt_secret_arn != "" ? var.idp_jwt_secret_arn : lookup(local.idp_secrets, var.environment, ""))
  idp_environment = local.idp_secret_arn != "" ? { IDP_JWT_SECRET_ARN = local.idp_secret_arn, IDP_JWT_SECRET_FIELD = var.idp_jwt_secret_field } : {}

  environment = merge(var.environment_variables, local.idp_environment, local.fixed_environment)
}

data "aws_caller_identity" "current" {}

check "no_playground" {
  assert {
    condition     = !contains(keys(var.environment_variables), "PLAYGROUND")
    error_message = "PLAYGROUND must not be set on a deployed environment: it turns off Teams authentication."
  }
}

check "no_secrets_in_plain_env" {
  assert {
    condition     = length(setintersection(keys(var.environment_variables), toset(var.secret_keys))) == 0
    error_message = "A setting is listed both in environment_variables and secret_keys. Secrets belong only in Secrets Manager."
  }
}
