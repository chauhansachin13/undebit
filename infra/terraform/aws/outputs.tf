output "url" {
  description = "Console and API (same origin; the API lives under /v1)."
  value       = "http://${aws_lb.main.dns_name}"
}

output "ecr_backend" {
  value = aws_ecr_repository.repo["backend"].repository_url
}

output "ecr_web" {
  value = aws_ecr_repository.repo["web"].repository_url
}

output "channel_token_secret" {
  description = "Secrets Manager name holding the token the bank's app backend sends as X-Channel-Token."
  value       = "${var.name}/UNDEBIT_CHANNEL_TOKEN"
}

output "api_token_secret" {
  description = "Secrets Manager name holding the operations bearer token."
  value       = "${var.name}/UNDEBIT_API_TOKEN"
}
