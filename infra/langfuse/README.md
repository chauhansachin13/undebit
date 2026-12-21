# LangFuse (self-hosted)

Undebit sends one trace per graph run to LangFuse, grouped by case reference (session), with personal data
masked before export. To run LangFuse next to Undebit:

```bash
curl -fsSL -o infra/langfuse/docker-compose.yml https://raw.githubusercontent.com/langfuse/langfuse/main/docker-compose.yml
docker compose -f infra/langfuse/docker-compose.yml --env-file infra/langfuse/.env up -d
```

`infra/langfuse/.env` can create the organisation, project and API keys with no clicking (LangFuse's
headless initialisation). Use your own values:

```
LANGFUSE_INIT_ORG_ID=undebit
LANGFUSE_INIT_PROJECT_ID=undebit
LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-local
LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-local
LANGFUSE_INIT_USER_EMAIL=ops@example.com
LANGFUSE_INIT_USER_PASSWORD=change-me-please
```

Then set `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL=http://localhost:3000` for the
API and the worker. The LangFuse stack needs about 4 GB of RAM (web, worker, ClickHouse, MinIO, Redis, Postgres).
