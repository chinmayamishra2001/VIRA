# Internal load balancer: HTTP 80 from CloudFront's VPC origin only.
resource "aws_security_group" "alb" {
  name        = "${local.prefix}-alb"
  description = "VIRA ${var.environment} load balancer"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_cloudfront" {
  security_group_id            = aws_security_group.alb.id
  description                  = "HTTP from CloudFront VPC origins"
  ip_protocol                  = "tcp"
  from_port                    = 80
  to_port                      = 80
  referenced_security_group_id = data.aws_security_group.cloudfront_vpc_origins.id
}

resource "aws_vpc_security_group_egress_rule" "alb_to_task" {
  security_group_id            = aws_security_group.alb.id
  description                  = "To VIRA tasks"
  ip_protocol                  = "tcp"
  from_port                    = var.container_port
  to_port                      = var.container_port
  referenced_security_group_id = aws_security_group.task.id
}

# ECS task: the container port from the load balancer only. Outbound open: Graph, Gemini, Freshservice,
# Azure AI Search (through the NAT gateway), SQL Server and EFS.
resource "aws_security_group" "task" {
  name        = "${local.prefix}-task"
  description = "VIRA ${var.environment} ECS task"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "task_from_alb" {
  security_group_id            = aws_security_group.task.id
  description                  = "From the load balancer"
  ip_protocol                  = "tcp"
  from_port                    = var.container_port
  to_port                      = var.container_port
  referenced_security_group_id = aws_security_group.alb.id
}

resource "aws_vpc_security_group_egress_rule" "task_all" {
  security_group_id = aws_security_group.task.id
  description       = "Outbound: external APIs, SQL Server, EFS"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# EFS: NFS from the task only.
resource "aws_security_group" "efs" {
  name        = "${local.prefix}-efs"
  description = "VIRA ${var.environment} EFS"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "efs_from_task" {
  security_group_id            = aws_security_group.efs.id
  description                  = "NFS from VIRA tasks"
  ip_protocol                  = "tcp"
  from_port                    = 2049
  to_port                      = 2049
  referenced_security_group_id = aws_security_group.task.id
}

# Existing database: allow SQL Server from the task, if we're allowed to change its group.
resource "aws_vpc_security_group_ingress_rule" "db_from_task" {
  count                        = var.db_security_group_id == null ? 0 : 1
  security_group_id            = var.db_security_group_id
  description                  = "SQL Server from VIRA ${var.environment} tasks"
  ip_protocol                  = "tcp"
  from_port                    = var.db_port
  to_port                      = var.db_port
  referenced_security_group_id = aws_security_group.task.id
}
