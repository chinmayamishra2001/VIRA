terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.80"
    }
  }

  # State lives in S3 (private, versioned, encrypted, HTTPS-only bucket created by hand on 2026-12-07).
  # use_lockfile (S3-native locking) needs Terraform 1.10+.
  backend "s3" {
    bucket       = "vira-terraform-state-912564796433"
    key          = "vira/uat/terraform.tfstate"
    region       = "eu-west-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = merge({
      Application = "VIRA"
      Environment = var.environment
      ManagedBy   = "Terraform"
    }, var.tags)
  }
}
