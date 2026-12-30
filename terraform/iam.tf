data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:ecs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:*"]
    }
  }
}

# ---------------------------------------------------------------- execution role (ECS agent: pull image, logs, secrets)

resource "aws_iam_role" "execution" {
  name               = "${local.prefix}-ecs-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_managed" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.env.arn]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "read-vira-secret"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ---------------------------------------------------------------- task role (the running app: EFS, ECS Exec)

resource "aws_iam_role" "task" {
  name               = "${local.prefix}-ecs-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "EFS"
    actions   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    resources = [aws_efs_file_system.data.arn]

    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [aws_efs_access_point.data.arn]
    }
  }

  # The running app reads the IDP's JWT_SECRET itself (idp_auth.py), only that one secret.
  dynamic "statement" {
    for_each = local.idp_secret_arn != "" ? [1] : []
    content {
      sid       = "ReadIdpJwtSecret"
      actions   = ["secretsmanager:GetSecretValue"]
      resources = [local.idp_secret_arn]
    }
  }

  dynamic "statement" {
    for_each = var.idp_jwt_secret_kms_key_arn != "" ? [1] : []
    content {
      sid       = "DecryptIdpJwtSecret"
      actions   = ["kms:Decrypt"]
      resources = [var.idp_jwt_secret_kms_key_arn]
    }
  }

  dynamic "statement" {
    for_each = var.enable_ecs_exec ? [1] : []
    content {
      sid = "ECSExec"
      actions = [
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
      ]
      resources = ["*"]
    }
  }
}

resource "aws_iam_role_policy" "task" {
  name   = "vira-task"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}
