from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).with_name("dev-work").resolve()


class Workspace(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name).resolve()
        self.repo = self.temp / "example"
        self.repo.mkdir()
        self.env = {**os.environ, "PATH": f"{self.temp}:{os.environ['PATH']}",
                    "SHARED_RUN_DIR": str(self.temp / "state"),
                    "CODEX_HOME": str(self.temp), "GIT_CONFIG_GLOBAL": os.devnull}
        for key in ("SHARED_RUN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/test/project.git")
        (self.repo / "example").write_text("base")
        self.git("add", "example")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.org",
                 "commit", "-qm", "base")
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/HEAD", head)
        pr = dict(number=42, headRefName="feature", headRefOid=head, baseRefName="main",
                  files=dict(totalCount=1, nodes=[dict(path="src/a b")]))
        repo = dict(defaultBranchRef=dict(name="main", target=dict(oid=head, statusCheckRollup=None)),
                    pullRequests=dict(totalCount=1, nodes=[pr]))
        self.stub("gh", "echo '" + json.dumps(dict(data=dict(repository=repo))) + "'")
        self.stub("shared-run", 'exec "$@"')

    def stub(self, name, body):
        path = self.temp / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env,
                                       text=True).strip()

    def invoke(self, *args, cwd=None, expected=0):
        process = subprocess.run([TOOL, *args], cwd=cwd or self.repo, env=self.env,
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, expected, process)
        return process.stdout

    def test_overlap_dirty_main_and_duplicate_branch(self):
        (self.repo / "example").write_text("someone else's change")
        report = self.invoke("start", "fix", "src")
        self.assertIn("overlap src/a b", report)
        other = self.temp / ".worktrees/example/fix"
        self.assertEqual((other / "example").read_text(), "base")
        self.assertIn("Local overlap: codex/fix", self.invoke("inspect", "src/sub"))
        self.assertNotIn("Local overlap:", self.invoke("inspect", "src2"))
        self.invoke("start", "fix", "src", expected=1)
        self.assertEqual((self.repo / "example").read_text(), "someone else's change")
        self.assertIn("Local overlap: main", self.invoke("inspect", "example", cwd=other))

    def test_offline_is_explicit(self):
        self.stub("gh", "exit 1")
        self.invoke("inspect", expected=1)
        self.assertIn("remote checks unknown", self.invoke("inspect", "--offline"))
        self.invoke("start", "fail", expected=1)
        self.assertFalse((self.temp / ".worktrees").exists())

    def test_concurrent_failures_shared_across_checkouts_only_while_running(self):
        self.invoke("start", "other")
        log = self.temp / "runs"
        script = 'import pathlib,sys,time; print("ready",flush=True); '+ \
                 'pathlib.Path(sys.argv[1]).open("a").write("x"); time.sleep(.5); sys.exit(7)'
        args = ["check", "same", "--", sys.executable, "-c", script, str(log)]
        with subprocess.Popen([TOOL, *args], cwd=self.repo, env=self.env, text=True,
                              stdout=subprocess.PIPE) as process:
            self.assertIn("Running check", process.stdout.readline())
            self.assertEqual(process.stdout.readline().strip(), "ready")
            other = self.temp / ".worktrees/example/other"
            self.assertIn("Joining", self.invoke(*args, cwd=other, expected=7))
            self.assertEqual(process.wait(timeout=5), 7)
        self.assertEqual(log.read_text(), "x")
        self.assertIn("Running check", self.invoke(*args, expected=7))
        self.assertEqual(log.read_text(), "xx")

    def test_runner_options_are_not_checks(self):
        for flag in ("--help", "--status"):
            self.invoke("check", "profile", "--", flag, expected=1)

    def test_existing_remote_branch(self):
        self.stub("gh", """echo '{"data":{"repository":{"existing":{"name":"codex/busy"}}}}'""")
        self.invoke("start", "busy", expected=1)
        self.assertFalse((self.temp / ".worktrees").exists())

    def test_dirty_checks_and_changed_inputs(self):
        self.invoke("check", "profile", "--", "touch", "changed", expected=1)
        self.assertIn("independently", self.invoke("check", "profile", "--", "true"))

    def test_usage_is_cumulative_per_thread(self):
        with closing(sqlite3.connect(self.temp / "state_5.sqlite")) as db, db:
            db.execute("create table threads(id,source,thread_source,rollout_path)")
            for name, parent in [("root", None), ("child", "root"), ("other", "unrelated")]:
                path = self.temp / name
                info = dict(total_token_usage=dict(input_tokens=100, cached_input_tokens=80,
                                                   output_tokens=4))
                event = dict(type="event_msg", payload=dict(type="token_count", info=info))
                path.write_text((json.dumps(event) + "\n") * 2 + "x" * 70000)
                source = dict(subagent=dict(thread_spawn=dict(parent_thread_id=parent)))
                db.execute("insert into threads values(?,?,?,?)", (name, json.dumps(source),
                           "subagent" if parent else "user", str(path)))
        metrics = json.loads(self.invoke("measure", "root"))
        self.assertEqual((metrics["uncached_input_tokens"], metrics["output_tokens"]), (40, 8))
        self.assertEqual(json.loads(self.invoke("measure", "root", "--solo"))["input_tokens"], 100)
        (self.temp / "child").unlink()
        self.assertEqual(json.loads(self.invoke("measure", "root", expected=1))["missing_usage"], 1)


if __name__ == "__main__":
    unittest.main()
