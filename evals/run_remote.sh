#!/usr/bin/env bash
# Runs Undebit's evaluations on a fresh Ubuntu 24.04 machine (a temporary Azure container, a VM, a Colab terminal):
# PostgreSQL, the pinned library versions, the code at one or more git refs, then the jobs, a few at a time.
#
#   JOBS lines are "label@ref|[SETTING=value ...] undebit arguments" (ref is optional, default REF; settings are
#   environment variables for that job, e.g. UNDEBIT_AUTONOMY_PRIOR_B=1). Example:
#     REF=main JOBS='reference|eval --cases 6000 --chaos 0.03 --use-risk --seed 42 --provider scripted --label reference' \
#       bash run_remote.sh
#   An `eval` job gives its own label as --label too: its report is looked for under that name. One that ends with 0
#   and leaves no report counts as failed, and its END line shows 1.
#
# Each job's output is printed between "=== BEGIN label" and "=== END label (exit code)" lines, so a container log is
# enough to read the results. The BEGIN line shows the job's settings. A setting whose name contains KEY, TOKEN, SECRET,
# PASSWORD, PASSWD, SAS or WEBHOOK is shown as NAME=***, and an address is shown without the user name and the token
# or password in it. Any other value is shown as it is. A NAME=value that does not stand before the command is no
# setting: undebit would print it whole, so that job is not run. Optional:
#   BLOB_URL + BLOB_SAS   an Azure Blob container and a short-lived SAS token that may read, list and write: trained
#                         models are read from models/ and the reports and logs written to results/<RUN>/ there. Without
#                         models/, both models are trained here (the risk model from a 3,000-case stress run). If
#                         models/ cannot be listed or read, the script stops before any job: it does not train another
#                         model in their place.
#   RUN                   the name of this round (default: the time it starts). Every round has its own folder, so a job
#                         that failed never shows the report of an earlier one.
#   DUMP                  labels of jobs whose evaluation database is uploaded as results/<RUN>/<label>.dump (pg_dump
#                         -Fc). It needs BLOB_URL, and each label must be that of a line in JOBS: if not, the script
#                         stops before it sets anything up. A dump that was asked for and not made fails its job.
#   PARALLEL              jobs at once (default: the number of CPUs)
#   A job whose settings point UNDEBIT_LLM_BASE_URL at Azure OpenAI signs in with the container's managed identity.
# Every round clones REPO anew, so a second round on the same machine runs what was pushed since the first. A ref that
# is not in REPO is an error and never a run of the default branch.
# The script ends with exit code 1 if a job failed or left no report, or if a report, a log or a database that was asked
# for was not uploaded.
set -euo pipefail
REPO=${REPO:-https://github.com/chauhansachin13/undebit.git}
REF=${REF:-main}
JOBS=${JOBS:?one job per line: label@ref|undebit arguments}
PARALLEL=${PARALLEL:-$(nproc)}
DUMP=$(tr -s '[:space:]' ' ' <<<"${DUMP:-}") # one space between the labels, which is how run looks for one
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

# no_login <text>: the text as a log may show it. Every address in it loses the user name and the token or password
# that it can carry between "://" and "@". The second rule is for a password with a "/" in it, which the first one
# does not cross.
no_login() {
  printf '%s\n' "$1" | sed -E -e 's#://[^/]*@#://#g' -e 's#://[^:/@[:space:]]*:[^@[:space:]]*@#://#g'
}

# shown <SETTING=value ...>: a job's settings as a log may show them. A setting whose name looks like a secret keeps
# only its name.
shown() {
  local setting out=""
  for setting in "$@"; do
    case ${setting%%=*} in
      *KEY* | *TOKEN* | *SECRET* | *PASSWORD* | *PASSWD* | *SAS* | *WEBHOOK*) setting="${setting%%=*}=***" ;;
      *) setting=$(no_login "$setting") ;;
    esac
    out+=" $setting"
  done
  echo "${out# }"
}

checkout() { # checkout <ref>: a copy of the repository at that ref in $ROOT/src-<commit>, printed
  local repo=$ROOT/repo.git commit dir
  if [[ ! -d $repo ]]; then
    rm -rf "$repo.part"
    if ! { git clone -q --bare "$REPO" "$repo.part" && mv "$repo.part" "$repo"; }; then return 1; fi
  fi
  # A ref that is not there (a typo, a commit that was not pushed) must not end up as a run of the default branch.
  if ! commit=$(git -C "$repo" rev-parse -q --verify "$1^{commit}"); then
    echo "no branch, tag or commit $1 in $(no_login "$REPO")" >&2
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
  # A NAME=value that comes after the settings is no setting. It would go to undebit as an argument, and its argument
  # parser prints what it does not know, value and all, into the log. Such a job is not started; its name is all
  # that is shown.
  local arg
  for arg in "$@"; do
    if [[ $arg =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
      printf '=== BEGIN %s\nnot run: %s= stands where an argument is expected (settings come first, in capitals)\n' \
        "$label" "${arg%%=*}"
      printf '=== END %s (1)\n' "$label"
      return 1
    fi
  done
  # ${settings[*]-} here and ${settings[@]+...} below: before bash 4.4 an empty array is an error under `set -u`, and
  # the tests run on such a bash.
  local key=${UNDEBIT_LLM_API_KEY:-}
  if [[ " ${settings[*]-} " == *".openai.azure.com"* && -z $key ]]; then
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
        printf '=== BEGIN %s\nnot run: no working sign-in for %s\n=== END %s (1)\n' "$label" "$(no_login "$base")" \
          "$label"
        return 1
      fi
      sleep 20
    done
  fi
  (cd "$dir/backend" && env PYTHONPATH="$dir/backend/src" UNDEBIT_LLM_API_KEY="$key" \
    ${settings[@]+"${settings[@]}"} "$VENV/bin/python" -m undebit.cli "$@") >"$log" 2>&1 || rc=$?
  # `undebit eval` names its report after its own --label. With another label there than the job's, or with none, it
  # ends with 0 and this job has nothing to show or to upload.
  local missing=""
  if ((rc == 0)) && [[ ${1:-} == eval ]] && ! [[ -f $report.md && -f $report.json ]]; then
    missing="$label: ended with 0 but left no report eval-$label: its --label must be $label too"
    rc=1
  fi
  {
    echo "=== BEGIN $label ($(git -C "$dir" log -1 --format=%h) $(shown ${settings[@]+"${settings[@]}"}))"
    grep -v '^{"' "$log" | tail -n 60 # structured app logs are JSON lines; the results are not
    if [[ -f $report.md ]]; then cat "$report.md"; fi
    if [[ -n $missing ]]; then echo "$missing"; fi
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
      if [[ -f $report.json ]]; then
        dump "$label" || failed=1
      else
        echo "$label: no report, so no dump"
        failed=1 # it was asked for
      fi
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

# check_dump: a dump that cannot be made is refused before anything runs. Found missing at the end, the database may be
# gone with the machine. A dump is uploaded, so it needs the storage, and it is the database of one of the jobs.
check_dump() {
  local line head label labels=$'\n'
  while IFS= read -r line; do
    head=${line%%|*}
    labels+=${head%@*}$'\n'
  done <<<"$JOBS"
  for label in $DUMP; do
    if [[ -z ${BLOB_URL:-} ]]; then
      echo "DUMP needs BLOB_URL and BLOB_SAS: a dump is uploaded, it is not kept on this machine" >&2
      return 1
    fi
    if [[ $labels != *$'\n'"$label"$'\n'* ]]; then
      echo "DUMP names $label, which is not the label of a line in JOBS" >&2
      return 1
    fi
  done
}

if ! check_dump; then exit 1; fi
if [[ -n ${FUNCTIONS_ONLY:-} ]]; then return 0; fi # sourced by evals/test_run_remote.py

echo "=== setup ($(date -u +%H:%M:%SZ), $(nproc) CPUs, $(free -g | awk '/Mem:/ {print $2}') GB)"
apt-get update -qq >/dev/null
apt-get install -y -qq git python3-venv postgresql sudo curl ca-certificates >/dev/null
service postgresql start >/dev/null
sudo -u postgres psql -qc "ALTER USER postgres PASSWORD 'postgres'"
mkdir -p "$ROOT/logs" "$UNDEBIT_MODEL_DIR"
# Every round clones REPO anew. A second round on the same machine must see what was pushed since the first: with the
# old copy, REF=main would be the old main, and a new commit would not be found.
rm -rf "$ROOT/repo.git"
main=$(checkout "$REF")
python3 -m venv "$VENV"
"$VENV/bin/pip" -q install -U pip
"$VENV/bin/pip" -q install -c "$main/backend/constraints.txt" -e "$main/backend[dev]"
"$VENV/bin/python" -c "import sys, sklearn; print('python', sys.version.split()[0], 'scikit-learn', sklearn.__version__)"
if [[ -n ${BLOB_URL:-} ]]; then
  # The list is read before it is used. A list that could not be read (a SAS token without the right to list, say) ends
  # the round: going on would train a risk model here and evaluate with another one than the storage has.
  if ! list=$(curl -fsS "$BLOB_URL?restype=container&comp=list&prefix=models/&$BLOB_SAS"); then
    echo "models/ in the storage could not be listed: nothing was run" >&2
    exit 1
  fi
  # `|| true`: a list without models is no failure, grep just finds no name in it.
  names=$(printf '%s\n' "$list" | grep -o '<Name>[^<]*</Name>' | sed 's/<[^>]*>//g' || true)
  for name in $names; do
    if ! blob GET "$name" "$UNDEBIT_MODEL_DIR/$(basename "$name")"; then
      echo "$name could not be read from the storage: nothing was run" >&2
      exit 1
    fi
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
