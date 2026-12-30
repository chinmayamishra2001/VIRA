# Internal load balancer in the private subnets. It is not reachable from the internet: CloudFront reaches it
# privately through a VPC origin (cloudfront.tf), and TLS for browsers ends at CloudFront.

resource "aws_lb" "this" {
  name                       = "${local.prefix}-alb"
  load_balancer_type         = "application"
  internal                   = true
  subnets                    = var.private_subnet_ids
  security_groups            = [aws_security_group.alb.id]
  idle_timeout               = 300 # CloudFront's own origin timeout (60 s) is the tighter limit
  drop_invalid_header_fields = true
  enable_deletion_protection = false
}

resource "aws_lb_target_group" "vira" {
  name                 = "${local.prefix}-tg"
  port                 = var.container_port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 60

  health_check {
    path                = "/" # redirects to /app; no sign-in or outside call needed
    matcher             = "200-399"
    interval            = 30
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  # Off (VAPT, 2026-12-17): its AWSALB / AWSALBCORS cookies can't be marked Secure while CloudFront reaches the ALB over
  # HTTP, and with one task (desired_count = 1) it only mattered during the short overlap of a deployment, when a live
  # chat may now need a refresh.
  stickiness {
    type    = "lb_cookie"
    enabled = false
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.vira.arn
  }
}

# Web-only UAT: Teams' endpoint isn't reachable.
resource "aws_lb_listener_rule" "block_teams" {
  count        = var.enable_teams_endpoint ? 0 : 1
  listener_arn = aws_lb_listener.http.arn
  priority     = 10

  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Not found"
      status_code  = "404"
    }
  }

  condition {
    path_pattern {
      values = ["/api/messages", "/api/messages/*"]
    }
  }
}

# VAPT A1: /api/approvals/{id}/approve|reject acts on Freshservice as VIRA. start_server.py now requires VIRA_WEBHOOK_KEY
# for it, and nothing in VIRA links to it (the web app uses /api/web/approvals/...), so UAT also refuses it here as a
# second layer. Remove this rule only if an outside system holding the key needs it.
resource "aws_lb_listener_rule" "block_approval_links" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 20

  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Not found"
      status_code  = "404"
    }
  }

  condition {
    path_pattern {
      values = ["/api/approvals/*"]
    }
  }
}
