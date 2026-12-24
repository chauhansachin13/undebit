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
#                         the reports and logs written to results/<RUN>/ there. Without models/, both models are trained
#                         here (the risk model from a 3,000-case stress run).
#   RUN                   the name of this round (default: the time it starts). Every round has its own folder, so a job
#                         that failed never shows the report of an earlier one.
#   DUMP                  labels whose evaluation database is uploaded as results/<RUN>/<label>.dump (pg_dump -Fc)
#   PARALLEL              jobs at once (default: the number of CPUs)
#   A job whose settings point UNDEBIT_LLM_BASE_URL at Azure OpenAI signs in with the container's managed identity.
# The script ends with exit code 1 if a job failed, or if its report or its database could not be uploaded.
set -euo pipefail
REPO=${REPO:-https://github.com/chauhansachin13/undebit.git}
REF=${REF:-main}
JOBS=${JOBS:?one job per line: label@ref|undebit arguments}
PARALLEL=${PARALLEL:-$(nproc)}
DUMP=${DUMP:-}
RUN=${RUN:-$(date -u +%Y%m%dT%H%M%SZ)}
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

checkout() { # checkout <ref>: a copy of the repository at that ref in $ROOT/src-<commit>, printed
  local repo=$ROOT/repo.git commit dir
  if [[ ! -d $repo ]]; then
    rm -rf "$repo.part"
    if ! { git clone -q --bare "$REPO" "$repo.part" && mv "$repo.part" "$repo"; }; then return 1; fi
  fi
  # A ref that is not there (a typo, a commit that was not pushed) must not end up as a run of the default branch.
  if ! commit=$(git -C "$repo" rev-parse -q --verify "$1^{commit}"); then
    echo "no branch, tag or commit $1 in $REPO" >&2
    return 1
  fi
  dir=$ROOT/src-${commit:0:12} # named after the commit: feature/x and feature-x are two different refs
  if [[ ! -d $dir ]]; then
    rm -rf "$dir.part"
    if ! { git clone -q "$repo" "$dir.part" && git -C "$dir.part" checkout -q --detach "$commit" &&
      mv "$dir.part" "$dir"; }; then return 1; fi
  fi
  echo "$dir"
}

dump() { # dump <label>: uploads that job's evaluation database
  local db="undebit_eval_${1//-/_}" file=$ROOT/$1.dump
  # shellcheck disable=SC2024  # this shell writes the file, not postgres
  if sudo -u postgres pg_dump -Fc --no-owner --no-privileges -d "$db" >"$file" &&
    blob PUT "results/$RUN/$1.dump" "$file"; then
    echo "dump of $db uploaded"
  else
    echo "$1: the dump of $db failed"
    return 1
  fi
}

# run <label> <dir> <args...>: undebit from that checkout (its code shadows the installed package). The caller tests its
# exit code, which switches `set -e` off in here.
run() {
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
      if ((tries >= 20)); then
        printf '=== BEGIN %s\nnot run: no working sign-in for %s\n=== END %s (1)\n' "$label" "$base" "$label"
        return 1
      fi
      sleep 20
    done
  fi
  (cd "$dir/backend" && env PYTHONPATH="$dir/backend/src" UNDEBIT_LLM_API_KEY="$key" "${settings[@]}" \
    "$VENV/bin/python" -m undebit.cli "$@") >"$log" 2>&1 || rc=$?
  {
    echo "=== BEGIN $label ($(git -C "$dir" log -1 --format=%h) ${settings[*]})"
    grep -v '^{"' "$log" | tail -n 60 # structured app logs are JSON lines; the results are not
    if [[ -f $report.md ]]; then cat "$report.md"; fi
    echo "=== END $label ($rc)"
  } | tee "$ROOT/logs/$label.out"
  if [[ -n ${BLOB_URL:-} ]]; then
    local file failed=0
    for file in "$label.log=$log" "eval-$label.md=$report.md" "eval-$label.json=$report.json"; do
      [[ -f ${file#*=} ]] || continue # a job that failed has no report
      blob PUT "results/$RUN/${file%%=*}" "${file#*=}" || { echo "$label: upload failed: ${file%%=*}"; failed=1; }
    done
    if [[ " $DUMP " == *" $label "* ]]; then
      # An evaluation that found a wrong payout ends with an exit code of 1 too, and its database is the one to look at.
      if [[ -f $report.json ]]; then dump "$label" || failed=1; else echo "$label: no report, so no dump"; fi
    fi
    if ((rc == 0 && failed)); then rc=1; fi
  fi
  return "$rc"
}

run_all() { # every line of JOBS, PARALLEL at a time; fails if one of them did
  local line head args label ref dir count=0 bad
  : >"$ROOT/failed"
  while IFS= read -r line; do
    [[ -z ${line// /} ]] && continue
    count=$((count + 1))
    head=${line%%|*} args=${line#*|}
    label=${head%@*} ref=$REF
    [[ $head == *@* ]] && ref=${head#*@}
    if ! dir=$(checkout "$ref"); then
      printf '=== BEGIN %s\nnot run: no code at %s\n=== END %s (1)\n' "$label" "$ref" "$label"
      echo "$label" >>"$ROOT/failed"
      continue
    fi
    while (($(jobs -rp | wc -l) >= PARALLEL)); do sleep 0.5; done
    # shellcheck disable=SC2086  # the arguments are meant to split
    run "$label" "$dir" $args || echo "$label" >>"$ROOT/failed" &
  done <<<"$JOBS"
  wait
  bad=$(($(wc -l <"$ROOT/failed")))
  echo "=== ALL DONE ($(date -u +%H:%M:%SZ), $count job(s), $bad failed)"
  ((bad == 0))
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
echo "=== setup done ($(date -u +%H:%M:%SZ))${BLOB_URL:+, uploading to results/$RUN/}"
run_all
