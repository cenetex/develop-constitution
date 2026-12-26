"""Read-only live checks. A first sighting cannot establish when a rollout happened."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

from outcome_delivery import Gap, GitHub, _save

ARC = "anima-research/animachat"
SITES = {"staging": "https://arcstaging.animalabs.ai/login",
         "production-a": "https://arc.animalabs.ai/login",
         "production-b": "https://arc.at-hub.com/login"}


def execute(*args, timeout=60):
    return subprocess.run(args, text=True, errors="replace", capture_output=True,
                          timeout=timeout, check=True).stdout


def assets(log):
    clean = re.sub(r"\x1b\[[0-9;]*m", "", log)
    found = set(re.findall(r"dist(/assets/index-[\w-]+\.(?:js|css))\s", clean))
    if len(found) != 2 or {Path(f).suffix for f in found} != {".js", ".css"}:
        raise Gap("deployment lacks an unambiguous frontend asset pair")
    return found


def arc_jobs(api):
    path = f"repos/{ARC}/actions"
    runs = api.get(path + "/workflows/deploy-site.yml/runs?per_page=30")
    jobs = {}
    for run in runs["workflow_runs"]:
        if run["event"] not in ("push", "workflow_dispatch"):
            continue
        if run["event"] == "push":
            branch = run["head_branch"]
            expected = {"staging"} if branch == "main" else {"production-a", "production-b"}
            if expected <= jobs.keys():
                continue
        details = api.get(f"{path}/runs/{run['id']}/jobs?per_page=100")
        for job in details["jobs"]:
            for site in SITES:
                if job["name"] == f"deploy ({site})" and site not in jobs:
                    required = {"Copy files to server", "Install dependencies and start service"}
                    passed = {s["name"] for s in job["steps"] if s["conclusion"] == "success"}
                    jobs[site] = job if (job["conclusion"] == "success" and required <= passed
                                         and job["head_sha"] == run["head_sha"]) else None
        if jobs.keys() == SITES.keys():
            break
    return jobs


def check_arc(jobs, sites, probes):
    revisions, identifiers = set(), set()
    passed = True
    for site in sites:
        job = jobs.get(site)
        if not job:
            raise Gap("no current successful deployment job")
        revisions.add(job["head_sha"])
        log = execute("gh", "api", "--hostname", "github.com",
                      f"repos/{ARC}/actions/jobs/{int(job['id'])}/logs", "--allow-escape-sequences")
        expected = assets(log)
        if set(probes[site]["assets"]) != expected:
            raise Gap("served JS/CSS do not match the deployment log")
        identifiers.update(expected)
        passed &= probes[site]["ok"] is True
    if len(revisions) != 1:
        raise Gap("production hosts disagree on revision")
    return revisions.pop(), sorted(identifiers), passed, SITES[sites[0]]


PAPER = """
import contextlib, hashlib, io, json, pathlib, runpy, sys
root, package, expected = sys.argv[1:]
runtime = pathlib.Path(root) / "runtime"
files = {}
for path in (runtime / package).rglob("*.py"):
    content = path.read_bytes()
    prefix = ("blob %d" % len(content)).encode() + bytes(1)
    files[str(path.relative_to(runtime))] = hashlib.sha1(prefix + content).hexdigest()
if hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != expected:
    sys.exit("source mismatch")
def read_only(event, args):
    if event == "sqlite3.connect" and not str(args[0]).endswith("?mode=ro"):
        raise PermissionError("read-only paper reports only")
    if event == "open" and args[2] & 3:
        raise PermissionError("read-only paper reports only")
sys.addaudithook(read_only)
sys.path.insert(0, str(runtime))
accounts = pathlib.Path(root) / "accounts"
sys.argv = ["compare", "--json"]
for name in ("original", "confirmed", "volatility"):
    sys.argv += ["--db" if name == "original" else "--" + name, str(accounts / (name + ".sqlite"))]
try:
    with contextlib.redirect_stdout(io.StringIO()) as output:
        runpy.run_module(package + ".trend_compare", run_name="__main__")
    report = json.loads(output.getvalue())
    ok = (set(report["accounts"]) == {"original", "confirmed", "volatility"}
          and report["matched_observations"] > 0 and report["coverage"]["matched_minutes"] > 0
          and (report["phase"] == "finished" or 0 <= report["age_seconds"] <= 600))
except (KeyError, TypeError, ValueError, SystemExit):
    ok = False
print("comparison passed" if ok else "comparison invalid")
"""


def check_paper(api, config):
    repo, package = config["repo"], config["package"]
    sha = api.get(f"repos/{repo}/commits/main")["sha"]
    tree = api.get(f"repos/{repo}/git/trees/{sha}?recursive=1")
    files = {r["path"]: r["sha"] for r in tree["tree"]
             if r["path"].startswith(package + "/") and r["path"].endswith(".py")}
    if (tree["truncated"] or package + "/trend_compare.py" not in files
            or not re.fullmatch(r"[a-zA-Z_]\w*", package)):
        raise Gap("missing paper comparison source")
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    command = shlex.join(["python", "-I", "-B", "-c", PAPER, config["folder"], package, digest])
    output = execute("fly", "ssh", "console", "--app", config["app"], "--machine", config["machine"],
                     "-C", command).strip()
    if output not in ("comparison passed", "comparison invalid"):
        raise Gap("paper comparison unavailable")
    return sha, digest, output == "comparison passed", f"https://github.com/{repo}/commit/{sha}"


def observe(cache, project, environment, when, result):
    sha, fingerprint, passed, url = result
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise Gap("invalid live revision")
    key = hashlib.sha256(json.dumps([project, environment]).encode()).hexdigest()
    path = cache / (key + ".json")
    state = json.loads(path.read_text()) if path.exists() else {}
    kind = "observed" if passed else "failed"
    if passed:
        if (state and sha not in state["revisions"] and fingerprint not in state["builds"]):
            kind = "verified"
        if sha not in state.setdefault("revisions", []):
            state["revisions"].append(sha)
        if fingerprint not in state.setdefault("builds", []):
            state["builds"].append(fingerprint)
        _save(path, state)
    return dict(project=project, time=when, kind=kind, sha=sha, environment=environment,
                url=url, id=f"site/{environment}/{sha}/{when}")


def collect(root, repos, since, until, cache):
    events, warnings = [], []
    if since >= until or abs(time.time() - until) > 3600:
        return [], ["Live site checks require a current scan"] if repos else []
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    api = GitHub()
    config = root / "output" / "delivery-metrics" / "paper-site.json"
    errors = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, Gap)
    if ARC in repos:
        project = repos[ARC]
        try:
            jobs = arc_jobs(api)
            node = ["node", str(Path(__file__).with_suffix(".cjs")), str(root / project), *SITES.values()]
            output = execute(*([] if os.getenv("SHARED_RUN") else ["shared-run"]), *node, timeout=None)
            probes = dict(zip(SITES, map(json.loads, output.splitlines())))
            for env, sites in [("dev", ["staging"]), ("production", ["production-a", "production-b"])]:
                try:
                    result = check_arc(jobs, sites, probes)
                    events.append(observe(cache, project, env, until - 1, result))
                except errors as exc:
                    reason = str(exc) if isinstance(exc, Gap) else "deployment log or browser data unavailable"
                    warnings.append(f"{project} {env}: {reason}")
        except errors:
            warnings.append(f"{project}: check GitHub deployment access, shared-run and Playwright")
    if config.is_file():
        try:
            settings = json.loads(config.read_text())
            project = repos[settings["repo"]]
            result = check_paper(api, settings)
            events.append(observe(cache, project, "paper", until - 1, result))
        except errors:
            warnings.append("Paper check unavailable. Confirm Fly access, worker revision and read-only report.")
    return events, warnings
