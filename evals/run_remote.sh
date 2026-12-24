#!/usr/bin/env bash
# Runs Undebit's evaluations on a fresh Ubuntu 24.04 machine (a temporary Azure container, a VM, a Colab terminal):
# PostgreSQL, the pinned library versions, the code at one or more git refs, then the jobs, a few at a time.
#
#   JOBS lines are "label@ref|[SETTING=value ...] undebit arguments" (ref is optional, default REF; settings are
#   environment variables for that job, e.g. UNDEBIT_AUTONOMY_PRIOR_B=1). Example:
#     REF=main JOBS='reference|eval --cases 6000 --chaos 0.03 --use-risk --seed 42 --provider scripted --label reference' \
#       bash run_remote.sh
#
# Each job's output is printed between "=== BEGIN label" and "=== END label (exit code)" lines, so a container log is
# enough to read the results. Optional:
#   BLOB_URL + BLOB_SAS   an Azure Blob container and a short-lived SAS token: trained models are read from models/ and
#                         the reports and logs written to results/ there. Without models/, both models are trained here
#                         (the risk model from a 3,000-case stress run).
#   DUMP                  labels whose evaluation database is uploaded as results/<label>.dump (pg_dump -Fc)
#   PARALLEL              jobs at once (default: the number of CPUs)
#   A job whose settings point UNDEBIT_LLM_BASE_URL at Azure OpenAI signs in with the container's managed identity.
set -euo pipefail
REPO=https://github.com/chauhansachin13/undebit.git
REF=${REF:-main}
JOBS=${JOBS:?one job per line: label@ref|undebit arguments}
PARALLEL=${PARALLEL:-$(nproc)}
DUMP=${DUMP:-}
ROOT=/opt/undebit
export UNDEBIT_REDIS_URL="" UNDEBIT_MODEL_DIR=$ROOT/models
export UNDEBIT_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres
export DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

blob() { # blob <PUT|GET> <name> <file>
  if [[ $1 == PUT ]]; then
    curl -fsS -X PUT -H 'x-ms-blob-type: BlockBlob' -T "$3" "$BLOB_URL/$2?$BLOB_SAS" -o /dev/null
  else
    curl -fsS "$BLOB_URL/$2?$BLOB_SAS" -o "$3"
  fi
}

checkout() { # checkout <ref>: a copy of the repository at that ref in $ROOT/src-<ref>, printed
  local dir="$ROOT/src-${1//\//-}"
  if [[ ! -d $dir ]]; then
    git clone -q "$REPO" "$dir"
    git -C "$dir" checkout -q "$1" 2>/dev/null || git -C "$dir" checkout -q "origin/$1"
  fi
  echo "$dir"
}

run() { # run <label> <dir> <args...>: undebit from that checkout (its code shadows the installed package)
  local label=$1 dir=$2
  shift 2
  local log=$ROOT/logs/$label.log rc=0 settings=()
  while [[ $# -gt 0 && $1 =~ ^[A-Z][A-Z0-9_]*= ]]; do
    settings+=("$1")
    shift
  done
  local key=${UNDEBIT_LLM_API_KEY:-}
  if [[ " ${settings[*]} " == *".openai.azure.com"* && -n ${IDENTITY_ENDPOINT:-} ]]; then
    # An Azure container with a managed identity allowed to call this Azure OpenAI resource: no key to store.
    key=$(curl -fsS -H "X-IDENTITY-HEADER: $IDENTITY_HEADER" \
      "$IDENTITY_ENDPOINT?resource=https://cognitiveservices.azure.com&api-version=2019-08-01" |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
  fi
  (cd "$dir/backend" && env PYTHONPATH="$dir/backend/src" UNDEBIT_LLM_API_KEY="$key" "${settings[@]}" \
    /opt/venv/bin/python -m undebit.cli "$@") >"$log" 2>&1 || rc=$?
  {
    echo "=== BEGIN $label ($(git -C "$dir" log -1 --format=%h) ${settings[*]})"
    grep -v '^{"' "$log" | tail -n 60 # structured app logs are JSON lines; the results are not
    if [[ -f $dir/reports/eval-$label.md ]]; then cat "$dir/reports/eval-$label.md"; fi
    echo "=== END $label ($rc)"
  } | tee "$ROOT/logs/$label.out"
  if [[ -n ${BLOB_URL:-} ]]; then
    blob PUT "results/$label.log" "$log" || echo "upload failed: $label.log"
    if [[ -f $dir/reports/eval-$label.md ]]; then blob PUT "results/eval-$label.md" "$dir/reports/eval-$label.md" || true; fi
    if [[ -f $dir/reports/eval-$label.json ]]; then blob PUT "results/eval-$label.json" "$dir/reports/eval-$label.json" || true; fi
    if [[ " $DUMP " == *" $label "* ]]; then
      local db="undebit_eval_${label//-/_}"
      sudo -u postgres pg_dump -Fc --no-owner --no-privileges -d "$db" -f "/tmp/$label.dump" &&
        blob PUT "results/$label.dump" "/tmp/$label.dump" && echo "dump of $db uploaded"
    fi
  fi
  return "$rc"
}

echo "=== setup ($(date -u +%H:%M:%SZ), $(nproc) CPUs, $(free -g | awk '/Mem:/ {print $2}') GB)"
apt-get update -qq >/dev/null
apt-get install -y -qq git python3-venv postgresql sudo curl ca-certificates >/dev/null
service postgresql start >/dev/null
sudo -u postgres psql -qc "ALTER USER postgres PASSWORD 'postgres'"
mkdir -p $ROOT/logs $UNDEBIT_MODEL_DIR
main=$(checkout "$REF")
python3 -m venv /opt/venv
/opt/venv/bin/pip -q install -U pip
/opt/venv/bin/pip -q install -c "$main/backend/constraints.txt" -e "$main/backend[dev]"
/opt/venv/bin/python -c "import sys, sklearn; print('python', sys.version.split()[0], 'scikit-learn', sklearn.__version__)"
if [[ -n ${BLOB_URL:-} ]]; then
  for name in $(curl -fsS "$BLOB_URL?restype=container&comp=list&prefix=models/&$BLOB_SAS" | grep -o '<Name>[^<]*</Name>' | sed 's/<[^>]*>//g'); do
    blob GET "$name" "$UNDEBIT_MODEL_DIR/$(basename "$name")"
  done
fi
ls "$UNDEBIT_MODEL_DIR"
if ! ls "$UNDEBIT_MODEL_DIR"/risk-*.joblib >/dev/null 2>&1; then
  echo "no risk model given: training one from a 3,000-case stress run"
  run risk-train "$main" eval --cases 3000 --chaos 0.5 --label risk-train --train-risk || true
fi
echo "=== setup done ($(date -u +%H:%M:%SZ))"

failed=0 pids=()
while IFS= read -r line; do
  [[ -z ${line// /} ]] && continue
  head=${line%%|*} args=${line#*|}
  label=${head%@*} ref=$REF
  [[ $head == *@* ]] && ref=${head#*@}
  dir=$(checkout "$ref")
  while (($(jobs -rp | wc -l) >= PARALLEL)); do wait -n || failed=$((failed + 1)); done
  # shellcheck disable=SC2086  # the arguments are meant to split
  run "$label" "$dir" $args &
  pids+=($!)
done <<<"$JOBS"
while (($(jobs -rp | wc -l) > 0)); do wait -n || failed=$((failed + 1)); done
echo "=== ALL DONE ($(date -u +%H:%M:%SZ), ${#pids[@]} job(s), $failed failed)"
exit "$((failed > 0))"
