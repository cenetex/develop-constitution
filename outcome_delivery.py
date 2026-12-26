"""Read deployment evidence from reviewed GitHub Actions job and step signatures."""
import base64
import concurrent.futures
import datetime as dt
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlencode


def _epoch(value):
    return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _utc(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Gap(Exception):
    pass


class GitHub:
    def __init__(self):
        self.remaining = 700
        self.lock = threading.Lock()

    def get(self, path):
        for attempt in range(3):
            with self.lock:
                if self.remaining <= 0:
                    raise Gap("request budget exhausted")
                self.remaining -= 1
            try:
                result = subprocess.run(["gh", "api", path], capture_output=True, timeout=35)
                if not result.returncode:
                    return json.loads(result.stdout)
                if b"rate limit" in result.stderr.lower() or b"HTTP 429" in result.stderr:
                    with self.lock:
                        self.remaining = 0
                    raise Gap("GitHub rate limit")
                if re.search(rb"HTTP 4\d\d", result.stderr):
                    raise Gap("GitHub access unavailable")
            except (subprocess.TimeoutExpired, ValueError):
                pass
            except OSError as exc:
                raise Gap("GitHub CLI unavailable") from exc
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise Gap("GitHub did not return usable data")

    def pages(self, path, key, **params):
        for number in range(1, 11):
            query = urlencode(dict(params, per_page=100, page=number))
            page = self.get(f"{path}?{query}")
            if not isinstance(page.get(key), list):
                raise Gap("incomplete GitHub response")
            yield from page[key]
            if number * 100 >= page["total_count"]:
                return
        raise Gap("over 1000 results, use a shorter window")


def _cards(app, deploy, environment):
    return (environment, deploy, f"Verify {app} readiness and persistence",
            f"Verify {app} card game")


RULES = {
    "verified-delivery.yml": {
        name: (env, "Deploy revision", "Verify deployed revision", "Verify live user path")
        for name, env in (("Deploy production", "production"), ("Deploy development", "dev"))
    },
    "deploy.yml": {
        "Deploy main to .dev": _cards("primary", "Roll out .dev", "dev"),
        "Deploy primary to Fly": _cards("primary", "Deploy primary Fly app", "production"),
        "Deploy Lonely Forest to Fly": _cards("Lonely Forest", "Deploy Lonely Forest", "production"),
    },
    "deploy-fly.yml": {
        "Launch or deploy app": ("production", "Deploy Fly app", "Check Fly health",
                                 "Check deployed revision and play")
    },
    "fly.yml": {
        "Deploy app": ("production", "Run flyctl deploy --image", "Verify production",
                       "Render every production screen")
    },
}
PLAY = "Verify deployed desktop and touch play"
STEPS = {s for rules in RULES.values() for spec in rules.values() for s in spec[1:]}


def _save(target, data):
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as handle:
        json.dump(data, handle)
    os.replace(handle.name, target)


def _evidence(api, cache, repo, run, attempt):
    sha, rid = run["head_sha"], run["id"]
    if not re.fullmatch("[0-9a-f]{40}", sha or ""):
        raise Gap("missing build revision")
    target = cache / f"v1-{int(rid)}-{int(attempt)}-{sha}.json"
    try:
        saved = json.loads(target.read_text())
        if isinstance(saved, dict) and all(isinstance(v, dict) for v in saved.values()):
            return saved
    except (FileNotFoundError, ValueError):
        pass
    jobs = {}
    path = f"repos/{repo}/actions/runs/{rid}/attempts/{attempt}/jobs"
    for job in api.pages(path, "jobs"):
        name = job["name"]
        rules = RULES[run["path"].split("/")[-1]]
        if name not in rules and not (name == PLAY and "Launch or deploy app" in rules):
            continue
        if name in jobs:
            raise Gap("ambiguous deployment job")
        if job.get("head_sha") != sha or job.get("run_attempt") != attempt:
            raise Gap("job revision or attempt mismatch")
        steps = {}
        for step in job.get("steps") or []:
            label = step["name"]
            if label.startswith("Run flyctl deploy --image "):
                label = "Run flyctl deploy --image"
            if label in STEPS:
                if label in steps:
                    raise Gap("ambiguous deployment step")
                steps[label] = [step["conclusion"], step.get("started_at"), step.get("completed_at")]
        jobs[name] = dict(id=job["id"], steps=steps, conclusion=job["conclusion"])
    if run["status"] == "completed" or attempt < run["run_attempt"]:
        _save(target, jobs)
    return jobs


def _runs(api, repo, since, until, workflow):
    created = f"{_utc(since - 86400)}..{_utc(until - 1)}"
    for run in api.pages(f"repos/{repo}/actions/workflows/{workflow}/runs", "workflow_runs", created=created):
        if run["event"] not in ("push", "workflow_dispatch", "workflow_run", "schedule", "release"):
            continue
        if _epoch(run["updated_at"]) < since or run["status"] not in ("completed", "in_progress"):
            continue
        if run["path"] == f".github/workflows/{workflow}":
            yield run


def _classify(repo, project, run, attempt, jobs):
    rules = RULES[run["path"].split("/")[-1]]
    for name, (environment, rollout, guard, check) in rules.items():
        job = jobs.get(name)
        if not job:
            continue
        deployment = job["steps"].get(rollout)
        if not deployment or deployment[0] not in ("success", "failure") or not deployment[2]:
            continue
        kind = "candidate"
        proof, stamp = job, deployment[2]
        if deployment[0] == "success":
            kind = "deployed"
            gate = job["steps"].get(guard)
            verification = jobs.get(PLAY) if name == "Launch or deploy app" else job
            live = verification["steps"].get(check) if verification else None
            order = list(job["steps"])
            if (gate and gate[0] == "success" and live and live[0] in ("success", "failure")
                    and order.index(rollout) < order.index(guard)
                    and (verification is not job or order.index(guard) < order.index(check))
                    and all((gate[1], gate[2], live[1], live[2]))
                    and stamp <= gate[1] <= gate[2] <= live[1] <= live[2]):
                kind = "verified" if live[0] == "success" else "failed"
                proof, stamp = verification, live[2]
        rid = run["id"]
        yield dict(project=project, time=_epoch(stamp), kind=kind, sha=run["head_sha"],
                   environment=environment, id=f"{rid}/{attempt}/{job['id']}",
                   url=f"https://github.com/{repo}/actions/runs/{rid}/job/{proof['id']}")


WORKFLOWS = {"deploy.yml": "Deploy", "fly.yml": "Fly Deploy", "deploy-fly.yml": "Deploy Fly App",
             "verified-delivery.yml": "Verified delivery"}


def _discover(api, repo):
    known, other = [], 0
    for workflow in api.pages(f"repos/{repo}/actions/workflows", "workflows"):
        path = workflow["path"].split("/")[-1]
        if (path in WORKFLOWS and workflow["name"] == WORKFLOWS[path]
                and workflow["path"] == f".github/workflows/{path}"):
            source = api.get(f"repos/{repo}/contents/{workflow['path']}")
            text = base64.b64decode(source.get("content", "")).decode("utf-8", "replace")
            labels = {line.split(":", 1)[1].strip().strip("\"'") for line in text.splitlines()
                      if line.strip().startswith(("name:", "- name:"))}
            if any({job, guard, live} <= labels for job, (_, _, guard, live) in RULES[path].items()):
                known.append(path)
                continue
        if re.search("deploy|release|publish|pages|fly", workflow["name"] + " " + path, re.I):
            other += 1
    return known, other


def collect(repos, since, until, cache):
    """Use step completion time, searching runs created from one day before the window."""
    if until <= since or not repos:
        return [], []
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    api = GitHub()
    warnings, events = set(), []
    uncovered = other = 0

    def discover(repo):
        try:
            return _discover(api, repo), None
        except Gap as exc:
            return ([], 0), str(exc)

    def scan(item):
        repo, filename = item
        try:
            return [(repo, r) for r in _runs(api, repo, since, until, filename)], None
        except Gap as exc:
            return [], str(exc)

    def analyze(item):
        repo, run = item
        found = []
        try:
            previous = {}
            for attempt in range(1, run["run_attempt"] + 1):
                jobs = _evidence(api, cache, repo, run, attempt)
                if PLAY in jobs and "Launch or deploy app" not in jobs:
                    jobs = {**previous, **jobs}
                previous = jobs
                found.extend(_classify(repo, repos[repo], run, attempt, jobs))
            return found, None
        except Gap as exc:
            return found, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        workflows, runs, coverage = [], [], {}
        for repo, ((filenames, count), error) in zip(repos, pool.map(discover, repos)):
            if error:
                warnings.add(f"{repos[repo]} workflow discovery: {error}")
            uncovered += not filenames
            other += count
            if filenames:
                coverage[repos[repo]] = sorted(filenames)
            workflows.extend((repo, name) for name in filenames)
        _save(cache / "coverage.json", dict(sorted(coverage.items())))
        for (repo, _), (rows, error) in zip(workflows, pool.map(scan, workflows)):
            if error:
                warnings.add(f"{repos[repo]} run list: {error}")
            runs.extend(rows)
        for (repo, _), (rows, error) in zip(runs, pool.map(analyze, runs)):
            if error:
                warnings.add(f"{repos[repo]} job evidence: {error}")
            events.extend(row for row in rows if since <= row["time"] < until)
    if uncovered or other:
        warnings.add(f"Actions coverage: {uncovered}/{len(repos)} repos without a reviewed workflow, "
                     f"{other} other potential release workflows excluded")
    if runs and not events:
        warnings.add("Reviewed workflows yielded no matching deployment evidence")
    distinct = {}
    for row in sorted(events, key=lambda e: (e["time"], e["id"])):
        key = (row["project"], row["sha"], row["environment"], row["kind"])
        distinct.setdefault(key, row)
    return list(distinct.values()), sorted(warnings)
