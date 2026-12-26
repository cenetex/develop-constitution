"""Collect numeric GitHub Agent attempt records from the private artifact store."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path


RECORD = re.compile(
    r"tasks/([\w.-]+/[\w.-]+)/(task_[\w-]+)/"
    r"(?:((?:review-)?metadata\.json|(?:agent|review)\.log)|usage-(task|review)-([1-9]\d*)\.json)"
)
FIELDS = ("start", "end", "input", "cached", "output")


class Unavailable(Exception):
    pass


def _aws(*args):
    try:
        proc = subprocess.run(
            ["aws", *args, "--region", "us-east-1", "--no-cli-pager"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
            env=dict(os.environ, AWS_CLI_AUTO_PROMPT="off", AWS_EC2_METADATA_DISABLED="true"),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable("AWS CLI unavailable or timed out") from error
    if proc.returncode:
        if b"expired" in proc.stderr.lower():
            raise Unavailable("AWS session expired")
        raise Unavailable("AWS read failed or access is unavailable")
    try:
        return json.loads(proc.stdout)
    except ValueError as error:
        raise Unavailable("invalid AWS response") from error


def _list():
    bucket = os.getenv("GITHUB_AGENT_ARTIFACTS_BUCKET") or _aws(
        "cloudformation", "describe-stacks", "--stack-name", "GitHubAgentStack",
        "--query", "Stacks[0].Outputs[?OutputKey=='ArtifactsBucket'].OutputValue | [0]", "--output", "json",
    )
    if not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise Unavailable("private artifact bucket not found")
    items = _aws(
        "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", "tasks/",
        "--query", "Contents[?contains(Key, '/usage-') || ends_with(Key, 'metadata.json')"
        " || ends_with(Key, '.log')].[Key, LastModified, ETag, Size]", "--output", "json",
    )
    return bucket, items or []


def _validated(record):
    if not isinstance(record, dict) or record.get("version") != 1:
        raise ValueError()
    if any(type(record.get(k)) is not int or record[k] < 0 for k in FIELDS):
        raise ValueError()
    if record["start"] > record["end"] or record["cached"] > record["input"]:
        raise ValueError()
    if not record["input"] and not record["output"]:
        raise ValueError()
    return dict(version=1, **{k: record[k] for k in FIELDS})


def _read(cache, bucket, key, etag):
    digest = hashlib.sha256(json.dumps([bucket, key, etag]).encode()).hexdigest()
    path = cache / (digest + ".json")
    if etag and path.is_file():
        try:
            return _validated(json.loads(path.read_bytes()))
        except (OSError, ValueError):
            pass
    record = _validated(_aws("s3", "cp", f"s3://{bucket}/{key}", "-", "--only-show-errors"))
    if etag:
        with tempfile.NamedTemporaryFile("w", dir=cache, delete=False) as stream:
            json.dump(record, stream)
        os.replace(stream.name, path)
    return record


def collect(root: Path, repos: dict, since: int, until: int, cache: Path):
    try:
        bucket, items = _list()
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    except Unavailable as error:
        return [], [f"GitHub Agent usage unavailable ({error})"]
    except OSError:
        return [], ["GitHub Agent cache unavailable"]

    projects = {repo.casefold(): name for repo, name in repos.items()}
    observed, metered, seen = set(), set(), set()
    samples, issues = [], Counter()
    for key, changed, etag, size in items:
        match = RECORD.fullmatch(key)
        if not match:
            continue
        repo, task, legacy, kind, attempt = match.groups()
        project = projects.get(repo.casefold())
        if not project:
            continue
        modified = int(datetime.fromisoformat(changed.replace("Z", "+00:00")).timestamp())
        identity = project, task
        if legacy:
            if since <= modified < until:
                observed.add(identity)
            continue
        if modified < since or (identity, kind, attempt) in seen:
            continue
        seen.add((identity, kind, attempt))
        metered.add(identity)
        try:
            if not 0 < size <= 1024:
                raise ValueError()
            record = _read(cache, bucket, key, etag)
        except ValueError:
            if modified < until:
                issues["attempts with missing or invalid token counters"] += 1
            continue
        except (Unavailable, OSError):
            issues["attempt records unreadable"] += 1
            continue
        if since <= record["end"] < until:
            samples.append(dict(project=project, agent="github-agent-" + kind,
                                start=max(since, record["start"]),
                                **{k: record[k] for k in FIELDS[1:]}))
    missing = observed - metered
    if missing:
        issues["task prefixes with activity but no usage record"] = len(missing)
    warnings = [f"GitHub Agent had {n} {problem}" for problem, n in sorted(issues.items())]
    return sorted(samples, key=lambda sample: sample["end"]), warnings
