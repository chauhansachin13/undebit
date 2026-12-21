resource "random_password" "db" {
  length  = 32
  special = false
}

resource "random_password" "api_token" {
  length  = 40
  special = false
}

resource "random_password" "channel_token" {
  length  = 40
  special = false
}

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "postgres" {
  identifier                 = var.name
  engine                     = "postgres"
  engine_version             = "16"
  instance_class             = "db.t4g.micro"
  allocated_storage          = 20
  max_allocated_storage      = 100
  storage_encrypted          = true
  db_name                    = "undebit"
  username                   = "undebit"
  password                   = random_password.db.result
  db_subnet_group_name       = aws_db_subnet_group.main.name
  vpc_security_group_ids     = [aws_security_group.data.id]
  backup_retention_period    = 7
  deletion_protection        = true
  skip_final_snapshot        = false
  final_snapshot_identifier  = "${var.name}-final"
  auto_minor_version_upgrade = true
}

resource "aws_elasticache_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_cluster" "redis" {
  cluster_id         = var.name
  engine             = "redis"
  node_type          = "cache.t4g.micro"
  num_cache_nodes    = 1
  port               = 6379
  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.data.id]
}

locals {
  database_url = "postgresql+psycopg://undebit:${random_password.db.result}@${aws_db_instance.postgres.address}:5432/undebit"
  redis_url    = "redis://${aws_elasticache_cluster.redis.cache_nodes[0].address}:6379/0"
  secret_values = {
    UNDEBIT_DATABASE_URL    = local.database_url
    UNDEBIT_API_TOKEN       = random_password.api_token.result
    UNDEBIT_CHANNEL_TOKEN   = random_password.channel_token.result
    ANTHROPIC_API_KEY       = var.anthropic_api_key
    UNDEBIT_SLACK_BOT_TOKEN = var.slack_bot_token
    UNDEBIT_SLACK_APP_TOKEN = var.slack_app_token
  }
  # Only create secrets that have a value. Whether a value is empty is not itself secret.
  secret_keys = toset([for k, v in local.secret_values : k if nonsensitive(v != "")])
}

resource "aws_secretsmanager_secret" "app" {
  for_each                = local.secret_keys
  name                    = "${var.name}/${each.key}"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "app" {
  for_each      = local.secret_keys
  secret_id     = aws_secretsmanager_secret.app[each.key].id
  secret_string = local.secret_values[each.key]
}
