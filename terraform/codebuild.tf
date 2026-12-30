# Builds the VIRA image in AWS (no Docker needed on a laptop): CodeBuild pulls var.github_branch from GitHub through a
# CodeConnections connection, runs `docker build` with the repository's Dockerfile and pushes the image to ECR.
#
# The connection is created PENDING. Someone allowed to install GitHub apps on the organisation must finish it once in
# the AWS console (Developer Tools > Settings > Connections > Update pending connection). See README "Phase 1".

resource "aws_codestarconnections_connection" "github" {
  name          = "${local.prefix}-github"
  provider_type = "GitHub"
}

resource "aws_cloudwatch_log_group" "codebuild" {
  name              = "/codebuild/${local.prefix}-image"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "codebuild_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "codebuild" {
  name               = "${local.prefix}-codebuild"
  assume_role_policy = data.aws_iam_policy_document.codebuild_assume.json
}

data "aws_iam_policy_document" "codebuild" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.codebuild.arn}:*"]
  }

  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "EcrPush"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [aws_ecr_repository.vira.arn]
  }

  statement {
    sid = "GitHubConnection"
    actions = [
      "codeconnections:GetConnection",
      "codeconnections:GetConnectionToken",
      "codeconnections:UseConnection",
      "codestar-connections:GetConnection",
      "codestar-connections:GetConnectionToken",
      "codestar-connections:UseConnection",
    ]
    resources = [
      aws_codestarconnections_connection.github.arn,
      replace(aws_codestarconnections_connection.github.arn, ":codestar-connections:", ":codeconnections:"),
    ]
  }
}

resource "aws_iam_role_policy" "codebuild" {
  name   = "vira-image-build"
  role   = aws_iam_role.codebuild.id
  policy = data.aws_iam_policy_document.codebuild.json
}

resource "aws_codebuild_project" "image" {
  name           = "${local.prefix}-image"
  description    = "Builds the VIRA ${var.environment} image from ${var.github_branch} and pushes it to ECR"
  service_role   = aws_iam_role.codebuild.arn
  build_timeout  = 60
  queued_timeout = 60
  source_version = var.github_branch

  source {
    type            = "GITHUB"
    location        = var.github_repository_url
    git_clone_depth = 1
    buildspec       = file("${path.module}/codebuild/buildspec.yml")

    auth {
      type     = "CODECONNECTIONS"
      resource = aws_codestarconnections_connection.github.arn
    }
  }

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    type            = "LINUX_CONTAINER"
    compute_type    = "BUILD_GENERAL1_MEDIUM"
    image           = "aws/codebuild/amazonlinux-x86_64-standard:5.0"
    privileged_mode = true # needed for docker build

    environment_variable {
      name  = "REPO_URI"
      value = aws_ecr_repository.vira.repository_url
    }

    environment_variable {
      name  = "REPO_NAME"
      value = aws_ecr_repository.vira.name
    }

    environment_variable {
      name  = "IMAGE_TAG"
      value = "" # set per build by scripts/build-image.ps1
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.codebuild.name
    }
  }

  depends_on = [aws_iam_role_policy.codebuild]
}
