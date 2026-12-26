from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest

TOOL = Path(__file__).with_name("dev-work").resolve()


class CheckedPush(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "case"
        self.repo.mkdir()
        self.env = dict(os.environ, PATH=str(TOOL.parent)+":"+os.environ["PATH"],
                        SHARED_RUN_DIR=str(self.root / "state"), GIT_CONFIG_GLOBAL=os.devnull)
        for key in ("SHARED_RUN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self.git("init", "--bare", "-q", str(self.root / "origin"))
        self.git("init", "-q", "-b", "codex/test")
        self.git("remote", "add", "origin", str(self.root / "origin"))
        self.git("-c", "user.name=test", "-c", "user.email=test@example.org",
                 "commit", "--allow-empty", "-qm", "base")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env, text=True).strip()

    def push(self, status, *command):
        p = subprocess.run([TOOL, "push", "fixture", "--", *command], cwd=self.repo, env=self.env,
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, status, p)
        return p.stdout

    def test_submit_once_without_second_queue_entry(self):
        self.push(0, "true")
        self.assertTrue(self.git("ls-remote", "origin").startswith(self.git("rev-parse", "HEAD")))
        self.assertIn("Already pushed", self.push(0, "true"))
        self.assertEqual(len((self.root / "state/history.jsonl").read_text().splitlines()), 1)
        (self.repo / "draft").touch()
        self.push(75, "true")
        rows = (self.root / "state/push.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(r)["result"] for r in rows], ["pushed","unchanged","changed"])

    def test_no_destination_for_failure_or_mutation(self):
        self.push(1, "false")
        self.push(1, "touch", "edit")
        self.assertFalse(self.git("ls-remote", "origin"))

    def test_reject_default_branch(self):
        self.git("branch", "-m", "main")
        self.push(1, "true")
        self.assertFalse((self.root/"state/history.jsonl").exists())
        self.assertFalse(self.git("ls-remote", "origin"))
