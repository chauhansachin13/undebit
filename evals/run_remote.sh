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
REPO=${REPO:-https://github.com/chauhansachin13/undebit.git}
REF=${REF:-main}
JOBS=${JOBS:?one job per line: label@ref|undebit arguments}
PARALLEL=${PARALLEL:-$(nproc)}
DUMP=${DUMP:-}
ROOT=${ROOT:-/opt/undebit}
VENV=${VENV:-/opt/venv}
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
  local dir="$ROOT/src-${1//\//-}" commit
  if [[ ! -d $dir ]]; then
    rm -rf "$dir.part"
    git clone -q "$REPO" "$dir.part" || return 1
    # A ref that is not there (a typo, a commit that was not pushed) must not end up as a run of the default branch.
    if ! commit=$(git -C "$dir.part" rev-parse -q --verify "origin/$1^{commit}" ||
      git -C "$dir.part" rev-parse -q --verify "$1^{commit}"); then
      echo "no branch, tag or commit $1 in $REPO" >&2
      return 1
    fi
    git -C "$dir.part" checkout -q --detach "$commit" || return 1
    mv "$dir.part" "$dir"
  fi
  echo "$dir"
}

run() { # run <label> <dir> <args...>: undebit from that checkout (its code shadows the installed package)
  local label=$1 dir=$2
  shift 2
  local log=$ROOT/logs/$label.log report=$dir/reports/eval-$label rc=0 settings=()
  rm -f "$report.md" "$report.json" # the repository can have a report of that name, which is not this job's
  while [[ $# -gt 0 && $1 =~ ^[A-Z][A-Z0-9_]*= ]]; do
    settings+=("$1")
    shift
  done
  local key=${UNDEBIT_LLM_API_KEY:-}
  if [[ " ${settings[*]} " == *".openai.azure.com"* && -z $key ]]; then
    # An Azure container signs in with its managed identity (allowed to call this Azure OpenAI resource only), so no
    # key exists to be stored. A new role assignment can take a few minutes to work, so a tiny call is tried first.
    local base model tries=0
    base=$(printf '%s\n' "${settings[@]}" | sed -n 's/^UNDEBIT_LLM_BASE_URL=//p')
    model=$(printf '%s\n' "${settings[@]}" | sed -n 's/^UNDEBIT_LLM_MODEL=//p')
    until key=$(curl -fsS -m 10 -H Metadata:true "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fcognitiveservices.azure.com" |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])') &&
      curl -fsS -m 60 -o /dev/null "${base%/}/chat/completions" -H "Authorization: Bearer $key" \
        -H 'Content-Type: application/json' \
        -d "{\"model\":\"$model\",\"messages\":[{\"role\":\"user\",\"content\":\"ok\"}],\"max_completion_tokens\":16}"; do
      tries=$((tries + 1))
      if ((tries >= 20)); then echo "$label: no working sign-in for $base; not running it"; return 1; fi
      sleep 20
    done
  fi
  (cd "$dir/backend" && env PYTHONPATH="$dir/backend/src" UNDEBIT_LLM_API_KEY="$key" "${settings[@]}" \
    "$VENV/bin/python" -m undebit.cli "$@") >"$log" 2>&1 || rc=$?
  {
    echo "=== BEGIN $label ($(git -C "$dir" log -1 --format=%h) ${settings[*]})"
    { grep -v '^{"' "$log" || true; } | tail -n 60 # structured app logs are JSON lines; the results are not
    if [[ -f $report.md ]]; then cat "$report.md"; fi
    echo "=== END $label ($rc)"
  } | tee "$ROOT/logs/$label.out"
  if [[ -n ${BLOB_URL:-} ]]; then
    blob PUT "results/$label.log" "$log" || echo "upload failed: $label.log"
    for kind in md json; do
      if [[ -f $report.$kind ]]; then blob PUT "results/eval-$label.$kind" "$report.$kind" || true; fi
    done
    if [[ $rc == 0 && " $DUMP " == *" $label "* ]]; then
      local db="undebit_eval_${label//-/_}"
      sudo -u postgres pg_dump -Fc --no-owner --no-privileges -d "$db" -f "/tmp/$label.dump" &&
        blob PUT "results/$label.dump" "/tmp/$label.dump" && echo "dump of $db uploaded"
    fi
  fi
  return "$rc"
}

if [[ -n ${FUNCTIONS_ONLY:-} ]]; then return 0; fi # sourced by evals/test_run_remote.py

echo "=== setup ($(date -u +%H:%M:%SZ), $(nproc) CPUs, $(free -g | awk '/Mem:/ {print $2}') GB)"
apt-get update -qq >/dev/null
apt-get install -y -qq git python3-venv postgresql sudo curl ca-certificates >/dev/null
service postgresql start >/dev/null
sudo -u postgres psql -qc "ALTER USER postgres PASSWORD 'postgres'"
mkdir -p "$ROOT/logs" "$UNDEBIT_MODEL_DIR"
main=$(checkout "$REF")
python3 -m venv "$VENV"
"$VENV/bin/pip" -q install -U pip
"$VENV/bin/pip" -q install -c "$main/backend/constraints.txt" -e "$main/backend[dev]"
"$VENV/bin/python" -c "import sys, sklearn; print('python', sys.version.split()[0], 'scikit-learn', sklearn.__version__)"
if [[ -n ${BLOB_URL:-} ]]; then
  for name in $(curl -fsS "$BLOB_URL?restype=container&comp=list&prefix=models/&$BLOB_SAS" | grep -o '<Name>[^<]*</Name>' | sed 's/<[^>]*>//g'); do
    blob GET "$name" "$UNDEBIT_MODEL_DIR/$(basename "$name")"
  done
fi
ls "$UNDEBIT_MODEL_DIR"
if ! ls "$UNDEBIT_MODEL_DIR"/risk-*.joblib >/dev/null 2>&1; then
  # Seed 7, as for the published risk model: with the default seed (42) it would train on the evaluation's own cases.
  echo "no risk model given: training one from a 3,000-case stress run"
  # The stand-in, whatever keys the environment has: training makes 3,000 cases' worth of model calls.
  run risk-train "$main" eval --cases 3000 --chaos 0.5 --seed 7 --provider scripted --label risk-train --train-risk || true
fi
echo "=== setup done ($(date -u +%H:%M:%SZ))"

failed=0 pids=()
while IFS= read -r line; do
  [[ -z ${line// /} ]] && continue
  head=${line%%|*} args=${line#*|}
  label=${head%@*} ref=$REF
  [[ $head == *@* ]] && ref=${head#*@}
  if ! dir=$(checkout "$ref"); then
    printf '=== BEGIN %s\nnot run: no code at %s\n=== END %s (1)\n' "$label" "$ref" "$label"
    failed=$((failed + 1))
    continue
  fi
  while (($(jobs -rp | wc -l) >= PARALLEL)); do wait -n || failed=$((failed + 1)); done
  # shellcheck disable=SC2086  # the arguments are meant to split
  run "$label" "$dir" $args &
  pids+=($!)
done <<<"$JOBS"
while (($(jobs -rp | wc -l) > 0)); do wait -n || failed=$((failed + 1)); done
echo "=== ALL DONE ($(date -u +%H:%M:%SZ), ${#pids[@]} job(s), $failed failed)"
exit "$((failed > 0))"
