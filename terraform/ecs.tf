resource "aws_cloudwatch_log_group" "vira" {
  name              = "/ecs/${local.prefix}"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_cluster" "this" {
  name = local.prefix

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "vira" {
  family                   = local.prefix
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  volume {
    name = "data"

    efs_volume_configuration {
      file_system_id     = aws_efs_file_system.data.id
      transit_encryption = "ENABLED"

      authorization_config {
        access_point_id = aws_efs_access_point.data.id
        iam             = "ENABLED"
      }
    }
  }

  container_definitions = jsonencode([{
    name      = "vira"
    image     = "${aws_ecr_repository.vira.repository_url}:${var.image_tag}"
    essential = true

    portMappings = [{
      containerPort = var.container_port
      protocol      = "tcp"
    }]

    environment = [for k in sort(keys(local.environment)) : { name = k, value = local.environment[k] }]

    secrets = [for k in var.secret_keys : {
      name      = k
      valueFrom = "${aws_secretsmanager_secret.env.arn}:${k}::"
    }]

    mountPoints = [{
      sourceVolume  = "data"
      containerPath = "/data"
      readOnly      = false
    }]

    # Same check as the Dockerfile HEALTHCHECK (ECS ignores the image's own).
    healthCheck = {
      command     = ["CMD", "python", "-c", "import http.client,os,sys; c=http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT','8082')), timeout=4); c.request('GET','/'); sys.exit(0 if c.getresponse().status < 500 else 1)"]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 90
    }

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.vira.name
        awslogs-region        = var.aws_region
        awslogs-stream-prefix = "vira"
      }
    }

    linuxParameters = {
      initProcessEnabled = true # reaps LibreOffice child processes; needed for ECS Exec too
    }
  }])
}

resource "aws_ecs_service" "vira" {
  name                              = local.prefix
  cluster                           = aws_ecs_cluster.this.id
  task_definition                   = aws_ecs_task_definition.vira.arn
  desired_count                     = var.desired_count
  launch_type                       = "FARGATE"
  platform_version                  = "LATEST"
  enable_execute_command            = var.enable_ecs_exec
  health_check_grace_period_seconds = 120
  propagate_tags                    = "SERVICE"

  # New task starts and turns healthy before the old one stops; a failed deployment rolls back.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.vira.arn
    container_name   = "vira"
    container_port   = var.container_port
  }

  depends_on = [
    aws_lb_listener.http,
    aws_efs_mount_target.data,
    aws_iam_role_policy.task,
    aws_efs_file_system_policy.data,
  ]
}
