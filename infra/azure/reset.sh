#!/usr/bin/env bash
# Put the public sandbox back to its starting state: the seed database (if deploy.sh seed has uploaded one)
# plus a few fresh complaints for visitors to look at. Runs every night from undebit-reset.timer on the VM;
# safe to run by hand there (as root).
set -euo pipefail
cd "$(dirname "$0")"
seed=/opt/undebit-seed/seed.dump

# One reset at a time: the nightly timer, deploy.sh reset and deploy.sh seed can overlap.
exec 9>/run/undebit-reset.lock
flock -w 600 9 || { echo "another reset has held the lock for 10 minutes; not resetting" >&2; exit 1; }

# PostgreSQL may still be starting: after a night with the VM switched off, the timer catches up at boot.
tries=30
until docker compose exec -T postgres pg_isready -q -U undebit -d postgres; do
  tries=$((tries - 1))
  if ((tries == 0)); then
    echo "PostgreSQL was not ready within a minute; the sandbox was not reset" >&2
    exit 1
  fi
  sleep 2
done

docker compose stop api
# From here on the API is started again even if a step fails: Docker does not restart a container that was
# stopped by hand, not even after a reboot, so a failed reset would otherwise leave it down until the next one.
trap 'docker compose start api || echo "could not start the API again" >&2' EXIT
docker compose exec -T postgres psql -q -U undebit -d postgres -v ON_ERROR_STOP=1 \
  -c 'DROP DATABASE IF EXISTS undebit WITH (FORCE)' -c 'CREATE DATABASE undebit'
if [[ -f $seed ]]; then
  docker compose exec -T postgres pg_restore -U undebit -d undebit --no-owner --no-privileges <"$seed"
  # The simulated clock starts just after the seed's last event.
  docker compose exec -T postgres psql -q -U undebit -d undebit -v ON_ERROR_STOP=1 -c \
    "INSERT INTO sim_state (id, now) SELECT 1, coalesce(max(updated_at), now()) + interval '5 minutes' FROM cases
     ON CONFLICT (id) DO UPDATE SET now = excluded.now"
fi
docker compose start api
trap - EXIT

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
