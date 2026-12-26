"""Pair a successful GitHub Pages deployment with a fresh check of its public user path."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

SITES = {
    "atimics/autoforwarder": "downloads",
    "atimics/ratipaint": "editor",
    "atimics/nsrl": "sampler",
    "cenetex/deep-claim": "arcade",
    "cenetex/agent": "benchmarks",
}


def api(path, binary=False):
    args = ["gh", "api", "--hostname", "github.com", path]
    if binary:
        args.extend(["-H", "Accept: application/octet-stream"])
    raw = subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=30)
    return raw if binary else json.loads(raw)


def deployment(repo):
    endpoint = f"repos/{repo}/deployments"
    row = api(endpoint + "?environment=github-pages&per_page=1")[0]
    status = api(f"{endpoint}/{int(row['id'])}/statuses?per_page=1")[0]
    if status["state"] != "success" or not re.fullmatch("[0-9a-f]{40}", row["sha"]):
        raise ValueError("no successful current deployment")
    owner, project = repo.split("/")
    url = f"https://{owner}.github.io/{project}/"
    if status["environment_url"].rstrip("/").lower() != url.rstrip("/").lower():
        raise ValueError("unexpected environment URL")
    return row["sha"], url


def packages(repo):
    release = api(f"repos/{repo}/releases/latest")
    assets = {a["name"]: a for a in release["assets"]}
    ident = int(assets["SHA256SUMS.txt"]["id"])
    checksums = api(f"repos/{repo}/releases/assets/{ident}", binary=True).decode()
    for os_name in ("linux", "macos", "windows"):
        name = f"Ares-{os_name}.zip"
        asset = assets[name]
        digest = asset.get("digest") or ""
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest) or asset["size"] <= 0:
            raise ValueError("invalid release metadata")
        if not any(line.startswith(digest[7:] + " ") and line.endswith(name)
                   for line in checksums.splitlines()):
            raise ValueError("unmatched release checksum")
    return release["tag_name"]


def probe(targets):
    result = subprocess.run(["node", str(Path(__file__).with_suffix(".cjs"))],
                            input=json.dumps(targets), text=True, capture_output=True,
                            timeout=90 * len(targets) + 30, check=True)
    return json.loads(result.stdout)


def collect(root, repos, since, until, cache):
    cache.mkdir(exist_ok=True, parents=True)
    file = cache / "pages.json"
    previous = json.loads(file.read_text()) if file.exists() else {}
    targets, events, gaps = {}, [], []
    errors = (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError)
    for repo, project in repos.items():
        surface = SITES.get(repo.lower())
        if not surface:
            continue
        try:
            sha, url = deployment(repo)
            tag = packages(repo) if surface == "downloads" else None
            targets[repo] = dict(surface=surface, sha=sha, url=url, tag=tag)
        except errors:
            gaps.append(f"{project} · cannot confirm the published Pages revision or release assets")
    if not targets:
        return events, gaps
    try:
        outcomes = probe(targets)
    except errors:
        return [], gaps + ["Pages · browser runtime unavailable or incomplete"]
    for repo, target in targets.items():
        result = outcomes.get(repo)
        project = repos[repo]
        if result != "fail" and not re.fullmatch("[0-9a-f]{64}", result or ""):
            gaps.append(f"{project} · live Pages check unavailable")
            continue
        sha = target["sha"]
        try:
            if deployment(repo) != (sha, target["url"]):
                raise ValueError()
        except errors:
            gaps.append(f"{project} · Pages revision changed or could not be reconfirmed")
            continue
        kind = "failed"
        if result != "fail":
            builds = previous.setdefault(repo, {})
            kind = "verified" if builds and result not in builds and sha not in builds.values() else "observed"
            builds[result] = sha
        events.append(dict(project=project, kind=kind, environment="production", time=until-1,
                           sha=sha, id=f"pages-{repo}-{sha}-{until}", url=target["url"],
                           surface=target["surface"]))
    with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as handle:
        json.dump(previous, handle)
    os.replace(handle.name, file)
    return events, gaps
