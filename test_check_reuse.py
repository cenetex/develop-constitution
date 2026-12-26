import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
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
