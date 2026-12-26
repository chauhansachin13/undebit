"""Tests for run_remote.sh: its functions, and the whole script as on a fresh machine, with a small local repository
and stand-ins for undebit, for the storage and for what the script installs. Standard library only:

    python3 evals/test_run_remote.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "run_remote.sh"
# Stands in for `python -m undebit.cli <command> ...`. An `eval` writes the report of its --label ("local" without one,
# as in undebit), or fails as that label says. Any other command writes no report. It plays the risk model too:
# --train-risk leaves one, and --use-risk needs one and names it in the report.
PYTHON = """#!/usr/bin/env bash
if [[ $1 == -c ]]; then echo "python 3.12 scikit-learn 1.7"; exit 0; fi # the versions that the setup prints
command=$3 label=local train="" risk=""
if [[ $command == *=* ]]; then echo "undebit: error: argument cmd: invalid choice: '$command'"; exit 2; fi
shift 3
while [[ $# -gt 0 ]]; do
  case $1 in
    --label) label=$2 ;;
    --train-risk) train=1 ;;
    --use-risk) risk=1 ;;
    [A-Za-z_]*=*) echo "undebit: error: unrecognized arguments: $1"; exit 2 ;; # as argparse does: value and all
  esac
  shift
done
echo '{"event": "app log"}'
case $label in
  killed) exit 137 ;;
  broken) echo "Traceback: no such option"; exit 2 ;;
esac
if [[ $command != eval ]]; then echo "a table, no report"; exit 0; fi
model=$(ls "$UNDEBIT_MODEL_DIR"/risk-*.joblib 2>/dev/null | tail -n 1)
if [[ -n $risk && -z $model ]]; then echo "--use-risk: no risk model"; exit 2; fi
{
  echo "new report, code: $(cat code.txt)"
  if [[ -n $risk ]]; then echo "risk model: $(cat "$model")"; fi
  if [[ -n ${UNDEBIT_LLM_API_KEY:-} ]]; then echo "a key of ${#UNDEBIT_LLM_API_KEY} characters"; fi
} >"../reports/eval-$label.md"
echo '{}' >"../reports/eval-$label.json"
if [[ -n $train ]]; then echo "trained here" >"$UNDEBIT_MODEL_DIR/risk-2.joblib"; fi
if [[ $label == wrong-payout ]]; then exit 1; fi # as `undebit eval` does after writing the report
"""
# Stand-ins for the storage (REFUSE: a name it does not take) and for PostgreSQL's dump command (NO_DISK: it fails).
# sudo runs another stand-in and never a real program.
STUBS = """
blob() { if [[ $2 == "${REFUSE:-}" ]]; then return 22; fi; echo "UPLOAD $2: $(head -n 1 "$3")"; }
sudo() { shift 2; if declare -F "$1" >/dev/null; then "$@"; else echo "no stand-in for $1" >&2; return 1; fi; }
pg_dump() { if [[ -n ${NO_DISK:-} ]]; then return 1; fi; echo "dump: $*"; }
"""
# Stand-ins for what the whole script calls on a fresh machine. curl is the storage: a folder (STORE) that wants the SAS
# token at the end of every address and refuses to list, to hand out or to take a file (FORBID), as Azure does for a
# token without that right. The script's own blob() is used with it.
MACHINE = """
nproc() { echo 2; }
free() { echo "Mem: 8 1 7"; }
apt-get() { :; }
service() { :; }
psql() { :; }
python3() { :; } # python3 -m venv: the stand-in for undebit is in $VENV already
curl() {
  local url="" file="" out=/dev/stdout what=get name
  while [[ $# -gt 0 ]]; do
    case $1 in
      -X | -H) shift ;;
      -T) file=$2; shift ;;
      -o) out=$2; shift ;;
      -*) ;;
      *) url=$1 ;;
    esac
    shift
  done
  if [[ -n $file ]]; then what=put; elif [[ $url == *"comp=list"* ]]; then what=list; fi
  if [[ $url != "$BLOB_URL"*"$BLOB_SAS" || " ${FORBID:-} " == *" $what "* ]]; then
    echo "curl: (22) The requested URL returned error: 403" >&2
    return 22
  fi
  name=${url#"$BLOB_URL"/} name=${name%%[?]*}
  case $what in
    put) mkdir -p "$STORE/$(dirname "$name")" && cp "$file" "$STORE/$name" ;;
    get) cat "$STORE/$name" >"$out" ;;
    list) # one line, as Azure answers
      printf '<?xml version="1.0" encoding="utf-8"?><EnumerationResults ContainerName="runs"><Blobs>'
      for name in "$STORE"/models/*; do
        if [[ -f $name ]]; then printf '<Blob><Name>models/%s</Name><Properties /></Blob>' "$(basename "$name")"; fi
      done
      printf '</Blobs><NextMarker /></EnumerationResults>'
      ;;
  esac
}
"""
SAS = "sv=2026&sig=made-up-signature"
# A round as it is really given to the script: a job without settings, one with a setting, two that need the risk model.
LARGE = "eval --cases 6000 --chaos 0.03 --use-risk --seed 42 --provider scripted"
ROUND = f"""\
final|{LARGE} --label final
stress|eval --cases 3000 --chaos 0.5 --seed 7 --provider scripted --label stress
trust-uniform|UNDEBIT_AUTONOMY_PRIOR_B=1 {LARGE} --label trust-uniform
"""
# What the script and the stand-ins read from the environment. The caller's own values of these are left out.
OURS = {"REPO", "REF", "JOBS", "PARALLEL", "DUMP", "RUN", "ROOT", "VENV", "BLOB_URL", "BLOB_SAS", "FUNCTIONS_ONLY"}
OURS |= {"UNDEBIT_LLM_API_KEY", "REFUSE", "NO_DISK", "FORBID", "STORE"}


class RunRemote(unittest.TestCase):
    def setUp(self) -> None:
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.root = Path(box.name)
        origin = self.root / "origin"
        (origin / "backend").mkdir(parents=True)
        (origin / "reports").mkdir()
        (origin / "backend/code.txt").write_text("main")
        for label in ("final", "broken"):
            (origin / f"reports/eval-{label}.md").write_text("the committed report")
        self.git("init", "-q", "-b", "main", at=origin)
        self.commit(origin)
        self.git("checkout", "-q", "-b", "feature/x", at=origin)
        (origin / "backend/code.txt").write_text("feature")
        self.commit(origin)
        self.git("checkout", "-q", "main", at=origin)
        python = self.root / "venv/bin/python"
        python.parent.mkdir(parents=True)
        for program, text in ((python, PYTHON), (python.with_name("pip"), "#!/usr/bin/env bash\n")):
            program.write_text(text)
            program.chmod(0o755)

    def git(self, *args: str, at: Path) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", *who, *args], cwd=at, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, at: Path) -> None:
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "-m", "x", at=at)

    def bash(self, commands: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Run commands with the script's functions; blob() prints what it would upload."""
        settings = {
            "FUNCTIONS_ONLY": "1",
            "JOBS": "-",
            "PARALLEL": "1",
            "REPO": str(self.root / "origin"),
            "ROOT": str(self.root / "work"),
            "VENV": str(self.root / "venv"),
            "BLOB_URL": "https://example.invalid",
            "RUN": "round-2",
        }
        text = f'source "{SCRIPT}"\nmkdir -p "$ROOT/logs"\n{STUBS}\n{commands}'
        return self.shell(text, {**settings, **env})

    def script(self, jobs: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Run the whole script as on a fresh machine; the folder storage/ stands in for the blob container."""
        settings = {
            "JOBS": jobs,
            "PARALLEL": "1",
            "REPO": str(self.root / "origin"),
            "ROOT": str(self.root / "work"),
            "VENV": str(self.root / "venv"),
            "BLOB_URL": "https://example.invalid/runs",
            "BLOB_SAS": SAS,
            "STORE": str(self.root / "storage"),
            "RUN": "round-2",
        }
        return self.shell(f'{STUBS}\n{MACHINE}\nsource "{SCRIPT}"', {**settings, **env})

    def shell(self, text: str, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {name: value for name, value in os.environ.items() if name not in OURS}
        # check=False: the tests look at the exit code themselves.
        return subprocess.run(
            ["bash", "-c", text], check=False, env={**env, **settings}, capture_output=True, text=True
        )

    def store(self, name: str, text: str) -> None:
        """Put a file into the storage."""
        path = self.root / "storage" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def stored(self, name: str) -> str:
        return (self.root / "storage" / name).read_text()

    def jobs(self, *heads: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Run jobs ("label" or "label@ref") the way the script does."""
        lines = [f"{head}|A=1 eval --label {head.split('@')[0]}" for head in heads]
        return self.bash("run_all", JOBS="\n".join(lines), **env)

    def written(self, got: subprocess.CompletedProcess[str]) -> str:
        """All that a reader of the logs gets: what was printed, the files in logs/ and what was uploaded."""
        folders = (self.root / "work/logs", self.root / "storage/results")
        files = sorted(path for folder in folders for path in folder.rglob("*") if path.is_file())
        return got.stdout + got.stderr + "".join(path.read_text() for path in files)

    def test_a_branch_a_commit_and_a_ref_that_is_not_there(self) -> None:
        sha = self.git("rev-parse", "feature/x", at=self.root / "origin")
        for ref, code in (("main", "main"), ("feature/x", "feature"), (sha, "feature"), (sha[:7], "feature")):
            got = self.bash(f'dir=$(checkout "{ref}"); cat "$dir/backend/code.txt"')
            self.assertEqual((got.returncode, got.stdout), (0, code), got.stderr)
        for ref in ("feature/y", "0000000", "reports"):  # the last is a folder, which git checkout would take
            got = self.bash(f'dir=$(checkout "{ref}"); echo "went on with $dir"')
            self.assertNotEqual(got.returncode, 0)
            self.assertIn(f"no branch, tag or commit {ref}", got.stderr)
            self.assertEqual(got.stdout, "")

    def test_two_refs_that_differ_only_in_a_slash_are_two_refs(self) -> None:
        got = self.jobs("one@feature/x", "two@feature-x")
        self.assertIn("UPLOAD results/round-2/eval-one.md: new report, code: feature\n", got.stdout)
        self.assertIn("not run: no code at feature-x\n=== END two (1)", got.stdout)
        self.assertNotIn("eval-two", got.stdout)
        self.assertEqual(got.returncode, 1)
        self.git("branch", "feature-x", "main", at=self.root / "origin")
        shutil.rmtree(self.root / "work")
        got = self.jobs("one@feature/x", "two@feature-x")
        self.assertIn("eval-one.md: new report, code: feature\n", got.stdout)
        self.assertIn("eval-two.md: new report, code: main\n", got.stdout)
        self.assertEqual(got.returncode, 0)

    def test_a_job_shows_and_uploads_its_own_report_in_the_folder_of_its_round(self) -> None:
        got = self.jobs("final")
        self.assertIn("new report", got.stdout.split("UPLOAD")[0])
        self.assertIn("UPLOAD results/round-2/eval-final.md: new report", got.stdout)
        self.assertIn("UPLOAD results/round-2/eval-final.json: {}", got.stdout)
        self.assertNotIn("the committed report", got.stdout)
        self.assertNotIn("app log", got.stdout.split("UPLOAD")[0])
        self.assertIn("1 job(s), 0 failed", got.stdout)
        self.assertEqual(got.returncode, 0)

    def test_a_failed_job_does_not_pass_off_the_committed_report_as_its_own(self) -> None:
        got = self.jobs("broken")
        self.assertIn("Traceback: no such option", got.stdout)
        self.assertIn("=== END broken (2)", got.stdout)
        self.assertNotIn("the committed report", got.stdout)
        self.assertNotIn("eval-broken.md", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_a_job_that_was_killed_before_it_printed_anything_still_ends(self) -> None:
        got = self.jobs("killed")
        self.assertIn("=== END killed (137)", got.stdout)
        self.assertIn("UPLOAD results/round-2/killed.log", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_every_line_is_counted_and_every_failure_too(self) -> None:
        for parallel in ("1", "3"):
            got = self.jobs("broken", "final@fix/typo", "final", "killed", PARALLEL=parallel)
            self.assertIn("4 job(s), 3 failed", got.stdout)
            self.assertEqual(got.returncode, 1)

    def test_a_report_that_could_not_be_uploaded_is_a_failure(self) -> None:
        got = self.jobs("final", REFUSE="results/round-2/eval-final.md")
        self.assertIn("final: upload failed: eval-final.md", got.stdout)
        self.assertIn("1 job(s), 1 failed", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_the_database_that_was_asked_for_is_uploaded_or_its_absence_is_a_failure(self) -> None:
        got = self.jobs("final", "vb-on", DUMP="final")
        self.assertIn(
            "UPLOAD results/round-2/final.dump: dump: -Fc --no-owner --no-privileges -d undebit_eval_final", got.stdout
        )
        self.assertNotIn("vb-on.dump", got.stdout)
        self.assertEqual(got.returncode, 0)
        for env in ({"NO_DISK": "1"}, {"REFUSE": "results/round-2/final.dump"}):
            got = self.jobs("final", DUMP="final", **env)
            self.assertIn("final: the dump of undebit_eval_final failed", got.stdout)
            self.assertIn("1 job(s), 1 failed", got.stdout)
            self.assertEqual(got.returncode, 1)

    def test_a_run_that_found_a_wrong_payout_still_gives_its_database(self) -> None:
        got = self.jobs("wrong-payout", "broken", DUMP="wrong-payout broken")
        self.assertIn("=== END wrong-payout (1)", got.stdout)
        self.assertIn("UPLOAD results/round-2/wrong-payout.dump: dump: ", got.stdout)
        self.assertIn("broken: no report, so no dump", got.stdout)
        self.assertIn("2 job(s), 2 failed", got.stdout)

    def test_an_evaluation_that_ended_with_0_and_left_no_report_is_a_failure(self) -> None:
        # Its --label is another than the job's, or is not there ("local"): the report has another name.
        for arguments in ("eval --label final", "eval --cases 5"):
            for storage in ("https://example.invalid", ""):
                got = self.bash("run_all", JOBS=f"round-a|A=1 {arguments}", BLOB_URL=storage)
                why = "round-a: ended with 0 but left no report eval-round-a: its --label must be round-a too\n"
                self.assertIn(why + "=== END round-a (1)\n", got.stdout)
                self.assertIn(why, (self.root / "work/logs/round-a.out").read_text())
                self.assertNotIn("new report", got.stdout)
                self.assertNotIn("eval-", got.stdout.split("=== END")[1])
                self.assertIn("1 job(s), 1 failed", got.stdout)
                self.assertEqual(got.returncode, 1)
        got = self.bash("run_all", JOBS="bench|A=1 drift-bench --quick")  # another command than eval writes none
        self.assertIn("a table, no report\n=== END bench (0)", got.stdout)
        self.assertIn("1 job(s), 0 failed", got.stdout)
        self.assertEqual(got.returncode, 0)

    def test_a_database_that_was_asked_for_and_not_uploaded_is_a_failure_whatever_the_reason(self) -> None:
        got = self.bash("run_all", JOBS="round-a|A=1 eval --label final", DUMP="round-a")
        self.assertIn("round-a: no report, so no dump", got.stdout)
        self.assertIn("1 job(s), 1 failed", got.stdout)
        got = self.bash("run_all", JOBS="bench|A=1 drift-bench --quick", DUMP="bench")  # it has no such database
        self.assertIn("=== END bench (0)", got.stdout)
        self.assertIn("bench: no report, so no dump", got.stdout)
        self.assertIn("1 job(s), 1 failed", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_a_dump_that_cannot_be_made_is_refused_before_anything_runs(self) -> None:
        for dump, storage, why in (
            ("final", "", "DUMP needs BLOB_URL and BLOB_SAS"),  # a dump is uploaded
            ("fnal", "https://example.invalid", "DUMP names fnal, which is not the label of a line in JOBS"),
            ("final,vb-on", "https://example.invalid", "DUMP names final,vb-on, which is not the label of a line"),
            ("vb-on main", "https://example.invalid", "DUMP names main, which is not the label of a line"),  # a ref
        ):
            got = self.jobs("final", "vb-on@main", DUMP=dump, BLOB_URL=storage)
            self.assertIn(why, got.stderr)
            self.assertEqual(got.stdout, "")
            self.assertFalse((self.root / "work").exists())
            self.assertEqual(got.returncode, 1)
        got = self.jobs("final", "vb-on@main", DUMP=" vb-on\n\tfinal ")  # labels in any order, with any space between
        self.assertIn("UPLOAD results/round-2/final.dump", got.stdout)
        self.assertIn("UPLOAD results/round-2/vb-on.dump", got.stdout)
        self.assertEqual((got.returncode, got.stderr), (0, ""))

    def test_a_job_gets_its_settings_and_the_log_shows_them_without_the_value_of_a_secret(self) -> None:
        names = ("UNDEBIT_LLM_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLIENT_SECRET", "PGPASSWORD", "DB_PASSWD", "BLOB_SAS")
        names += ("UNDEBIT_SLACK_WEBHOOK_URL",)  # the address is all it takes to post there
        secrets = [f"made-up-{n}-{name.lower()}" for n, name in enumerate(names)]
        given = [f"{name}={secrets[n]}" for n, name in enumerate(names)]
        shown = [f"{name}=***" for name in names]
        # An ordinary setting keeps its value. An address keeps all but the user name and the password in it.
        given += ["UNDEBIT_AUTONOMY_PRIOR_B=1", "UNDEBIT_DATABASE_URL=postgresql://bank:made-up-password@db/x"]
        shown += ["UNDEBIT_AUTONOMY_PRIOR_B=1", "UNDEBIT_DATABASE_URL=postgresql://db/x"]
        given += ["UNDEBIT_REDIS_URL=redis://:made-up-first@one:6379/0,redis://reader:made-up-second@two:6379/0"]
        shown += ["UNDEBIT_REDIS_URL=redis://one:6379/0,redis://two:6379/0"]
        # A password can have a slash or a comma in it.
        given += ["UNDEBIT_CHECKPOINT_URL=postgresql+psycopg://bank:made/up+slash=@db.example:5432/x"]
        shown += ["UNDEBIT_CHECKPOINT_URL=postgresql+psycopg://db.example:5432/x"]
        given += ["OTHER_URL=postgresql://bank:made,up-comma@db/x"]
        shown += ["OTHER_URL=postgresql://db/x"]
        secrets += ["made-up-password", "made-up-first", "made-up-second", "made/up+slash=", "made,up-comma"]
        got = self.bash("run_all", JOBS=f"final|{' '.join(given)} eval --label final")
        begin = [line for line in got.stdout.splitlines() if line.startswith("=== BEGIN final (")]
        self.assertEqual(len(begin), 1, got.stdout)
        self.assertEqual(begin[0].split(" ", 4)[4], " ".join(shown) + ")")
        self.assertIn(f"a key of {len(secrets[0])} characters", got.stdout)  # the job itself got it
        self.assertIn("=== BEGIN final (", (self.root / "work/logs/final.out").read_text())
        written = self.written(got)
        for value in secrets:
            self.assertNotIn(value, written)
        self.assertEqual(got.returncode, 0)

    def test_a_setting_in_the_wrong_place_is_not_passed_on_and_its_value_is_shown_nowhere(self) -> None:
        # After the command, or with a name in small letters, it is no setting: undebit would get it as an argument, and
        # its argument parser prints what it does not know, value and all, into the log that is kept and uploaded.
        lines = {
            "after": "eval UNDEBIT_LLM_API_KEY=made-up-key-1 --label after",
            "last": "eval --label last UNDEBIT_LLM_API_KEY=made-up-key-2",
            "small": "https_proxy=http://user:made-up-key-3@proxy:3128 eval --label small",
            "final": "UNDEBIT_AUTONOMY_PRIOR_B=1 eval --label final",  # and one that is right
        }
        got = self.bash("run_all", JOBS="\n".join(f"{label}|{line}" for label, line in lines.items()))
        for label, name in (
            ("after", "UNDEBIT_LLM_API_KEY"),
            ("last", "UNDEBIT_LLM_API_KEY"),
            ("small", "https_proxy"),
        ):
            self.assertIn(f"=== BEGIN {label}\nnot run: {name}= stands where an argument is expected", got.stdout)
            self.assertIn(f"=== END {label} (1)", got.stdout)
        self.assertIn("=== END final (0)", got.stdout)
        self.assertNotIn("made-up-key", self.written(got))
        self.assertIn("4 job(s), 3 failed", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_a_job_that_cannot_sign_in_is_not_run_and_its_address_is_shown_without_a_password(self) -> None:
        refused = "curl() { return 22; }; python3() { cat >/dev/null; }; sleep() { :; }"  # no identity on this machine
        address = "https://reader:made-up-password@one.openai.azure.com/openai/v1"
        got = self.bash(f"{refused}\nrun_all", JOBS=f"final|UNDEBIT_LLM_BASE_URL={address} A=1 eval --label final")
        self.assertIn(
            "not run: no working sign-in for https://one.openai.azure.com/openai/v1\n=== END final (1)", got.stdout
        )
        self.assertNotIn("new report", got.stdout)
        self.assertNotIn("made-up-password", self.written(got))
        self.assertIn("1 job(s), 1 failed", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_the_whole_script_takes_the_models_of_the_storage_and_uploads_what_the_jobs_wrote(self) -> None:
        self.store("models/intent-1.joblib", "intent")
        self.store("models/risk-1.joblib", "from the storage")
        labels = ("final", "stress", "trust-uniform")
        for parallel in ("1", "3"):
            for folder in ("work", "storage/results"):  # a fresh machine, and nothing uploaded yet
                shutil.rmtree(self.root / folder, ignore_errors=True)
            got = self.script(ROUND, DUMP="final", PARALLEL=parallel)
            self.assertEqual((got.returncode, got.stderr), (0, ""), got.stdout)
            self.assertNotIn("training one", got.stdout)
            self.assertNotIn("risk-train", got.stdout)
            self.assertIn("uploading to results/round-2/", got.stdout)
            self.assertIn("3 job(s), 0 failed", got.stdout)
            for label in ("final", "trust-uniform"):
                report = self.stored(f"results/round-2/eval-{label}.md")
                self.assertEqual(report.splitlines()[1], "risk model: from the storage")
            self.assertEqual(self.stored("results/round-2/eval-stress.md"), "new report, code: main\n")
            self.assertEqual(self.stored("results/round-2/final.dump").split()[-1], "undebit_eval_final")
            uploaded = sorted(path.name for path in (self.root / "storage/results/round-2").iterdir())
            reports = [f"eval-{label}.{kind}" for label in labels for kind in ("json", "md")]
            self.assertEqual(uploaded, [*reports, "final.dump", *(f"{label}.log" for label in labels)])
            begin = sorted(line.split(" ", 4)[4] for line in got.stdout.splitlines() if line.startswith("=== BEGIN"))
            self.assertEqual(begin, [")", ")", "UNDEBIT_AUTONOMY_PRIOR_B=1)"])  # the settings of the three jobs
            self.assertNotIn("made-up-signature", self.written(got))

    def test_without_models_in_the_storage_or_without_a_storage_a_risk_model_is_trained_first(self) -> None:
        for storage in ("https://example.invalid/runs", ""):
            shutil.rmtree(self.root / "work", ignore_errors=True)
            got = self.script(ROUND, BLOB_URL=storage)
            self.assertEqual((got.returncode, got.stderr), (0, ""), got.stdout)
            self.assertIn("no risk model given: training one", got.stdout)
            self.assertIn("new report, code: main\n=== END risk-train (0)", got.stdout)
            self.assertIn("risk model: trained here\n=== END final (0)", got.stdout)
            self.assertIn("3 job(s), 0 failed", got.stdout)
        self.assertEqual(self.stored("results/round-2/eval-final.md").splitlines()[1], "risk model: trained here")

    def test_a_storage_that_cannot_be_listed_or_read_ends_the_round_before_any_job(self) -> None:
        self.store("models/risk-1.joblib", "from the storage")
        for right, why in (
            ("list", "models/ in the storage could not be listed: nothing was run\n"),
            ("get", "models/risk-1.joblib could not be read from the storage: nothing was run\n"),
        ):
            got = self.script(ROUND, DUMP="final", FORBID=right)
            self.assertEqual(got.stderr, "curl: (22) The requested URL returned error: 403\n" + why)
            self.assertNotIn("training one", got.stdout)
            self.assertNotIn("=== BEGIN", got.stdout)
            self.assertNotIn("ALL DONE", got.stdout)
            self.assertFalse((self.root / "storage/results").exists())
            self.assertEqual(got.returncode, 1)

    def test_a_second_round_on_the_same_machine_runs_what_was_pushed_since_the_first(self) -> None:
        origin, jobs = self.root / "origin", "final|eval --label final\nother@feature/x|eval --label other"
        got = self.script(jobs, BLOB_URL="")
        self.assertIn("new report, code: main\n=== END final (0)", got.stdout)
        self.assertIn("new report, code: feature\n=== END other (0)", got.stdout)
        (origin / "backend/code.txt").write_text("pushed later")
        self.commit(origin)
        self.git("branch", "-D", "feature/x", at=origin)
        commit = self.git("rev-parse", "main", at=origin)
        for ref in ("main", commit):
            got = self.script("final|eval --label final", BLOB_URL="", REF=ref)
            self.assertIn("new report, code: pushed later\n=== END final (0)", got.stdout)
            self.assertEqual((got.returncode, got.stderr), (0, ""), got.stdout)
        # A branch that is gone is a ref that is not there: its job is not run, on the default branch or as it was.
        got = self.script(jobs, BLOB_URL="")
        self.assertIn("new report, code: pushed later\n=== END final (0)", got.stdout)
        self.assertIn("not run: no code at feature/x\n=== END other (1)", got.stdout)
        self.assertIn("2 job(s), 1 failed", got.stdout)
        self.assertEqual(got.returncode, 1)
        got = self.script(jobs, BLOB_URL="", REF="nope")  # and without the code of REF, the round ends at once
        self.assertIn("no branch, tag or commit nope in ", got.stderr)
        self.assertNotIn("=== BEGIN", got.stdout)
        self.assertEqual(got.returncode, 1)

    def test_a_token_in_the_address_of_the_repository_is_shown_nowhere(self) -> None:
        token = "ghp_made-up-4567"
        address = f"https://user:{token}@127.0.0.1:9/x.git"  # nothing listens on port 9
        self.bash("checkout main")  # the copy of the repository is made from the local one
        got = self.bash('dir=$(checkout nope); echo "went on with $dir"', REPO=address)
        self.assertEqual(got.stderr, "no branch, tag or commit nope in https://127.0.0.1:9/x.git\n")
        self.assertEqual(got.stdout, "")
        got = self.jobs("final@nope", REPO=address)
        self.assertIn("not run: no code at nope\n=== END final (1)", got.stdout)
        self.assertNotIn(token, self.written(got))
        shutil.rmtree(self.root / "work")  # and when the clone itself fails, git names the address without the token
        got = self.jobs("final", REPO=address)
        self.assertIn("not run: no code at main\n=== END final (1)", got.stdout)
        self.assertIn("127.0.0.1", got.stderr)
        self.assertNotIn(token, self.written(got))
        self.assertEqual(got.returncode, 1)


if __name__ == "__main__":
    unittest.main()
