import fcntl
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

RUNNER = Path(__file__).resolve().with_name("shared-run")


class SharedRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, SHARED_RUN_DIR=tmp.name)
        self.env.pop("SHARED_RUN", None)
        self.env.pop("SHARED_RUN_TRACE", None)
        self.env.pop("SHARED_RUN_ADMISSION_FD", None)
        self.env.pop("SHARED_RUN_WAITING_MS", None)

    def blockers(self, count, suffix="fifo.job"):
        tickets = []
        for i in range(count):
            path = self.root / f"{time.time_ns():020d}-{i}.{suffix}"
            stream = path.open("x")
            self.addCleanup(stream.close)
            fcntl.flock(stream, fcntl.LOCK_EX)
            tickets.append(path)
        return tickets

    def launch(self, *args, queued=False, fds=(), runner=RUNNER):
        proc = subprocess.Popen([str(runner), *args], env=self.env, text=True, pass_fds=fds,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.finish, proc)
        if queued:
            self.assertTrue(select.select([proc.stderr], [], [], 5)[0])
            self.assertIn("waiting", proc.stderr.readline())
        return proc

    def finish(self, proc):
        if proc.poll() is None:
            proc.terminate()
        proc.communicate(timeout=5)

    def rows(self):
        return [json.loads(line) for line in (self.root / "history.jsonl").read_text().splitlines()]

    def test_handoff_cap_and_cancellation(self):
        first, second = self.blockers(2, "job")
        cancel = self.launch("false", queued=True)
        next_job = self.launch("true", queued=True)
        cancel.terminate()
        self.assertEqual(cancel.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertIsNone(next_job.poll())
        first.unlink()
        self.assertEqual(next_job.wait(timeout=5), 0)
        self.assertEqual(list(self.root.glob("*.job")), [second])
        canceled, finished = self.rows()
        self.assertFalse(canceled["started"])
        self.assertTrue(finished["started"])
        self.assertEqual(finished["ahead"], 3)
        self.assertGreater(finished["wait_ms"], 0)

    def test_bounded_promotion(self):
        first, second, normal, last = self.blockers(4)
        fast = self.launch("--quick", "true", queued=True)
        other = self.launch("--quick", "true", queued=True)
        ordered = sorted(self.root.glob("*.job"))
        self.assertEqual(ordered[:3], [first, second, normal])
        self.assertTrue(ordered[3].name.endswith(".quick.job"))
        self.assertEqual(ordered[4], last)
        first.unlink()
        second.unlink()
        self.assertEqual(fast.wait(timeout=5), 0)
        self.assertIsNone(other.poll())
        normal.unlink()
        self.assertEqual(other.wait(timeout=5), 0)
        self.assertEqual([r["promoted"] for r in self.rows()], [True, False])

    def test_legacy_order_and_stale_ticket(self):
        tickets = self.blockers(4, "job")
        stale = self.root / "00000000000000000001-1.job"
        stale.touch()
        proc = self.launch("--quick", "true", queued=True)
        self.assertFalse(stale.exists())
        self.assertEqual(sorted(self.root.glob("*.job"))[:4], tickets)
        for t in tickets[:3]:
            t.unlink()
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertFalse(self.rows()[0]["promoted"])

    def test_status_reports_only_live_tickets_and_writes_no_history(self):
        self.blockers(3)
        status = self.launch("--status")
        output, errors = status.communicate(timeout=5)
        self.assertEqual(status.returncode, 0)
        self.assertFalse(errors)
        self.assertEqual([row.split()[0] for row in output.splitlines()], ["running", "running", "waiting"])
        self.assertFalse((self.root / "history.jsonl").exists())

    def test_private_timings_failure_and_nested(self):
        self.env["SHARED_RUN_TRACE"] = "f" * 32
        task = self.launch(str(RUNNER), "--quick", sys.executable, "-c", "raise SystemExit(7)")
        self.assertEqual(task.wait(timeout=5), 7)
        self.env["SHARED_RUN_TRACE"] = "secret"
        missing = self.launch("missing-program-secret")
        self.assertEqual(missing.wait(timeout=5), 127)
        first, second = self.rows()
        self.assertEqual(first["trace"], "f" * 32)
        self.assertEqual([first["exit"], second["exit"]], [7, 127])
        self.assertGreater(first["run_ms"], 0)
        self.assertNotIn("secret", str(second))
        self.assertNotIn(str(self.root), str(first))
        self.assertEqual((self.root / "history.jsonl").stat().st_mode & 0o077, 0)

    def test_running_cancellation_holds_slot_until_child_exits(self):
        self.blockers(1)
        ready = self.root / "ready"
        script = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(8)"
        proc = self.launch(sys.executable, "-c", script, str(ready))
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(ready.exists())
        queued = self.launch("true", queued=True)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 128 + signal.SIGTERM)
        self.assertEqual(queued.wait(timeout=5), 0)
        self.assertEqual(sorted(r["exit"] for r in self.rows()), [0, 143])


    def test_invalid_commands_rejected_before_full_queue(self):
        self.blockers(2)
        self.env["PATH"] = str(self.root)
        bad = self.root / "not-executable"
        bad.touch()
        for command in ("no-such-command", bad.name, str(self.root)):
            proc = self.launch("--quick", command)
            self.assertEqual(proc.wait(timeout=3), 127)
        self.assertEqual(len(list(self.root.glob("*.job"))), 2)
        self.assertFalse((self.root / "guard").exists())
        self.assertTrue(all(row["rejected"] == "command" and not row["started"]
                            for row in self.rows()))

    def test_wait_outside_both_slots_then_submit(self):
        ready = self.root / "artifact"
        waiter = self.launch("--wait-for", str(ready), "--wait-seconds", "5", "--", "true",
                             queued=True)
        time.sleep(.05)
        self.assertIsNone(waiter.poll())
        self.assertFalse((self.root / "guard").exists())
        ready.touch()
        self.assertEqual(waiter.wait(timeout=4), 0)
        row, = self.rows()
        self.assertTrue(row["started"])
        self.assertGreater(row["waiting_ms"], 0)
        self.assertEqual(row["ahead"], 0)

    def test_timeout_never_enters_the_queue(self):
        missing = self.root / "missing"
        proc = self.launch("--wait-for", str(missing), "--wait-seconds", "1", "false")
        self.assertEqual(proc.wait(timeout=3), 124)
        self.assertFalse((self.root / "guard").exists())
        row, = self.rows()
        self.assertFalse(row["started"])
        self.assertEqual(row["rejected"], "timeout")
        self.assertGreaterEqual(row["waiting_ms"], 1000)

    def test_explicit_check_delegates_before_ticket_without_shell(self):
        runner = self.root / "shared-run"
        runner.write_bytes(RUNNER.read_bytes())
        runner.chmod(0o700)
        tool = self.root / "dev-work"
        tool.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 23\n')
        tool.chmod(0o700)
        self.blockers(2)
        args = ["true", "--arg", "a b", "; echo unsafe"]
        proc = self.launch("--quick", "--check", "profile", "--reuse-seconds", "12",
                           "--", *args, runner=runner)
        output, _ = proc.communicate(timeout=3)
        self.assertEqual(proc.returncode, 23)
        self.assertEqual(output.splitlines(),
                         ["check", "--guard-queue", "--reuse-seconds", "12", "--quick",
                          "profile", "--", *args])
        self.assertFalse((self.root / "guard").exists())

    def test_invalid_controls_do_not_admit_work(self):
        for controls in (("--reuse-seconds", "60"), ("--wait-seconds", "1"),
                         ("--check", "", "--reuse-seconds", "5"),
                         ("--check", "profile", "--reuse-seconds", "3601")):
            self.assertEqual(self.launch(*controls, "true").wait(timeout=3), 2)
        self.env["SHARED_RUN"] = "nested"
        self.assertEqual(self.launch("--check", "profile", "true").wait(timeout=3), 2)
        self.assertEqual(self.launch("--wait-for", "file", "true").wait(timeout=3), 2)
        self.assertFalse((self.root / "guard").exists())

    def guarded(self, queued=False):
        parent, worker = socket.socketpair()
        self.addCleanup(parent.close)
        parent.settimeout(5)
        with worker:
            self.env["SHARED_RUN_ADMISSION_FD"] = str(worker.fileno())
            proc = self.launch("--admit-v1", "--quick", "--", "/bin/sh", "-c",
                               'test -z "$SHARED_RUN_ADMISSION_FD" && echo ran',
                               queued=queued, fds=(worker.fileno(),))
        return parent, proc

    def test_stale_inputs_do_not_start_child(self):
        first, _ = self.blockers(2)
        parent, proc = self.guarded(queued=True)
        self.assertFalse(select.select([parent], [], [], .1)[0])
        first.unlink()
        self.assertEqual(parent.recv(32), b"ready\n")
        parent.sendall(b"stale\n")
        output, _ = proc.communicate(timeout=3)
        self.assertEqual(proc.returncode, 75)
        self.assertEqual(output, "")
        row, = self.rows()
        self.assertFalse(row["started"])
        self.assertEqual(row["rejected"], "admission")

    def test_approval_required_and_not_inherited(self):
        parent, proc = self.guarded()
        self.assertEqual(parent.recv(32), b"ready\n")
        parent.sendall(b"go\n")
        self.assertEqual(parent.recv(32), b"start\n")
        output, _ = proc.communicate(timeout=3)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(output, "ran\n")
        self.assertTrue(self.rows()[0]["started"])

    def test_disconnect_and_missing_admission_fail_closed(self):
        self.assertEqual(self.launch("--admit-v1", "true").wait(timeout=3), 75)
        self.blockers(2)
        parent, proc = self.guarded(queued=True)
        parent.close()
        self.assertEqual(proc.wait(timeout=4), 75)
        self.assertEqual(len(list(self.root.glob("*.job"))), 2)
        self.assertFalse(self.rows()[0]["started"])
