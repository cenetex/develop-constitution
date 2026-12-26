"""Private runner, check reuse and coordination timings. UTC, by completion."""
import json
import math
import os
from pathlib import Path
import statistics
import time


def directory():
    return Path(os.getenv("SHARED_RUN_DIR") or Path.home() / ".cache/shared-run")


def timed(lookup, options):
    start = time.monotonic()
    status = 2
    try:
        status = lookup(options)
        return status
    finally:
        row = dict(time=int(time.time()), status=status, elapsed_ms=round((time.monotonic()-start)*1000))
        try:
            directory().mkdir(mode=0o700, exist_ok=True, parents=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(directory() / "ready.jsonl", flags, 0o600), "w") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass


def number(value):
    return type(value) is int and value >= 0


def summary(start, end, events=()):
    invalid = 0

    def rows(name, *fields):
        nonlocal invalid
        try:
            with (directory() / (name + ".jsonl")).open("rb") as source:
                for line in source:
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or not all(number(row.get(k)) for k in fields):
                            raise ValueError()
                        if start <= row[fields[0]] < end:
                            yield row
                    except (ValueError, TypeError):
                        invalid += 1
        except FileNotFoundError:
            pass
        except OSError:
            invalid += 1

    tickets = list(rows("history", "end", "wait_ms", "run_ms"))
    jobs = [r for r in tickets if r.get("started") is True]
    checks = list(rows("checks", "time", "elapsed_ms"))
    reads = list(rows("ready", "time", "elapsed_ms"))
    pushes = list(rows("push", "time"))
    wait = sorted(r["wait_ms"] for r in jobs)
    service = [r["run_ms"] for r in jobs]
    avoided = [r for r in checks if r.get("action") in ("joined", "reused")]
    saved = [r["saved_ms"] for r in avoided if number(r.get("saved_ms"))]
    latency = [r["elapsed_ms"] for r in reads if r.get("status") in (0, 1)]
    ages = [e["merge_seconds"] for e in events if e["kind"] == "merged"
            and start <= e["time"] < end and number(e.get("merge_seconds"))]

    def med(values, scale=1000):
        return round(statistics.median(values) / scale, 3) if values else None

    return dict(jobs=len(jobs), queue_p50_s=med(wait),
                queue_p95_s=wait[math.ceil(len(wait)*.95)-1]/1000 if wait else None,
                queue_s=sum(wait)/1000, run_s=sum(service)/1000, run_p50_s=med(service),
                failures=sum(r.get("exit") != 0 for r in jobs), unstarted=len(tickets)-len(jobs),
                rejected_early=sum(r.get("rejected") in ("command", "timeout") for r in tickets),
                stale_tickets=sum(r.get("rejected") == "admission" for r in tickets),
                stale_requests=sum(r.get("action") == "stale" for r in checks),
                input_wait_s=sum(r["waiting_ms"] for r in tickets if number(r.get("waiting_ms")))/1000,
                already_pushed=sum(r.get("result") == "unchanged" for r in pushes),
                pushes_withheld=sum(r.get("result") in ("withheld", "changed", "diverged") for r in pushes),
                quick=sum(r.get("quick") is True for r in jobs),
                promoted=sum(r.get("promoted") is True for r in jobs),
                check_requests=len(checks), joined=sum(r["action"] == "joined" for r in avoided),
                reused=sum(r["action"] == "reused" for r in avoided),
                known_runtimes=len(saved), avoided_run_s=sum(saved)/1000 if saved else None,
                lookups=len(latency), lookup_errors=len(reads)-len(latency), lookup_p50_s=med(latency),
                prs_timed=len(ages), merge_p50_min=med(ages, 60), invalid_rows=invalid)


def actions(state, repos, until):
    """Collect hosted workflow trigger counts only once per closed week."""
    import concurrent.futures
    from outcome_delivery import GitHub, Gap, _utc

    api = GitHub()
    weeks = state.setdefault("actions", {})
    gaps = []
    week = 7 * 86400
    for start in range(state["anchor"], until - week + 1, week):
        counts = weeks.setdefault(str(start), {})
        period = _utc(start) + ".." + _utc(start + week - 1)

        def count(repo):
            try:
                result = api.get(f"repos/{repo}/actions/runs?per_page=1&created={period}")
                if number(result.get("total_count")):
                    return result["total_count"]
            except (Gap, AttributeError):
                pass

        missing = [repo for repo, name in repos.items() if name not in counts]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for repo, n in zip(missing, pool.map(count, missing)):
                if n is None:
                    gaps.append(f"{repos[repo]} · Actions count missing for {period[:10]}")
                else:
                    counts[repos[repo]] = n
    return gaps
