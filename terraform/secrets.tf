# One secret holding VIRA's keys and passwords as JSON ({"GEMINI_API_KEY": "...", ...}).
# Terraform creates the empty secret only; the values are put in outside Terraform (see README) so they never end up
# in the Terraform state or in Git.
resource "aws_secretsmanager_secret" "env" {
  name                    = "${var.name}/${var.environment}/env"
  description             = "VIRA ${var.environment} settings (keys, passwords). Keys must match secret_keys in Terraform."
  recovery_window_in_days = 7
}
