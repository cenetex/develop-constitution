import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import check_reuse as checks


class CheckReuse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.other = self.root / "repo", self.root / "other"
        self.repo.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo)
        env = patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                         SHARED_RUN_DIR=str(self.root), GIT_CONFIG_GLOBAL=os.devnull)
        env.start()
        self.addCleanup(env.stop)
        for key in ("SHARED_RUN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(key, None)
        self.git("init", "-q", "-b", "main")
        Path(".gitignore").write_text("dependencies/\n")
        self.git("add", ".gitignore")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
        self.git("worktree", "add", "--detach", "-q", str(self.other))
        runner = self.root / "shared-run"
        runner.write_text("""#!/bin/sh
printf X >> "$SHARED_RUN_DIR/runs"
"$@"
code=$?
printf '{"trace":"%s","started":true,"exit":%d,"run_ms":241}\\n' "$SHARED_RUN_TRACE" "$code" >> "$SHARED_RUN_DIR/history.jsonl"
exit "$code"
""")
        runner.chmod(0o755)
        self.args = SimpleNamespace(command=["true"], profile="private-profile", reuse_seconds=60)

    def git(self, *args):
        subprocess.check_call(["git", *args])

    def invoke(self, expected=0):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(checks.check(self.args), expected)
        text = (self.root / "checks.jsonl").read_text()
        self.assertNotIn(self.args.profile, text)
        self.assertNotIn(str(self.root), text)
        return json.loads(text.splitlines()[-1])

    def guarded_runner(self):
        self.args.guard_queue = True
        self.args.quick = True
        (self.root / "shared-run").write_text(f"""#!{sys.executable}
import os, socket, sys, time
from pathlib import Path
assert sys.argv[1:] == ["--admit-v1", "--quick", "--", "true"]
root = Path(os.environ["SHARED_RUN_DIR"])
with (root / "requested").open("a") as log:
    log.write("x")
until = time.monotonic() + 8
while (root / "hold").exists() and time.monotonic() < until:
    time.sleep(.01)
with socket.socket(fileno=int(os.environ.pop("SHARED_RUN_ADMISSION_FD"))) as conn:
    conn.sendall(b"ready\\n")
    decision = conn.recv(16)
    if decision != b"go\\n":
        sys.exit(75)
    conn.sendall(b"start\\n")
with (root / "runs").open("a") as log:
    log.write("x")
""")

    def test_guarded_clean_run_and_reuse(self):
        self.guarded_runner()
        self.assertEqual(self.invoke()["action"], "executed")
        os.environ["SHARED_RUN_WAITING_MS"] = "192"
        self.assertEqual(self.invoke()["action"], "reused")
        self.assertEqual((self.root / "runs").read_text(), "x")

    def test_no_admission_handshake_never_passes(self):
        self.args.guard_queue = True
        (self.root / "shared-run").write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(self.invoke(75)["action"], "stale")
        self.assertEqual(self.invoke(75)["action"], "stale")

    def test_guard_rejects_dirty_before_queue(self):
        self.guarded_runner()
        Path(".gitignore").write_text("changed")
        self.assertEqual(self.invoke(75)["action"], "stale")
        self.assertFalse((self.root / "requested").exists())

    def test_queued_input_change_rejects_owner_and_joiner(self):
        self.guarded_runner()
        hold = self.root / "hold"
        hold.touch()
        script = (f"import sys;sys.path.insert(0, {str(Path(checks.__file__).parent)!r});"
                  "import check_reuse;from types import SimpleNamespace;"
                  f"sys.exit(check_reuse.check(SimpleNamespace(**{vars(self.args)!r})))")
        cmd = [sys.executable, "-B", "-c", script]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as owner:
            self.assertIn("Running check", owner.stdout.readline())
            with subprocess.Popen(cmd, cwd=self.other, stdout=subprocess.PIPE, text=True) as waiter:
                self.assertIn("Joining identical check", waiter.stdout.readline())
                Path(".gitignore").write_text("changed")
                hold.unlink()
                self.assertEqual(owner.wait(timeout=10), 75)
                self.assertEqual(waiter.wait(timeout=10), 75)
        self.assertEqual((self.root / "requested").read_text(), "x")
        self.assertFalse((self.root / "runs").exists())
        self.git("restore", "--", ".gitignore")
        self.assertEqual(self.invoke()["action"], "executed")

    def test_cross_worktree_and_default_reruns(self):
        self.invoke()
        os.chdir(self.other)
        row = self.invoke()
        self.assertEqual((row["action"], row["saved_ms"]), ("reused", 241))
        self.args.reuse_seconds = 0
        self.invoke()
        self.args.reuse_seconds = 60
        self.invoke()
        self.assertEqual((self.root / "runs").read_text(), "XXX")

    def test_changed_environment_dependency_command_profile_and_dirty(self):
        self.invoke()
        os.environ["DETERMINISTIC_INPUT"] = "changed"
        self.invoke()
        Path("dependencies").mkdir()
        package = Path("dependencies/package")
        package.write_text("v1")
        self.invoke()
        package.write_text("version 2")
        self.invoke()
        self.args.command = ["true", "new"]
        self.invoke()
        self.args.profile = "another"
        self.invoke()
        self.assertEqual(self.invoke()["action"], "reused")
        Path("local-edits").touch()
        self.invoke()
        self.invoke()
        self.assertEqual((self.root / "runs").read_text(), "XXXXXXXX")

    def test_expired_future_and_broken_receipts(self):
        now = time.time_ns()
        with patch.object(checks.time, "time_ns", return_value=now):
            for offset in (-61, 1):
                self.assertFalse(checks.fresh(dict(status=0, ttl=60, finished=now+offset*10**9), 300))
            self.assertFalse(checks.fresh(dict(status=0, ttl=60, finished=now-2*10**9), 1))
            self.assertFalse(checks.fresh(dict(status=7, ttl=60, finished=now), 60))
        self.invoke()
        receipt, = Path(".git/dev-work-checks").iterdir()
        receipt.write_text('{"running":')
        self.assertEqual(self.invoke()["action"], "executed")

    def test_clean_result_superseded_by_failed_or_interrupted_execution(self):
        self.invoke()
        self.args.reuse_seconds = 0
        with patch.object(checks.subprocess, "call", return_value=7):
            self.invoke(7)
        self.args.reuse_seconds = 60
        self.assertEqual(self.invoke()["action"], "executed")
        self.args.reuse_seconds = 0
        with patch.object(checks.subprocess, "call", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt), contextlib.redirect_stdout(io.StringIO()):
            checks.check(self.args)
        self.args.reuse_seconds = 60
        self.assertEqual(self.invoke()["action"], "executed")

    def test_ignored_dependency_symlink_disables_completed_reuse(self):
        Path("dependencies").mkdir()
        Path("dependencies/link").symlink_to(self.root)
        self.invoke()
        self.assertEqual(self.invoke()["action"], "executed")

    def test_hidden_local_edits_are_never_cache_hits(self):
        self.invoke()
        self.git("update-index", "--assume-unchanged", ".gitignore")
        Path(".gitignore").write_text("other/")
        self.assertEqual(self.invoke()["action"], "executed")

    def test_mid_run_change_rejected(self):
        self.args.command = ["touch", "untracked"]
        self.invoke(1)
        self.assertEqual(self.invoke()["status"], 0)
