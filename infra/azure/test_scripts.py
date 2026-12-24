"""Tests for the Azure sandbox scripts (deploy.sh and reset.sh) with every outside command replaced by a stub.

The stubs (az, docker, git, ssh, scp, ...) log each call and act as each test's config says. The scripts that
deploy.sh runs on the VM (through az run-command or ssh) run here too, with /opt, /run and /tmp/undebit-upload
moved into a temporary folder. Standard library only:

    python3 infra/azure/test_scripts.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent

# One stub for every command; it tells them apart by the name it was called by.
STUB = r"""#!/usr/bin/env python3
import base64, json, os, re, shutil, subprocess, sys
from pathlib import Path

box = Path(os.environ["STUB_BOX"])
cfg = json.loads((box / "config.json").read_text())
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(box / "calls.log", "a") as f:
    f.write(json.dumps([name, *args]) + "\n")
fail = set(cfg.get("fail", []))


def count(key, bump=True):
    path = box / f"count-{key}"
    n = int(path.read_text()) if path.exists() else 0
    if bump:
        n += 1
        path.write_text(str(n))
    return n


def on_vm(text):  # the VM's absolute paths, moved into the test folder
    return re.sub(r"(/opt/|/run/|/tmp/undebit-upload)", lambda m: cfg["root"] + m.group(1), text)


def pg_ready(probe):  # Postgres answers after pg_not_ready probes have found it still starting
    n = count("pg_isready", probe)
    return n > cfg.get("pg_not_ready", 0) if probe else n >= cfg.get("pg_not_ready", 0)


def docker():
    if args[:1] == ["compose"]:
        sub = args[1:]
        if sub[:3] == ["exec", "-T", "postgres"]:
            if sub[3] == "pg_isready":
                return 0 if pg_ready(True) else 1
            if not pg_ready(False):
                print("the database system is starting up", file=sys.stderr)
                return 2
            if sub[3] == "pg_restore":
                sys.stdin.read()
                return cfg.get("restore_exit", 0)
            return 0
        if sub[:4] == ["exec", "-T", "api", "python"]:
            if sub[4] == "-":
                sys.stdin.read()
                print("added 12 customers and 8 complaints")
                return 0
            return 1 if "api_unhealthy" in fail else 0
        if sub[:1] == ["start"]:
            return 1 if "start" in fail else 0
        if sub[:1] == ["pull"]:
            return 1 if "pull" in fail else 0
        if sub[:1] == ["build"]:
            return 1 if f"build_{sub[-1]}" in fail else 0
        if sub[:1] == ["run"]:
            if "probe" in fail:
                return 1
            print(cfg.get("need", "intent-v3-aaaa-skl1.10.0.joblib"))
            return 0
        if sub[:1] == ["up"]:
            return 1 if "up" in fail and count("up") == 1 else 0
        return 0
    if args[:2] == ["image", "inspect"]:
        print("sha256:old-" + args[-1].split(":")[0])
        return 0
    if args[:1] == ["run"]:
        return 1 if "validate" in fail else 0
    return 0


def git():
    a = args[2:] if args[:1] == ["-C"] else args
    if a[:2] == ["rev-parse", "HEAD"]:
        print("prevsha")
    elif a[:1] == ["fetch"]:
        return 1 if "fetch" in fail else 0
    elif a[:3] == ["rev-parse", "-q", "--verify"]:
        return 0 if a[3] in ["origin/" + b for b in cfg.get("branches", ["main"])] else 1
    elif a[:1] == ["checkout"]:
        return 1 if "checkout" in fail and a[-1] != "prevsha" else 0
    elif a[:1] == ["log"]:
        if "log" in fail:
            return 1
        fmt = a[-1].split("=", 1)[1]
        print(fmt.replace("%h", "abc1234").replace("%s", "a commit"))
    return 0


def az():
    if args[:3] == ["vm", "run-command", "invoke"]:
        script = args[args.index("--scripts") + 1]
        wrapped = re.fullmatch(r'bash -c "\$\(echo ([A-Za-z0-9+/=]+) \| base64 -d\)"', script)
        if wrapped:
            inner = on_vm(base64.b64decode(wrapped.group(1)).decode())
            script = 'bash -c "$(echo %s | base64 -d)"' % base64.b64encode(inner.encode()).decode()
        else:
            script = on_vm(script)
        # run-command reports success whatever the script returned, with both outputs in one message
        r = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
        print(f"Enable succeeded: \n[stdout]\n{r.stdout}\n[stderr]\n{r.stderr}")
        return 0
    if args[:3] == ["network", "nsg", "rule"] and "ssh-seed" in args:
        if args[3] == "create":
            (box / "rule").touch()
            return cfg.get("nsg_create_exit", 0)
        if args[3] == "delete":
            if cfg.get("nsg_delete_exit", 0):
                return cfg["nsg_delete_exit"]
            (box / "rule").unlink(missing_ok=True)
    if args[:4] == ["network", "nsg", "rule", "list"]:
        print("ssh-seed" if cfg.get("rule_exists") else "")
    if args[:2] == ["vm", "get-instance-view"]:
        print("VM running")
    return 0


def main():
    if name == "docker":
        return docker()
    if name == "git":
        return git()
    if name == "az":
        return az()
    if name == "sudo":
        os.execvp(args[0], args)
    if name == "flock":
        return cfg.get("flock_exit", 0)
    if name == "curl":
        if "-o" in args and "download" in cfg:
            Path(args[args.index("-o") + 1]).write_text(cfg["download"])
            return cfg.get("download_exit", 0)
        print("203.0.113.7" if "https://api.ipify.org" in args else '{"ok":true}')
        return 0
    if name == "ssh":
        return subprocess.run(["bash", "-c", on_vm(args[-1])]).returncode
    if name == "scp":
        rest, files = list(args[:-1]), []
        while rest:
            item = rest.pop(0)
            if item in ("-i", "-o"):
                rest.pop(0)
            else:
                files.append(item)
        dest = Path(on_vm(args[-1].split(":", 1)[1]))
        for src in files:
            if Path(src).name not in cfg.get("scp_skip", []):
                shutil.copy(src, dest)
        return 0
    if name == "pg_dump":
        Path(args[args.index("-f") + 1]).write_bytes(b"dump")
        return 0
    if name == "python" and args == ["-m", "undebit.cli", "model-files"]:
        print("\n".join(cfg["model_files"]))
        return 0
    return 0  # psql, createdb, dropdb, sleep, reset.sh


sys.exit(main())
"""

COMMANDS = ["az", "docker", "git", "ssh", "scp", "sudo", "flock", "curl", "psql", "pg_dump", "createdb",
            "dropdb", "sleep"]  # fmt: skip


class Box:
    """A temporary folder with the stubs, a fake VM file system and a copy of the scripts."""

    def __init__(self, test: unittest.TestCase, **config: object) -> None:
        self._dir = tempfile.TemporaryDirectory()
        test.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name)
        self.root = self.path / "vm"  # stands for / on the VM
        for d in ("opt/undebit/infra/azure", "opt/undebit-models", "opt/undebit-seed", "run", "tmp", "bin",
                  "home", "local-models", "repo/infra/azure", "repo/.venv/bin"):  # fmt: skip
            (self.root / d if d.startswith(("opt", "run", "tmp")) else self.path / d).mkdir(parents=True)
        stub = self.path / "stub.py"
        stub.write_text(STUB)
        stub.chmod(0o755)
        for name in COMMANDS:
            (self.path / "bin" / name).symlink_to(stub)
        (self.path / "repo/.venv/bin/python").symlink_to(stub)
        (self.root / "opt/undebit/infra/azure/reset.sh").symlink_to(stub)  # seed ends by running it
        for name in ("deploy.sh", "reset.sh", "fresh_cases.py"):
            text = (HERE / name).read_text()
            if name == "reset.sh":  # its absolute paths, moved into this folder
                text = text.replace("/run/", f"{self.root}/run/").replace("/opt/", f"{self.root}/opt/")
            (self.path / "repo/infra/azure" / name).write_text(text)
        self.tmp = self.path / "tmp"  # deploy.sh's own temp folder goes here
        self.tmp.mkdir()
        self.config = {"root": str(self.root), **config}

    def run(self, script: str, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        (self.path / "config.json").write_text(json.dumps(self.config))
        env = {
            **os.environ,
            "PATH": f"{self.path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_BOX": str(self.path),
            "HOME": str(self.path / "home"),
            "TMPDIR": str(self.tmp),
        }
        return subprocess.run(
            ["bash", str(self.path / "repo/infra/azure" / script), *args],
            input=stdin, capture_output=True, text=True, env=env, timeout=120,
        )  # fmt: skip

    def calls(self) -> list[str]:
        log = self.path / "calls.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [" ".join(json.loads(line)) for line in lines]

    def index(self, fragment: str) -> int:
        """Position of the first call containing this text, or -1. The calls that carry a whole script to the
        VM (run-command, ssh) are skipped: their text is not what ran."""
        calls = enumerate(self.calls())
        return next((i for i, c in calls if fragment in c and not c.startswith(("az vm run", "ssh "))), -1)

    def ran(self, program: str) -> bool:
        return any(c.split(" ")[0] == program for c in self.calls())

    def model(self, folder: str, *names: str) -> list[str]:
        paths = []
        for name in names:
            path = (self.root / "opt/undebit-models" if folder == "vm" else self.path / "local-models") / name
            path.write_text(name)
            paths.append(str(path))
        return paths


class ResetTest(unittest.TestCase):
    def test_a_normal_reset(self) -> None:
        box = Box(self)
        (box.root / "opt/undebit-seed/seed.dump").write_text("dump")
        r = box.run("reset.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        order = ["flock -w 600 9", "pg_isready", "compose stop api", "DROP DATABASE", "pg_restore",
                 "INSERT INTO sim_state", "compose start api", "/health"]  # fmt: skip
        positions = [box.index(c) for c in order]
        self.assertNotIn(-1, positions, box.calls())
        self.assertEqual(positions, sorted(positions))
        self.assertTrue(box.calls()[-1].endswith("exec -T api python -"), box.calls())  # the fresh cases
        self.assertEqual(sum(c.endswith("compose start api") for c in box.calls()), 1)

    def test_the_api_starts_again_when_the_restore_fails(self) -> None:
        box = Box(self, restore_exit=1)
        (box.root / "opt/undebit-seed/seed.dump").write_text("dump")
        r = box.run("reset.sh")
        self.assertNotEqual(r.returncode, 0)
        self.assertGreater(box.index("compose start api"), box.index("pg_restore"), box.calls())

    def test_it_waits_for_postgres_before_dropping_the_database(self) -> None:
        box = Box(self, pg_not_ready=3)
        r = box.run("reset.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sum("pg_isready" in c for c in box.calls()), 4)
        self.assertLess(box.index("pg_isready"), box.index("DROP DATABASE"))

    def test_postgres_never_ready_leaves_the_api_running(self) -> None:
        box = Box(self, pg_not_ready=1000)
        r = box.run("reset.sh")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not ready", r.stderr)
        self.assertEqual(box.index("compose stop api"), -1, box.calls())

    def test_a_reset_that_cannot_get_the_lock_changes_nothing(self) -> None:
        box = Box(self, flock_exit=1)  # another reset held the lock for the whole 10 minutes
        r = box.run("reset.sh")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(box.index("compose stop api"), -1, box.calls())


class UpdateTest(unittest.TestCase):
    NEED = "intent-v3-aaaa-skl1.10.0.joblib"  # on the VM in every test

    def box(self, **config: object) -> Box:
        config.setdefault("need", self.NEED)  # what the new image asks for
        box = Box(self, **config)
        box.model("vm", self.NEED)
        return box

    def test_a_good_update(self) -> None:
        box = self.box()
        r = box.run("deploy.sh", "update")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("UPDATE OK", r.stdout)
        for call in ("checkout -q --detach origin/main", "compose pull -q postgres", "build -q --pull api",
                     "build -q --pull caddy", "caddy validate", "--entrypoint python api", "compose up -d",
                     "builder prune -f --filter until=168h"):  # fmt: skip
            self.assertNotEqual(box.index(call), -1, f"{call} not in {box.calls()}")
        self.assertLess(box.index("--entrypoint python api"), box.index("compose up -d"))

    def test_a_failed_build_moves_the_code_back_and_fails(self) -> None:
        box = self.box(fail=["build_caddy"])
        r = box.run("deploy.sh", "update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("UPDATE FAILED", r.stdout)
        self.assertNotIn("UPDATE OK", r.stdout)
        self.assertEqual(box.index("compose up -d"), -1, box.calls())
        self.assertGreater(box.index("checkout -q --detach prevsha"), box.index("build -q --pull caddy"))
        self.assertNotEqual(box.index("tag sha256:old-undebit-backend undebit-backend:live"), -1, box.calls())

    def test_a_missing_intent_model_stops_before_restarting(self) -> None:
        box = self.box(need="intent-v4-bbbb-skl1.11.0.joblib")
        r = box.run("deploy.sh", "update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("intent-v4-bbbb-skl1.11.0.joblib", r.stdout)
        self.assertIn("deploy.sh seed", r.stdout)
        self.assertEqual(box.index("compose up -d"), -1, box.calls())
        self.assertNotEqual(box.index("checkout -q --detach prevsha"), -1, box.calls())

    def test_an_api_that_does_not_come_up_is_rolled_back(self) -> None:
        box = self.box(fail=["api_unhealthy"])
        r = box.run("deploy.sh", "update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("UPDATE FAILED", r.stdout)
        calls = box.calls()
        ups = [i for i, c in enumerate(calls) if c.endswith("compose up -d")]
        self.assertEqual(len(ups), 2, calls)  # the new containers, then the previous ones again
        self.assertTrue(ups[0] < box.index("tag sha256:old-undebit-backend undebit-backend:live") < ups[1])
        self.assertTrue(ups[0] < box.index("checkout -q --detach prevsha") < ups[1])

    def test_an_unexpected_failure_also_moves_the_code_back(self) -> None:
        box = self.box(fail=["log"])  # a step with no check of its own
        r = box.run("deploy.sh", "update")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("UPDATE FAILED: unexpected error", r.stdout)
        self.assertNotEqual(box.index("checkout -q --detach prevsha"), -1, box.calls())
        self.assertEqual(box.index("compose up -d"), -1, box.calls())

    def test_a_ref_that_is_not_a_name_is_refused(self) -> None:
        box = self.box()
        r = box.run("deploy.sh", "update", "main'; reboot; '")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(box.calls(), [])


class SeedTest(unittest.TestCase):
    def seed(self, box: Box) -> subprocess.CompletedProcess[str]:
        return box.run("deploy.sh", "seed", "undebit_eval_final")

    def test_the_copied_models_replace_the_old_ones(self) -> None:
        box = Box(self)
        box.model("vm", "intent-v3-old.joblib", "intent-v3-old.json", "risk-100.joblib", "risk-100.json")
        box.config["model_files"] = box.model(
            "local", "intent-v4-new.joblib", "intent-v4-new.json", "risk-200.joblib", "risk-200.json"
        )
        r = self.seed(box)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        on_vm = sorted(p.name for p in (box.root / "opt/undebit-models").iterdir())
        # The running code's intent model stays until the next update; the old risk model goes.
        self.assertEqual(on_vm, ["intent-v3-old.joblib", "intent-v3-old.json", "intent-v4-new.joblib",
                                 "intent-v4-new.json", "risk-200.joblib", "risk-200.json"])  # fmt: skip
        self.assertEqual((box.root / "opt/undebit-seed/seed.dump").read_text(), "dump")
        self.assertTrue(box.ran("reset.sh"))
        self.assertFalse((box.root / "tmp/undebit-upload").exists())
        self.assertFalse((box.path / "rule").exists(), "the SSH rule was not deleted")
        self.assertEqual(list(box.tmp.iterdir()), [])

    def test_no_local_risk_model(self) -> None:
        box = Box(self)
        box.model("vm", "intent-v3-old.joblib", "risk-100.joblib")
        box.config["model_files"] = box.model("local", "intent-v3-old.joblib", "intent-v3-old.json")
        r = self.seed(box)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        on_vm = sorted(p.name for p in (box.root / "opt/undebit-models").iterdir())
        self.assertEqual(on_vm, ["intent-v3-old.joblib", "intent-v3-old.json"])

    def test_a_file_missing_on_the_vm_changes_nothing(self) -> None:
        box = Box(self, scp_skip=["risk-200.json"])
        (box.root / "opt/undebit-seed/seed.dump").write_text("old dump")
        box.model("vm", "intent-v3-old.joblib", "risk-100.joblib")
        box.config["model_files"] = box.model(
            "local", "intent-v3-old.joblib", "risk-200.joblib", "risk-200.json"
        )
        r = self.seed(box)
        self.assertNotEqual(r.returncode, 0)
        on_vm = sorted(p.name for p in (box.root / "opt/undebit-models").iterdir())
        self.assertEqual(on_vm, ["intent-v3-old.joblib", "risk-100.joblib"])
        self.assertEqual((box.root / "opt/undebit-seed/seed.dump").read_text(), "old dump")
        self.assertFalse(box.ran("reset.sh"))
        self.assertFalse((box.path / "rule").exists(), "the SSH rule was not deleted")

    def test_the_ssh_rule_is_deleted_even_if_creating_it_fails(self) -> None:
        box = Box(self, nsg_create_exit=1)  # e.g. Ctrl-C or a network error after Azure took the request
        box.config["model_files"] = box.model("local", "intent-v3-old.joblib")
        r = self.seed(box)
        self.assertNotEqual(r.returncode, 0)
        self.assertGreater(box.index("nsg rule delete"), box.index("nsg rule create"), box.calls())
        self.assertEqual(list(box.tmp.iterdir()), [])

    def test_a_failed_delete_warns_and_still_removes_the_temp_folder(self) -> None:
        box = Box(self, nsg_delete_exit=1)
        box.config["model_files"] = box.model("local", "intent-v3-old.joblib", "risk-200.joblib")
        r = self.seed(box)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARNING", r.stderr)
        self.assertIn("ssh-seed", r.stderr)
        self.assertEqual(list(box.tmp.iterdir()), [])


class SeedFromUrlTest(unittest.TestCase):
    URL = "https://account.blob.core.windows.net/runs/final.dump?sp=r&se=2026-12-24T18%3A00%3A00Z&sig=a%2Bb%3D"

    def seed(self, box: Box, url: str = URL) -> subprocess.CompletedProcess[str]:
        (box.root / "opt/undebit-seed/seed.dump").write_text("old dump")
        return box.run("deploy.sh", "seed", url)

    def test_the_vm_fetches_the_dump_itself(self) -> None:
        box = Box(self, download="PGDMP new dump")
        box.model("vm", "intent-v3-old.joblib", "risk-100.joblib")
        r = self.seed(box)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SEED OK", r.stdout)
        self.assertEqual((box.root / "opt/undebit-seed/seed.dump").read_text(), "PGDMP new dump")
        self.assertTrue(any(c.startswith("curl ") and c.endswith(self.URL) for c in box.calls()), box.calls())
        self.assertTrue(box.ran("reset.sh"))
        self.assertFalse(box.ran("ssh") or box.ran("scp"), "nothing should pass through this computer")
        on_vm = sorted(p.name for p in (box.root / "opt/undebit-models").iterdir())
        self.assertEqual(on_vm, ["intent-v3-old.joblib", "risk-100.joblib"])

    def test_anything_but_a_complete_dump_changes_nothing(self) -> None:
        for config in ({"download": "<html>expired link</html>"}, {"download": "PGDMP", "download_exit": 22}):
            box = Box(self, **config)
            r = self.seed(box)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("the reset point was not changed", r.stdout)
            self.assertEqual((box.root / "opt/undebit-seed/seed.dump").read_text(), "old dump")
            self.assertFalse(box.ran("reset.sh"))

    def test_an_address_that_could_carry_a_command_is_refused(self) -> None:
        box = Box(self, download="PGDMP")
        r = self.seed(box, "https://example.com/x'; reboot; '")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(box.calls(), [])


class StatusAndDestroyTest(unittest.TestCase):
    def test_status_warns_about_a_leftover_ssh_rule(self) -> None:
        box = Box(self, rule_exists=True)
        r = box.run("deploy.sh", "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARNING", r.stderr)
        self.assertIn("ssh-seed", r.stderr)
        self.assertNotIn("WARNING", Box(self).run("deploy.sh", "status").stderr)

    def test_destroy_warns_that_the_host_name_can_be_taken(self) -> None:
        box = Box(self)
        r = box.run("deploy.sh", "destroy", stdin="no\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("README", r.stdout)
        self.assertRegex(r.stdout, re.compile(r"anyone can create", re.S))
        self.assertEqual(box.index("group delete"), -1)

    def test_reset_fails_when_the_vm_script_fails(self) -> None:
        box = Box(self)
        reset = box.root / "opt/undebit/infra/azure/reset.sh"
        reset.unlink()
        reset.write_text("#!/usr/bin/env bash\necho 'PostgreSQL was not ready' >&2\nexit 1\n")
        reset.chmod(0o755)
        r = box.run("deploy.sh", "reset")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PostgreSQL was not ready", r.stdout)  # what the VM printed is shown


if __name__ == "__main__":
    unittest.main(verbosity=2)
