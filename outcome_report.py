"""Local workload and verified-delivery rollups. All boundaries are UTC."""
import collections
import csv
import datetime
import fcntl
import html
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

DAY = 86400
WEEK = 7 * DAY


def date(stamp):
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).date().isoformat()


def discover(root):
    repos, gaps = {}, []
    for dot in sorted(root.glob("*/.git")):
        if not dot.is_dir() or dot.parent.is_symlink():
            continue
        name = dot.parent.name
        origin = subprocess.run(["git", "-C", str(dot.parent), "config", "--get", "remote.origin.url"],
                                text=True, capture_output=True).stdout.strip()
        match = re.fullmatch(r"(?:https://|ssh://git@|git@)github[.]com[:/]([\w.-]+/[\w.-]+?)(?:[.]git)?/?", origin)
        if match:
            repo = match[1]
            if repo.lower() not in {r.lower() for r in repos}:
                repos[repo] = name
        else:
            gaps.append(name + " has no supported GitHub origin")
    if not repos:
        raise ValueError("no GitHub repositories found")
    return repos, gaps


def merged(ranges):
    union = []
    for left, right in sorted(ranges):
        if union and left <= union[-1][1]:
            union[-1][1] = max(right, union[-1][1])
        elif left < right:
            union.append([left, right])
    return union


def imports(folder, since, until):
    seen, samples, gaps = set(), [], []
    for source in sorted(folder.glob("*.jsonl")):
        if source.is_symlink():
            continue
        with source.open() as stream:
            for i, line in enumerate(stream, 1):
                try:
                    record = json.loads(line)
                    key = record["agent"], record["id"]
                    fields = ("start", "end", "input", "cached", "output")
                    if not all(isinstance(v, str) and v.strip() for v in (*key, record["project"])):
                        raise ValueError()
                    if not all(type(record[k]) is int and record[k] >= 0 for k in fields):
                        raise ValueError()
                    if record["input"] < record["cached"] or record["end"] < record["start"]:
                        raise ValueError()
                    if since <= record["end"] < until and key not in seen:
                        seen.add(key)
                        samples.append(dict(record, agent="external/" + record["agent"]))
                except (ValueError, KeyError, TypeError):
                    gaps.append(f"Invalid external record {source.name} line {i}")
    return samples, gaps


def usage_days(samples, since, until):
    groups = {}
    def group(day, s):
        key = day, s["project"], s["agent"]
        return groups.setdefault(key, dict(day=day, project=key[1], agent=key[2],
                                           input=0, cached=0, output=0, spans=[]))

    for sample in samples:
        end = sample["end"]
        if not since <= end < until:
            continue
        row = group(end // DAY * DAY, sample)
        for key in ("input", "cached", "output"):
            row[key] += sample[key]
        start = max(since, sample["start"])
        while start < end:
            day = start // DAY * DAY
            stop = min(day + DAY, end)
            group(day, sample)["spans"].append([start, stop])
            start = stop
    for row in groups.values():
        row["spans"] = merged(row["spans"])
    return list(groups.values())


def update(state, samples, events, gaps, since, until):
    def key(row):
        return row["day"], row["project"], row["agent"]
    usage = {key(row): row for row in state.get("usage", [])}
    new = {key(row): row for row in usage_days(samples, state["anchor"], until)}
    for k, row in usage.items():
        if k[0] < since:
            continue
        if k not in new or (row["input"] + row["output"] > new[k]["input"] + new[k]["output"]):
            gaps.append(f"Retained earlier usage for {k[1]} / {k[2]} on {date(k[0])}")
            new[k] = row
    usage.update(new)
    observed = {(e["project"], e["kind"], e["id"]): e for e in state.get("events", [])}
    for event in events:
        if state["anchor"] <= event["time"] < until:
            observed[event["project"], event["kind"], event["id"]] = event
    state.setdefault("scans", []).append(dict(since=since, until=until,
                                              coverage=state.get("coverage", {}),
                                              gaps=sorted(set(gaps))))
    state.update(usage=list(usage.values()), events=list(observed.values()),
                 gaps=sorted(set(gaps)), until=until)


def ratio(n, d):
    return round(n / d, 6) if d else None


def totals(usage, events):
    spans = merged(span for row in usage for span in row["spans"])
    hours = sum(end - start for start, end in spans) / 3600
    tokens = sum(r["input"] + r["output"] for r in usage)
    cache = sum(r["cached"] for r in usage)
    counts = collections.Counter(e["kind"] for e in events)
    verified = counts["verified"]
    pr = counts["merged"]
    env = collections.Counter(e.get("environment") for e in events if e["kind"] == "verified")
    return dict(verified=verified, dev=env["dev"], production=env["production"],
                other=verified-env["dev"]-env["production"], deployed_only=counts["deployed"],
                failed=counts["failed"], merged=pr, reverts=counts["revert"],
                regressions=counts["regression"], reopened=counts["reopened"],
                revert_pct=ratio(100*counts["revert"], pr),
                verification_failure_pct=ratio(100*counts["failed"], verified+counts["failed"]),
                tokens=tokens, cached=cache, uncached_plus_output=tokens-cache,
                hours=round(hours, 4), per_million=ratio(verified*1000000, tokens),
                per_million_ex_cache=ratio(verified*1000000, tokens-cache),
                per_hour=ratio(verified, hours))


def report(state):
    weeks, projects, agents = [], [], []
    seen = set()
    judged = {(e["project"], e["environment"], e["sha"]) for e in state["events"]
              if e["kind"] in ("verified", "failed")}
    for start in range(state["anchor"], state["until"], WEEK):
        end = min(start + WEEK, state["until"])
        usage = [r for r in state["usage"] if start <= r["day"] < end]
        events = []
        for e in sorted(state["events"], key=lambda r: r["time"]):
            if not start <= e["time"] < end:
                continue
            if e["kind"] in ("verified", "failed", "deployed"):
                key = e["project"], e["environment"], e["sha"], e["kind"]
                if key in seen or (key[-1] == "deployed" and key[:3] in judged):
                    continue
                seen.add(key)
            events.append(e)
        coverage = {tuple(sorted(scan["coverage"])) for scan in state.get("scans", [])
                    if scan["since"] < end and scan["until"] > start}
        period = dict(start=date(start), end=date(end-1), complete=end == start + WEEK,
                      eligible_projects=" | ".join(sorted(", ".join(g) for g in coverage)),
                      agent_sources=", ".join(sorted({r["agent"] for r in usage})),
                      followup_7d=state["until"] >= start + 2*WEEK)
        weeks.append({**period, **totals(usage, events)})
        for group in sorted({e["project"] for e in events + usage}):
            row = totals([r for r in usage if r["project"] == group],
                         [e for e in events if e["project"] == group])
            projects.append(dict(period, project=group, **row))
        for group in sorted({r["agent"] for r in usage}):
            row = totals([r for r in usage if r["agent"] == group], [])
            agents.append(dict(period, agent=group, tokens=row["tokens"], cached=row["cached"],
                               uncached_plus_output=row["uncached_plus_output"], hours=row["hours"]))
    return weeks, projects, agents


def write(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        out.write(value)
    os.replace(out.name, path)


def export(rows):
    if not rows:
        return ""
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(rows[0].keys())
    for row in rows:
        writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                         else v for v in row.values()])
    return stream.getvalue()


def run(root, report_only):
    folder = root / "output" / "delivery-metrics"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = folder / "evidence.json"
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = int(time.time())
        if db.exists():
            state = json.loads(db.read_text())
        elif report_only:
            raise ValueError("no collected evidence")
        else:
            state = dict(anchor=now // DAY * DAY - WEEK)
        if not report_only:
            import outcome_usage
            import outcome_delivery
            import outcome_quality
            for name in ("github", "quality", "imports"):
                (folder / name).mkdir(exist_ok=True, mode=0o700)
            repos, gaps = discover(root)
            cursor = state.get("cursor", state["anchor"])
            since = max(state["anchor"], cursor // DAY * DAY - DAY)
            samples, warnings = outcome_usage.collect(root, since, now)
            ext, import_gaps = imports(folder / "imports", state["anchor"], now)
            events, delivery_gaps = outcome_delivery.collect(repos, since, now, folder / "github")
            quality, quality_gaps = outcome_quality.collect(
                repos, max(state["anchor"], since - WEEK), now, folder / "quality")
            coverage = folder / "github" / "coverage.json"
            state["coverage"] = json.loads(coverage.read_text()) if coverage.exists() else {}
            state["repositories"] = sorted(repos.values())
            faults = [g for g in delivery_gaps if not g.startswith("Actions coverage:")]
            if not faults and not quality_gaps and samples:
                state["cursor"] = now
            else:
                gaps.append("Partial refresh. The next scan will retry this interval.")
            update(state, samples + ext, events + quality,
                   gaps + warnings + delivery_gaps + quality_gaps + import_gaps, since, now)
            write(db, json.dumps(state, separators=(",", ":")))
        weeks, projects, agents = report(state)
        for name, rows in (("weekly", weeks), ("projects", projects), ("agents", agents)):
            write(folder / (name + ".csv"), export(rows))
        write(folder / "index.html", page(state, weeks, projects, agents))
        print(folder / "index.html")
        print(export(weeks[-6:]).strip())
        print(len(state["repositories"]), "repositories,", len(state["coverage"]),
              "with recognized verification,", len(state["gaps"]), "coverage notes")
        print(*state["gaps"][:10], sep="\n")
        if not state["usage"] or not state["events"]:
            raise ValueError("incomplete evidence, inspect coverage notes")


def comparison(weeks):
    closed = [row for row in weeks if row["complete"]]
    if len(closed) < 2:
        return "<p>Baseline recorded. The first comparison needs a second full week.</p>"
    first, last = closed[0], closed[-1]
    if first.get("eligible_projects") != last.get("eligible_projects"):
        return "<p>Verification coverage changed. Compare the same projects before drawing conclusions.</p>"
    def delta(key):
        if not first[key] or last[key] is None:
            return "no relative comparison"
        return f"{100*(last[key]/first[key]-1):+.1f}%"
    elevated = [label for key, label in (("verification_failure_pct", "failed verification rate"),
                                        ("revert_pct", "revert rate"), ("regressions", "regression reports"),
                                        ("reopened", "issue reopens"))
                if last[key] is not None and first[key] is not None and last[key] > first[key]]
    quality = "Higher signals include " + ", ".join(elevated) if elevated else "Check coverage and reporting lag before interpreting quality"
    return (f'<p>Latest complete week against baseline · per million tokens {delta("per_million")} · '
            f'per active hour {delta("per_hour")}. {quality}.</p>')


def page(state, weeks, projects, agents):
    def esc(text):
        return html.escape(str(text))

    def table(rows, columns):
        def cell(value):
            if value is None:
                return "—"
            if isinstance(value, int):
                return f"{value:,}"
            if isinstance(value, float):
                return f"{value:,.4f}".rstrip("0").rstrip(".")
            return esc(value)

        parts = ["<table><thead><tr>"]
        parts.extend(f"<th>{esc(label)}</th>" for label in columns.values())
        parts.append("</tr></thead><tbody>")
        for row in rows:
            parts.append("<tr>")
            for key, label in columns.items():
                parts.append(f'<td data-title="{esc(label)}">{cell(row[key])}</td>')
            parts.append("</tr>")
        return "".join(parts) + "</tbody></table>"

    captured = datetime.datetime.fromtimestamp(state["until"], datetime.timezone.utc)
    rows = [dict(r, period=r["start"] + (" • open" if not r["complete"] else "")) for r in weeks]
    rates = dict(verified="Verified", dev="Dev", production="Prod", per_million="Per 1M tokens",
                 per_million_ex_cache="Per 1M excl. cache", per_hour="Per active hour")
    costs = dict(tokens="Tokens", cached="Cached", hours="Active hours")
    risk = dict(merged="Merged PRs", failed="Failed checks", verification_failure_pct="Failed %",
                reverts="Reverts", revert_pct="Revert %", regressions="Regression issues", reopened="Reopened")
    parts = ['''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Verified delivery</title>
<style>
body{max-width:1120px;margin:3em auto;padding:0 4%;background:#f7f8f4;color:#172821;
font:15px/1.5 system-ui;font-variant-numeric:tabular-nums}h1{font-size:2.3em;letter-spacing:-.04em;margin:.2em 0}
h2{margin:1.5em 0 .25em}a,summary{color:#165d4a}summary{cursor:pointer;font-weight:600}
p{max-width:82ch;color:#44584e}table{border-collapse:collapse;width:100%;margin:.65em 0 1em}
th,td{border-bottom:1px solid #cfdbd2;text-align:right;padding:.65em .5em}
th{background:#dfece4;font-size:.86em}td{background:white}td:first-child,th:first-child{text-align:left}
td:first-child{font-weight:600}details{padding:.8em 0;border-bottom:1px solid #cad5cd}li{overflow-wrap:anywhere}
@media(max-width:840px){thead{display:none}tr,td{display:block}tr{margin:1em 0}
td,td:first-child{display:flex;justify-content:space-between;gap:1em;text-align:right;overflow-wrap:anywhere}
td:before{content:attr(data-title);font-weight:500;color:#44584e}}
</style><main><h1>Verified delivery</h1>''',
             f'<p>{len(state["repositories"])} GitHub repositories · {captured:%d %b %Y, %H:%M} UTC</p>',
             '<p>Each week starts on the date shown. The first week is the baseline. Compare only closed weeks with similar project and agent coverage.</p>',
             table(rows, dict(period="Week starting", **rates)),
             comparison(weeks),
             '<p>One successful rollout with a passing user-facing check per project, environment and revision. Retries count once. A merge, a build or a health check alone earns no credit.</p>',
             '<h2>Quality signals</h2>', table(rows, dict(period="Week starting", **risk)),
             '<p>Failed checks are failed post-deployment verifications among observed passes and failures. A failed attempt and a later successful retry can both appear. Reverts are a share of merged PRs. Reopened issues may have other causes. Late reports can change the apparent trend.</p>',
             '<h2>Work measured</h2>', table(rows, dict(period="Week starting", **costs)),
             '<p>Input plus output tokens. The second rate excludes cached input. Active hours combine observed intervals across workers and count overlaps once. They include tool waits and are not human labor time. Missing denominators appear as a dash.</p>',
             '<h2>Projects and agents</h2>']
    for r in reversed(rows):
        group = [p for p in projects if p["start"] == r["start"]]
        sources = [p for p in agents if p["start"] == r["start"]]
        parts += [f'<details><summary>{esc(r["period"])} · {len(group)} active project groups</summary>',
                  table(group, dict(project="Project", merged="PRs", verified="Verified", failed="Failed",
                                    regressions="Regression issues", **costs)),
                  table(sources, dict(agent="Agent", **costs)), "</details>"]
    parts += ["<h2>Coverage and evidence</h2>",
              "<p>Only recognized deployment workflows count. Agent usage is grouped by working directory. Workspace-wide tasks may span projects. Remote agents need a usage export. A missing signal never proves defect-free delivery.</p>",
              f'<p>Recognized workflows in {len(state["coverage"])} repositories · '
             + esc(", ".join(sorted(state["coverage"])) or "none") + "</p>",
             f'<details><summary>{len(state["gaps"])} collection notes</summary><ul>']
    parts += [f"<li>{esc(note)}</li>" for note in state["gaps"]]
    parts += ['</ul></details><details><summary>Earlier collection notes</summary><ul>']
    for scan in state.get("scans", [])[:-1]:
        notes = " · ".join(scan["gaps"]) or "No collection warnings"
        parts.append(f'<li>{date(scan["since"])} to {date(scan["until"])} · {esc(notes)}</li>')
    parts += ['</ul></details><details><summary>Source links</summary><ul>']
    for e in sorted(state["events"], key=lambda e: -e["time"]):
        if e["kind"] in ("merged", "candidate") or not e["url"].startswith("https://github.com/"):
            continue
        label = " · ".join([date(e["time"]), e["project"], e["kind"], e.get("environment", ""),
                            e.get("sha", "")[:10]]).rstrip(" ·")
        parts.append(f'<li><a href="{esc(e["url"])}">{esc(label)}</a></li>')
    parts += ['</ul></details><p><a href="weekly.csv">Weekly data</a> · <a href="projects.csv">Projects</a> · <a href="agents.csv">Agents</a></p></main></html>']
    return "".join(parts)
