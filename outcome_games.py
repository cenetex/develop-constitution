"""Watch the public web clients. Bind each browser result to the bytes it loaded."""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request

ROUTES = {
    "moth": {"fly": "https://moth-lanterns.fly.dev/",
             "itch": "https://ratimics.itch.io/moth",
             "blazium": "https://ratimics.blazium.games/moth"},
    "crownless2": {"journey": "https://play.crownless.ca/"},
}


def _read(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.url != url or response.headers.get_content_type() != "text/html":
            raise ValueError("unexpected game page")
        body = response.read(2**20)
        if not body or len(body) == 2**20:
            raise ValueError("unexpected page size")
        return body


def _fingerprint(host, url):
    page = _read(url)
    if host == "itch":
        frame = re.search(r'https://html-classic\.itch\.zone/html/\d+/index\.html(?:\?v=\d+)?',
                          html.unescape(page.decode()))
        if not frame:
            raise ValueError("missing game frame")
        page = _read(frame[0])
    if host == "blazium":
        # The storefront embeds a changing request nonce. Track the published web packages.
        packages = sorted(set(re.findall(rb'[a-f0-9]{64}|\d+\.\d+\.\d+ web/wasm32', page)))
        if not packages or not any(b"web/wasm32" in item for item in packages):
            raise ValueError("missing web package")
        page = b"\n".join(packages)
    if host == "journey" and not re.search(rb"const buildId='[0-9a-f]{64}'", page):
        raise ValueError("missing web build id")
    return hashlib.sha256(page).hexdigest()


def _play(host, url, marker):
    module = os.environ.get("CC_PLAYWRIGHT_MODULE", "")
    if not Path(module).is_absolute():
        raise ValueError("trusted Playwright install required")
    script = Path(__file__).resolve().with_suffix(".cjs")
    result = subprocess.run(["node", str(script), host, url, marker],
                            cwd=script.parent, capture_output=True, timeout=140)
    if result.returncode:
        raise ValueError("browser unavailable")
    return json.loads(result.stdout)


def collect(root, repos, since, until, cache):
    """Reuse earlier proof on unchanged assets, and verify changes on the live page."""
    now = int(time.time())
    stamp = min(until - 1, now)
    if since > stamp or until < now:
        return [], []
    target = cache / "games.json"
    try:
        state = json.loads(target.read_text())
        if not isinstance(state, dict):
            state = {}
    except (FileNotFoundError, ValueError):
        state = {}
    events, warnings = [], []
    for project in sorted(set(repos.values()) & ROUTES.keys()):
        for host, url in ROUTES[project].items():
            previous = state.get(url)
            try:
                marker = _fingerprint(host, url)
                changed = not previous or marker != previous["marker"]
                kind = "observed"
                if changed:
                    proof = _play(host, url, marker)
                    sha = proof.get("sha", "")
                    if not proof.get("passed"):
                        warnings.append(f"{url} browser check incomplete ({proof['stage']})")
                        if not previous or not sha or previous["sha"] == sha:
                            continue
                        kind = "failed"
                    elif previous and sha != previous["sha"]:
                        kind = "verified"
                    if not re.fullmatch("[a-f0-9]{64}", sha) or (host != "blazium" and sha != marker):
                        raise ValueError("missing client digest")
                    if kind != "failed":
                        state[url] = dict(marker=marker, sha=sha, checked=stamp)
                else:
                    sha = previous["sha"]
                identity = stamp if kind == "observed" else kind
                events.append(dict(project=project, time=stamp, kind=kind, url=url, sha=sha,
                                   surface=host, cached=not changed,
                                   environment="production", id=f"{host}/{identity}/{sha}"))
            except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
                warnings.append(f"{url} client verification unavailable ({type(exc).__name__})")
    if state:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=cache, delete=False) as handle:
            json.dump(state, handle, sort_keys=True)
        os.replace(handle.name, target)
    return events, warnings
