"""Private, reconciled repository charges and bounded samples of first-attempt latency."""
import concurrent.futures
import datetime
import math
import statistics
from collections import defaultdict
from outcome_delivery import Gap, GitHub, _epoch, _utc

DAY = 86400
WEEK = 7 * DAY
LIMIT = 10
FIELDS = ("minutes", "gross_usd", "discounts_usd", "net_usd")


def breakdown(api, account, start, totals):
    date = datetime.datetime.fromtimestamp(start, datetime.timezone.utc)
    path = (f"{account}/settings/billing/usage?year={date.year}&month={date.month}"
            f"&day={date.day}&product=actions")
    projects = defaultdict(lambda: dict.fromkeys(FIELDS, 0))
    for item in api.get(path)["usageItems"]:
        if item["product"].lower() != "actions":
            continue
        key = item["repositoryName"].lower()
        values = (item["quantity"] if item["unitType"].lower() == "minutes" else 0,
                  item["grossAmount"], item["discountAmount"], item["netAmount"])
        for field, amount in zip(FIELDS, values):
            if type(amount) not in (int, float) or not math.isfinite(amount):
                raise Gap("bad charge")
            projects[key][field] += amount
    for field in FIELDS:
        if abs(sum(p[field] for p in projects.values()) - totals[field]) > 0.000001:
            raise Gap("repository usage does not match billing")
    return dict(projects)


def sample(api, repo, start):
    period = _utc(start) + ".." + _utc(start + WEEK - 1)
    path = f"repos/{repo}/actions/runs"
    runs = api.get(f"{path}?per_page={LIMIT}&created={period}")["workflow_runs"]
    if not runs or any(r["status"] != "completed" for r in runs):
        raise Gap("week still settling")
    rows = []
    for run in runs:
        created = _epoch(run["created_at"])
        if not start <= created < start + WEEK:
            raise Gap("run outside window")
        jobs = list(api.pages(f"{path}/{int(run['id'])}/attempts/1/jobs", "jobs"))
        spans = [(_epoch(j["started_at"]), _epoch(j["completed_at"])) for j in jobs
                 if j["conclusion"] != "skipped" and j.get("runner_id") and j.get("started_at")]
        if any(a < created or b < a for a, b in spans):
            raise Gap("invalid timestamps")
        rows.append(dict(run=run["id"], jobs=len(spans), event=run["event"],
                         workflow=run["path"], result=run["conclusion"] if run["run_attempt"] == 1 else "retried",
                         wait_s=min(a for a, b in spans) - created if spans else None,
                         elapsed_s=max(b for a, b in spans) - created if spans else None,
                         runner_s=sum(b-a for a, b in spans)))
    return rows


ERRORS = (Gap, KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError)


def collect(state, repos, until):
    api, gaps = GitHub(), []
    for start in range(state["anchor"], until - WEEK + 1, WEEK):
        key = str(start)
        samples = state.setdefault("action_samples", {}).setdefault(key, {})
        counts = state.get("actions", {}).get(key, {})
        pending = [r for r, p in repos.items() if counts.get(p) and r not in samples]

        def measure(repo):
            try:
                return sample(api, repo, start)
            except ERRORS:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for repo, rows in zip(pending, pool.map(measure, pending)):
                if rows is None:
                    gaps.append(f"{repos[repo]} · Actions timing sample incomplete for {_utc(start)[:10]}")
                else:
                    samples[repo] = rows
    return gaps


def report(state, repos):
    for key, counts in sorted(state.get("actions", {}).items(), key=lambda item: int(item[0])):
        start = int(key)
        samples = state.get("action_samples", {}).get(key, {})
        for repo, project in sorted(repos.items()):
            if project not in counts:
                continue
            account, name = repo.lower().split("/")
            ledger = next((rows for owner, rows in state.get("billing", {}).items()
                           if owner.lower() == account), {})
            days = [ledger.get(str(t), {}).get("projects") for t in range(start, start + WEEK, DAY)]
            charges = {}
            for field in FIELDS:
                charges[field] = (round(sum(day.get(name, {}).get(field, 0) for day in days), 6)
                                  if None not in days and any(name in day for day in days) else None)
            rows = samples.get(repo, [])
            waits = [r["wait_s"] for r in rows if r["wait_s"] is not None]
            elapsed = [r["elapsed_s"] for r in rows if r["elapsed_s"] is not None]
            yield dict(start=_utc(start)[:10], project=project, repo=repo, runs=counts[project],
                       **charges, sampled_runs=len(rows), timed_runs=len(waits),
                       first_job_p50_s=statistics.median(waits) if waits else None,
                       elapsed_p50_s=statistics.median(elapsed) if elapsed else None,
                       sample_jobs=sum(r["jobs"] for r in rows) if rows else None,
                       sample_runner_s=sum(r["runner_s"] for r in rows) if rows else None,
                       sample_failures=sum(r["result"] == "failure" for r in rows) if rows else None,
                       sample_cancelled=sum(r["result"] == "cancelled" for r in rows) if rows else None)


def runs(state):
    for key, repos in sorted(state.get("action_samples", {}).items(), key=lambda item: int(item[0])):
        for repo, rows in sorted(repos.items()):
            for row in rows:
                yield dict(start=_utc(int(key))[:10], repo=repo, **row,
                           url=f"https://github.com/{repo}/actions/runs/{row['run']}/attempts/1")
