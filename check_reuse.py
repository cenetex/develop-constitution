"""Share deterministic local checks only while their input evidence matches."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import uuid


def metrics_dir():
    return Path(os.getenv("SHARED_RUN_DIR") or Path.home() / ".cache/shared-run")


def runtime(trace, status):
    try:
        with (metrics_dir() / "history.jsonl").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 65536))
            for line in reversed(stream.readlines()):
                if trace.encode() not in line:
                    continue
                row = json.loads(line)
                if (row.get("trace") == trace and row.get("started") and row.get("exit") == status
                        and type(row.get("run_ms")) is int and row["run_ms"] >= 0):
                    return row["run_ms"]
    except (OSError, ValueError, AttributeError):
        pass


def record(start, action, status, saved=None):
    row = dict(time=int(time.time()), action=action, status=status,
               elapsed_ms=round((time.monotonic() - start) * 1000), saved_ms=saved)
    try:
        metrics_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        with os.fdopen(os.open(metrics_dir() / "checks.jsonl", flags, 0o600), "w") as out:
            out.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        pass
    return status


def git(*args):
    return subprocess.check_output(["git", "--no-optional-locks", *args])


def stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def ignored(root):
    entries = git("ls-files", "--others", "--ignored", "--exclude-standard", "--directory",
                  "--full-name", "-z", "--", ":/").split(b"\0")
    pending = [root / os.fsdecode(item) for item in entries if item]
    result = {}
    while pending:
        if len(result) + len(pending) > 1024:
            return None
        path = pending.pop()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            return None
        result[str(path.relative_to(root))] = stamp(path)
        if path.is_dir():
            with os.scandir(path) as entries:
                for child in entries:
                    pending.append(Path(child.path))
                    if len(pending) > 1024:
                        return None
    return result


def inputs(args, root):
    status = git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal",
                 "--ignore-submodules=none").split(b"\0")
    if any(line and not line.startswith(b"# ") for line in status):
        return None, False
    revision = status[0].removeprefix(b"# branch.oid ").decode()
    executable = shutil.which(args.command[0])
    if not executable or revision == "(initial)":
        return None, False
    if any(not row.startswith(b"H ") for row in git("ls-files", "-v", "-z", "--", ":/").split(b"\0") if row):
        return None, False
    bookkeeping = {"PWD", "OLDPWD", "_", "SHLVL", "SHARED_RUN_TRACE",
                   "SHARED_RUN_WAITING_MS", "SHARED_RUN_ADMISSION_FD"}
    env = {k: v for k, v in os.environ.items() if k not in bookkeeping}
    try:
        deps = ignored(root)
        binary = stamp(Path(executable))
    except OSError:
        return None, False
    key = [revision, str(Path.cwd().relative_to(root)), args.profile, args.command, env, binary, deps]
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest(), deps is not None


def read(handle):
    handle.seek(0)
    try:
        value = json.load(handle)
        return value if type(value) is dict else {}
    except ValueError:
        return {}


def publish(handle, row):
    handle.seek(0)
    handle.truncate()
    json.dump(row, handle)
    handle.flush()


def fresh(previous, seconds):
    age = time.time_ns() - previous["finished"] if type(previous.get("finished")) is int else -1
    return (type(previous.get("ttl")) is int and type(previous.get("status")) is int
            and previous["status"] == 0 and 0 <= age < min(seconds, previous["ttl"]) * 10**9)


def join(lock, directory, token):
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        return None
    try:
        partner = (directory / token).open()
    except FileNotFoundError:
        return None
    with partner:
        try:
            fcntl.flock(partner, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            fcntl.flock(lock, fcntl.LOCK_UN)
            print("Joining identical check", token, flush=True)
            fcntl.flock(partner, fcntl.LOCK_SH)
            return read(partner)


def admitted(command, env, current):
    client, peer = socket.socketpair()
    with client, peer:
        env["SHARED_RUN_ADMISSION_FD"] = str(peer.fileno())
        with subprocess.Popen(command, env=env, pass_fds=(peer.fileno(),)) as runner:
            peer.close()
            accepted = False
            try:
                with client.makefile("rb") as incoming:
                    if incoming.readline(16) == b"ready\n":
                        if current():
                            client.sendall(b"go\n")
                            accepted = incoming.readline(16) == b"start\n"
                        else:
                            client.sendall(b"stale\n")
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            except KeyboardInterrupt:
                runner.terminate()
                raise
            finally:
                client.close()
            status = runner.wait()
            return status if accepted else None


def check(args):
    start = time.monotonic()
    if not args.command or args.command[0].startswith("-") or os.getenv("SHARED_RUN"):
        raise ValueError("run dev-work check PROFILE -- COMMAND outside shared-run")
    if not 0 <= args.reuse_seconds <= 3600:
        raise ValueError("reuse must be between 0 and 3600 seconds")
    guarded = getattr(args, "guard_queue", False)
    command = ["shared-run"]
    if guarded:
        command.append("--admit-v1")
    if getattr(args, "quick", False):
        command.append("--quick")
    if guarded:
        command.append("--")
    command.extend(args.command)
    common, top = git("rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel").splitlines()
    root = Path(os.fsdecode(top)).resolve()
    key, cacheable = inputs(args, root)

    def stale():
        print("Stale or unverified check. Rerun with current, clean inputs.", flush=True)
        return record(start, "stale", 75)

    def independent():
        if guarded:
            return stale()
        print("Local edits or uncertain inputs. Running independently.", flush=True)
        return record(start, "executed", subprocess.call(command))

    if not key:
        return independent()
    seconds = args.reuse_seconds if cacheable else 0
    if args.reuse_seconds and not cacheable:
        print("Ignored inputs exceed reuse coverage. Only active checks can be joined.", flush=True)
    directory = Path(os.fsdecode(common)) / "dev-work-checks"
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / key).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read(lock)
        if fresh(previous, seconds):
            fcntl.flock(lock, fcntl.LOCK_UN)
            if inputs(args, root)[0] != key:
                return independent()
            print("Reusing successful check", flush=True)
            return record(start, "reused", 0, previous.get("run_ms"))
        row = join(lock, directory, previous.get("running"))
        if row is not None:
            if row.get("stale"):
                return stale()
            if type(row.get("status")) is int and inputs(args, root)[0] == key:
                print("Shared check exit", row["status"])
                return record(start, "joined", row["status"], row.get("run_ms"))
            return independent()

        run = directory / uuid.uuid4().hex
        with run.open("x+") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            publish(lock, dict(running=run.name))
            fcntl.flock(lock, fcntl.LOCK_UN)
            try:
                print("Running check", run.name, flush=True)
                env = dict(os.environ, SHARED_RUN_TRACE=run.name)
                if guarded:
                    status = admitted(command, env, lambda: inputs(args, root)[0] == key)
                    if status is None:
                        publish(owner, {"stale": True})
                        return stale()
                else:
                    status = subprocess.call(command, env=env)
                if status < 0:
                    status = 128 - status
                if inputs(args, root)[0] != key:
                    print("Inputs changed. Result invalid.")
                    status = status or 1
                elif status < 128:
                    row = dict(status=status, run_ms=runtime(run.name, status))
                    publish(owner, row)
                    if seconds and not status:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        publish(lock, dict(row, ttl=seconds, finished=time.time_ns()))
                return record(start, "executed", status)
            finally:
                run.unlink(missing_ok=True)
