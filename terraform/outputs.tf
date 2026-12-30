output "ecr_repository_url" {
  description = "Push the VIRA image here (scripts/push-image.ps1)."
  value       = aws_ecr_repository.vira.repository_url
}

output "codebuild_project_name" {
  description = "CodeBuild project that builds and pushes the image (scripts/build-image.ps1)."
  value       = aws_codebuild_project.image.name
}

output "github_connection_arn" {
  description = "Finish this connection once in the console: Developer Tools > Settings > Connections."
  value       = aws_codestarconnections_connection.github.arn
}

output "github_connection_status" {
  value = aws_codestarconnections_connection.github.connection_status
}

output "secret_arn" {
  description = "Secrets Manager secret to fill with VIRA's keys and passwords (JSON)."
  value       = aws_secretsmanager_secret.env.arn
}

output "secret_name" {
  value = aws_secretsmanager_secret.env.name
}

output "public_url" {
  description = "VIRA's address: open <public_url>/app."
  value       = local.public_url
}

output "cloudfront_distribution_id" {
  value = aws_cloudfront_distribution.this.id
}

output "alb_dns_name" {
  description = "Internal load balancer (only reachable from inside the VPC and from CloudFront)."
  value       = aws_lb.this.dns_name
}

output "entra_redirect_uri" {
  description = "Add under Entra ID > App registrations > VIRA > Authentication > Web > Redirect URIs."
  value       = "${local.public_url}/auth/callback"
}

output "task_security_group_id" {
  description = "Allow TCP 1433 from this group on the database if db_security_group_id wasn't set."
  value       = aws_security_group.task.id
}

output "ecs_cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "ecs_service_name" {
  value = aws_ecs_service.vira.name
}

output "log_group" {
  value = aws_cloudwatch_log_group.vira.name
}

output "efs_file_system_id" {
  value = aws_efs_file_system.data.id
}
