"""Tests for run_remote.sh: its functions, with a small local repository and a stand-in for undebit. Standard library
only:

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
# Stands in for `python -m undebit.cli eval ... --label X`: writes a report, or fails as the label says.
PYTHON = """#!/usr/bin/env bash
label=${*: -1}
echo '{"event": "app log"}'
case $label in
  killed) exit 137 ;;
  broken) echo "Traceback: no such option"; exit 2 ;;
esac
echo "new report, code: $(cat code.txt)" >"../reports/eval-$label.md"
echo '{}' >"../reports/eval-$label.json"
if [[ $label == wrong-payout ]]; then exit 1; fi # as `undebit eval` does after writing the report
"""
# Stand-ins for the storage (REFUSE: a name it does not take) and for PostgreSQL's dump command (NO_DISK: it fails).
STUBS = """
blob() { if [[ $2 == "${REFUSE:-}" ]]; then return 22; fi; echo "UPLOAD $2: $(head -n 1 "$3")"; }
sudo() { shift 2; "$@"; }
pg_dump() { if [[ -n ${NO_DISK:-} ]]; then return 1; fi; echo "dump: $*"; }
"""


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
        python.write_text(PYTHON)
        python.chmod(0o755)

    def git(self, *args: str, at: Path) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *who, *args], cwd=at, check=True, capture_output=True, text=True
        ).stdout.strip()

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
        return subprocess.run(
            ["bash", "-c", text], env={**os.environ, **settings, **env}, capture_output=True, text=True
        )

    def jobs(self, *heads: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Run jobs ("label" or "label@ref") the way the script does."""
        lines = [f"{head}|A=1 eval --label {head.split('@')[0]}" for head in heads]
        return self.bash("run_all", JOBS="\n".join(lines), **env)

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
        self.assertIn("UPLOAD results/round-2/final.dump: dump: -Fc --no-owner --no-privileges -d undebit_eval_final", got.stdout)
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


if __name__ == "__main__":
    unittest.main()
