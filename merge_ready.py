"""Read one remote snapshot. Never merge, update refs, or start checks."""
import json
import re
import subprocess
import sys

QUERY = """query($owner:String!, $name:String!, $number:Int!){
 repository(owner:$owner,name:$name){
  squashMergeAllowed
  pullRequest(number:$number){
   number state isDraft mergeable mergeStateStatus reviewDecision
   headRefOid baseRefName baseRefOid
   baseRef{
    refUpdateRule{requiredStatusCheckContexts}
    branchProtectionRule{requiresStatusChecks}
    target{oid ... on Commit{statusCheckRollup{state}}}
   }
   commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:100){
    totalCount nodes{... on CheckRun{conclusion} ... on StatusContext{state}}
   }}}}}
   files(first:100){totalCount nodes{path changeType}}
  }
  pullRequests(first:50,states:OPEN,orderBy:{field:UPDATED_AT,direction:DESC}){
   totalCount nodes{number baseRefName headRefOid files(first:100){totalCount nodes{path changeType}}}
  }
 }
}"""


def call(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=30)


def snapshot(number):
    origin = call("git", "remote", "get-url", "origin").strip()
    match = re.fullmatch(r"(?:https://|ssh://git@|git@)github[.]com[:/]([\w.-]+)/([\w.-]+?)(?:[.]git)?/?", origin)
    if not match:
        raise ValueError("expected GitHub origin")
    owner, name = match.groups()
    reply = json.loads(call("gh", "api", "--hostname", "github.com", "graphql", "-f", "owner="+owner,
                           "-f", "name="+name, "-F", f"number={number}", "-f", "query="+QUERY))
    if reply.get("errors"):
        raise ValueError("incomplete GitHub response")
    return f"{owner}/{name}", reply["data"]["repository"]


def base_delta(head, base):
    try:
        paths = call("git", "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", head+"..."+base)
    except (subprocess.SubprocessError, UnicodeError):
        return None
    return set(paths.split("\0")) - {""}


def unreported(ref, head, base):
    if ((ref["refUpdateRule"] or {}).get("requiredStatusCheckContexts")
            or (ref["branchProtectionRule"] or {}).get("requiresStatusChecks")):
        return "required checks missing"
    try:
        if not any(call("git", "ls-tree", "-r", "--name-only", sha, "--", ".github/workflows/")
                   for sha in (base, head)):
            return "no Actions workflows or required contexts seen, verify local checks"
    except subprocess.SubprocessError:
        pass
    return "check status unknown"


def describe(paths):
    return ", ".join(json.dumps(p) for p in sorted(paths)[:4]) + (" ..." if len(paths) > 4 else "")


def assess(project, repo, number):
    pr = repo["pullRequest"]
    head, base = pr["headRefOid"], pr["baseRefOid"]
    if pr["number"] != number or not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (head, base)):
        raise ValueError("invalid revision")
    target = pr["baseRef"]["target"]
    commit = pr["commits"]["nodes"][-1]["commit"]
    base_checks = (target["statusCheckRollup"] or {}).get("state")
    rollup = commit["statusCheckRollup"]
    checks = rollup["state"] if rollup and rollup["contexts"]["totalCount"] else "UNREPORTED"
    print(f"{project} #{number} · head {head[:12]} {checks} · "
          f"base {json.dumps(pr['baseRefName'])} {base[:12]} {base_checks or 'UNREPORTED'}")
    if pr["state"] != "OPEN":
        print(pr["state"])
        return 1
    reasons = []
    if pr["isDraft"]:
        reasons.append("draft")
    if pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] != "CLEAN":
        reasons.append(f"{pr['mergeable']} / {pr['mergeStateStatus']}")
    if pr["reviewDecision"] not in (None, "APPROVED"):
        reasons.append(pr["reviewDecision"])
    if not repo["squashMergeAllowed"]:
        reasons.append("check the repository merge method")
    if target["oid"] != base or commit["oid"] != head:
        reasons.append("revision changed during lookup")
    if checks == "UNREPORTED":
        reasons.append(unreported(pr["baseRef"], head, base))
    elif checks != "SUCCESS":
        reasons.append("verify head checks")
    else:
        contexts = rollup["contexts"]
        results = contexts["nodes"]
        if len(results) != contexts["totalCount"]:
            reasons.append("incomplete head checks")
        elif not any(row.get("conclusion", row.get("state")) == "SUCCESS" for row in results):
            reasons.append("no passing head checks, verify the ready workflow ran")
    if base_checks != "SUCCESS":
        reasons.append("inspect base checks")

    def complete(connection):
        return len(connection["nodes"]) == connection["totalCount"]

    def files(row):
        return {file["path"] for file in row["files"]["nodes"]}

    peers = repo["pullRequests"]
    relevant = [p for p in peers["nodes"] if p["baseRefName"] == pr["baseRefName"]]
    scope = files(pr)
    if (not scope or not complete(peers) or not any(p["number"] == number for p in relevant)
            or not all(complete(p["files"]) for p in [pr, *relevant])):
        reasons.append("incomplete file or PR list")
    if any(f["changeType"] == "RENAMED" for p in [pr, *relevant] for f in p["files"]["nodes"]):
        reasons.append("inspect original rename paths")
    for peer in relevant:
        if peer["number"] == number:
            if peer["headRefOid"] != head or files(peer) != scope:
                reasons.append("PR changed during lookup")
            continue
        shared = files(peer) & scope
        if shared:
            print(f"Compare edits with #{peer['number']} · {describe(shared)}")

    changed = base_delta(head, base)
    if changed is None:
        reasons.append("fetch the base and PR commits locally to inspect drift")
    elif changed & scope:
        reasons.append("review and retest affected paths " + describe(changed & scope))
    elif changed:
        print(f"Other changed base paths · {len(changed)}. Check integration impact.")
    if reasons:
        print("Review ·", " · ".join(reasons))
        return 1
    print("After confirming relevant checks, shared edits and the current base")
    print(f"gh pr merge {number} --repo {project} --squash --match-head-commit {head}")
    return 0


def ready(args):
    try:
        if args.pr <= 0:
            raise ValueError("expected positive PR number")
        return assess(*snapshot(args.pr), args.pr)
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, ValueError, TypeError, AttributeError):
        print("Check the PR number, GitHub origin, access and response completeness.", file=sys.stderr)
        return 2
