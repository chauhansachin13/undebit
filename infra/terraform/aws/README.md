# AWS deployment (Terraform)

ECS Fargate (API x2, sweeper worker, console) behind one Application Load Balancer, RDS PostgreSQL 16,
ElastiCache Redis, secrets in Secrets Manager, logs in CloudWatch. Region defaults to ap-south-1 (Mumbai).

```bash
cd infra/terraform/aws
terraform init
terraform apply -target=aws_ecr_repository.repo          # 1. registries first
# 2. build and push the images (from the repository root)
aws ecr get-login-password | docker login --username AWS --password-stdin <account>.dkr.ecr.ap-south-1.amazonaws.com
docker build -f infra/docker/backend.Dockerfile -t <ecr_backend>:latest . && docker push <ecr_backend>:latest
docker build -f infra/docker/web.Dockerfile --build-arg VITE_API_URL= -t <ecr_web>:latest . && docker push <ecr_web>:latest
terraform apply                                          # 3. everything else
```

`VITE_API_URL=` (empty) makes the console call the API on its own origin; the load balancer sends `/v1/*`,
`/health` and `/docs` to the API and everything else to the console. Put HTTPS (an ACM certificate on the
listener) in front before real use. Rough cost at rest: about USD 90 a month (Fargate, ALB, RDS and Redis on
the smallest sizes).
