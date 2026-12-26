"""Default-branch merges and explicit GitHub quality signals, refreshed on each run."""

from datetime import datetime, timezone
import json
import re
import subprocess

BATCH = 8
PAGE_LIMIT = 30
REVERT = re.compile(r'^\s*(?:\[[^\]]+\]\s*)?(?:revert|roll[ -]?back)\b', re.I)


def timestamp(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def request(query):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "graphql",
                             "-f", "query=" + query], capture_output=True, timeout=60)
    reply = json.loads(result.stdout)
    if not isinstance(reply, dict) or (result.returncode and not reply.get("errors")):
        raise ValueError("GitHub query failed")
    return reply


def field(job, since):
    repo, kind, issue, cursor, _ = job
    owner, name = map(json.dumps, repo.split("/", 1))
    page = 'first:50,after:' + json.dumps(cursor)
    order = 'orderBy:{field:UPDATED_AT,direction:DESC}'
    root = f'repository(owner:{owner},name:{name})'
    extra = ''
    if kind == "merges":
        extra = 'pushedAt isArchived defaultBranchRef{name target{... on Commit{committedDate}}}'
        connection = f'pullRequests({page},states:MERGED,{order})'
        data = 'id url title baseRefName createdAt mergedAt updatedAt mergeCommit{messageBody}'
    else:
        info = 'pageInfo{hasNextPage endCursor}'
        size = page if issue else 'first:10'
        labels = f'labels({size})'
        timeline = f'timelineItems({size},since:"{since}",itemTypes:[REOPENED_EVENT])'
        reopened = '... on ReopenedEvent{id createdAt}'
        if issue:
            root = f'node(id:{json.dumps(issue[0])})'
            connection, data = (labels, 'name') if kind == 'labels' else (timeline, reopened)
        else:
            connection = f'issues({page},filterBy:{{since:"{since}"}},{order})'
            data = (f'id url createdAt labels:{labels}{{{info} nodes{{name}}}} '
                    f'reopens:{timeline}{{{info} nodes{{{reopened}}}}}')
    body = f'items:{connection}{{pageInfo{{hasNextPage endCursor}} nodes{{{data}}}}}'
    if issue:
        body = '... on Issue{' + body + '}'
    return root + '{' + extra + ' ' + body + '}'


def collect(repos, since, until, cache, active=None):
    """Use current default branches and issue labels. Never persist raw API responses."""
    start = datetime.fromtimestamp(since - 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    jobs = [(repo, kind, None, None, 1) for repo in sorted(repos) for kind in ("merges", "issues")]
    events, warnings = {}, set()

    def record(kind, key, url, date, opened=None):
        when = timestamp(date)
        if since <= when < until:
            identity = kind + ":" + key
            events[identity] = dict(project=repos[repo], time=when, kind=kind, id=identity, url=url)
            if opened and timestamp(opened) <= when:
                events[identity]["merge_seconds"] = when - timestamp(opened)

    def more(part, issue, items, page):
        info = items["pageInfo"]
        if info["hasNextPage"]:
            if page >= PAGE_LIMIT or not info["endCursor"]:
                warnings.add(f"{repo}: incomplete {part} pagination")
            else:
                jobs.append((repo, part, issue, info["endCursor"], page + 1))

    def details(part, issue, items, page):
        key, url, date = issue
        for item in items["nodes"]:
            if part == "labels":
                if item["name"].casefold() == "regression":
                    record("regression", key, url, date)
                    return
            else:
                record("reopened", item["id"], url, item["createdAt"])
        more(part, issue, items, page)

    while jobs:
        batch, jobs = jobs[:BATCH], jobs[BATCH:]
        query = "query{" + " ".join(f'r{i}:' + field(job, start)
                                    for i, job in enumerate(batch)) + "}"
        try:
            reply = request(query)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            reply = {}
        errors = {(err.get("path") or [None])[0] for err in reply.get("errors") or []}
        for i, (repo, kind, issue, _, page) in enumerate(batch):
            alias = f"r{i}"
            try:
                if alias in errors or None in errors:
                    warnings.add(f"{repo}: GitHub returned partial {kind} data")
                root = reply["data"][alias]
                if kind == "merges" and active is not None and not root.get("isArchived"):
                    target = (root.get("defaultBranchRef") or {}).get("target") or {}
                    if ((target.get("committedDate") and timestamp(target["committedDate"]) >= until-30*86400)
                            or (root.get("pushedAt") and timestamp(root["pushedAt"]) >= until-7*86400)):
                        active.add(repos[repo])
                items = root["items"]
                if issue:
                    details(kind, issue, items, page)
                    continue
                for item in items["nodes"]:
                    if kind == "issues":
                        identity = (item["id"], item["url"], item["createdAt"])
                        if timestamp(item["createdAt"]) >= since:
                            details("labels", identity, item["labels"], 1)
                        details("reopens", identity, item["reopens"], 1)
                    else:
                        if timestamp(item["updatedAt"]) < since:
                            break
                        if item["baseRefName"] != root["defaultBranchRef"]["name"]:
                            continue
                        data = item["id"], item["url"], item["mergedAt"]
                        record("merged", *data, opened=item.get("createdAt"))
                        message = (item["mergeCommit"] or {}).get("messageBody", "")
                        if REVERT.match(item["title"]) or re.search(
                                r"(?im)^This reverts commit [a-f0-9]{7,40}\b", message):
                            record("revert", *data)
                else:
                    more(kind, None, items, page)
            except (KeyError, TypeError, ValueError, AttributeError):
                warnings.add(f"{repo}: missing or invalid GitHub {kind} data")

    return sorted(events.values(), key=lambda event: (event["time"], event["id"])), sorted(warnings)
