"""Tests for run_remote.sh: its functions, with a small local repository and a stand-in for undebit. Standard library
only:

    python3 evals/test_run_remote.py
"""

from __future__ import annotations

import os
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
echo "new report" >"../reports/eval-$label.md"
echo '{}' >"../reports/eval-$label.json"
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
        }
        text = f'''source "{SCRIPT}"
mkdir -p "$ROOT/logs"
blob() {{ echo "UPLOAD $2: $(head -n 1 "$3")"; }}
{commands}'''
        return subprocess.run(
            ["bash", "-c", text], env={**os.environ, **settings, **env}, capture_output=True, text=True
        )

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

    def job(self, label: str) -> subprocess.CompletedProcess[str]:
        return self.bash(
            f'dir=$(checkout main); run {label} "$dir" A=1 eval --label {label} || echo "failed: $?"',
            BLOB_URL="https://example.invalid",
        )

    def test_a_job_shows_and_uploads_its_own_report(self) -> None:
        out = self.job("final").stdout
        self.assertIn("new report", out)
        self.assertIn("UPLOAD results/eval-final.md: new report", out)
        self.assertIn("UPLOAD results/eval-final.json: {}", out)
        self.assertNotIn("the committed report", out)
        self.assertNotIn("app log", out.split("UPLOAD")[0])

    def test_a_failed_job_does_not_pass_off_the_committed_report_as_its_own(self) -> None:
        out = self.job("broken").stdout
        self.assertIn("Traceback: no such option", out)
        self.assertIn("=== END broken (2)", out)
        self.assertIn("failed: 2", out)
        self.assertNotIn("the committed report", out)
        self.assertNotIn("eval-broken.md", out)

    def test_a_job_that_was_killed_before_it_printed_anything_still_ends(self) -> None:
        out = self.job("killed").stdout
        self.assertIn("=== END killed (137)", out)
        self.assertIn("failed: 137", out)


if __name__ == "__main__":
    unittest.main()
