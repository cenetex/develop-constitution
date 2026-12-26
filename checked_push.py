"""Explicit branch-only pushes guarded by the local check and the original revision."""
import json
import os
import re
import subprocess
import time

from check_reuse import check, git, metrics_dir


def outcome(reason, code):
    try:
        path = metrics_dir()
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path / "push.jsonl", flags, 0o600), "w") as f:
            f.write(json.dumps(dict(time=int(time.time()), result=reason)) + "\n")
    except OSError:
        pass
    return code


def identity():
    ref = git("symbolic-ref", "--quiet", "HEAD").strip().decode()
    if not re.fullmatch(r"refs/heads/codex/[\w./-]+", ref):
        raise ValueError("use a codex/ task branch for a checked push")
    urls = git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1:
        raise ValueError("expected exactly one origin push destination")
    return ref, git("rev-parse", "HEAD").strip().decode(), urls[0]


def push(args):
    args.guard_queue = True
    if not args.command or args.command[0].startswith("-") or os.getenv("SHARED_RUN"):
        raise ValueError("run dev-work push PROFILE -- COMMAND outside shared-run")
    if git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        print("Local edits. Commit the intended changes before a checked push.")
        return outcome("changed", 75)
    initial = identity()
    ref, sha, url = initial
    if git("remote", "get-url", "origin").strip() != url:
        raise ValueError("check origin fetch and push destinations")
    remote = git("ls-remote", "--refs", "origin", ref).split()
    if remote and remote != [sha.encode(), ref.encode()]:
        if len(remote) != 2 or remote[1] != ref.encode() or not re.fullmatch(b"[a-f0-9]{40}", remote[0]):
            raise ValueError("cannot verify remote branch")
        if subprocess.call(["git", "merge-base", "--is-ancestor", remote[0].decode(), sha]):
            print("Fetch and reconcile the remote task branch before testing.")
            return outcome("diverged", 75)
    if remote and remote[0] == sha.encode():
        print("Already pushed. No tests ran. Inspect existing CI with dev-work ready.")
        return outcome("unchanged", 0)
    status = check(args)
    if status:
        print("Check incomplete or failed. Nothing pushed.")
        return outcome("withheld", status)
    if initial != identity() or git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        print("Branch or inputs changed after testing. Nothing pushed.")
        return outcome("changed", 75)
    result = subprocess.call(["git", "-c", "push.followTags=false", "push", "origin", sha + ":" + ref])
    return outcome("failed" if result else "pushed", result)
