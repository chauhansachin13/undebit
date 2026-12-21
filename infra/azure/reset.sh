#!/usr/bin/env bash
# Put the public sandbox back to its starting state: the seed database (if deploy.sh seed has uploaded one)
# plus a few fresh complaints for visitors to look at. Runs every night from undebit-reset.timer on the VM;
# safe to run by hand there (as root).
set -euo pipefail
cd "$(dirname "$0")"
seed=/opt/undebit-seed/seed.dump

docker compose stop api
docker compose exec -T postgres psql -q -U undebit -d postgres -v ON_ERROR_STOP=1 \
  -c 'DROP DATABASE IF EXISTS undebit WITH (FORCE)' -c 'CREATE DATABASE undebit'
if [[ -f $seed ]]; then
  docker compose exec -T postgres pg_restore -U undebit -d undebit --no-owner --no-privileges <"$seed"
fi
docker compose start api

for _ in $(seq 1 90); do
  if docker compose exec -T api python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)" 2>/dev/null; then
    docker compose exec -T api python - <fresh_cases.py
    exit 0
  fi
  sleep 5
done
echo "the API did not come back within 7 minutes" >&2
exit 1
