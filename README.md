# develop-constitution

## Shared workspace

[AGENTS.md](AGENTS.md) is the shared policy. Put this checkout on PATH for
`dev-work` (Python 3.9+, Git and authenticated GitHub CLI). Local agents read
the policy from the development root. In a cloud checkout, load this file from
the trusted main branch during setup, then read the target project's own rules.
Separate repositories do not inherit these instructions automatically.

Run `dev-work inspect src` at the project root to see local and open PR overlap.
`dev-work start small-fix src` starts a fresh branch under the adjacent
`.worktrees` directory. Paths are advisory. Inspect incomplete PR lists and
overlaps before editing. Use `inspect --offline` only for cached context.

On the shared Mac, `dev-work check python313-lock42 -- python3 -m unittest`
joins an identical check in flight through `shared-run`. Choose a profile that
identifies the exact environment, dependency versions and any ignored inputs.
Keep each checkout unchanged through the wait and the run. Use only for
deterministic checks that need no local output artifacts. Only
the owner streams logs. Joiners receive its exit status. Dirty trees run
independently. Both callers can opt into successful result reuse with
`dev-work check --reuse-seconds 300 PROFILE -- COMMAND`. The shorter window
wins, capped at one hour. Large ignored trees (over 1,024 entries) or ignored
symlinks disable completed reuse. Never reuse mutable or live checks.

Use `shared-run --check PROFILE --reuse-seconds 300 -- COMMAND` for a
deterministic check on a clean tree. It runs `dev-work check --guard-queue`
and checks the same inputs again before execution. Exit 75 means no valid
result. The guard rejects dirty work. A missing executable exits 127.
For an atomic output from another task, use `shared-run --wait-for FILE
--wait-seconds 120 -- COMMAND`. Waiting happens before taking a ticket.
A timeout exits 124. The maximum is 3600 seconds.

`dev-work push PROFILE -- COMMAND` explicitly pushes a checked codex branch
to origin. It skips an unchanged remote, rejects diverged history and stale or
failed inputs, and pushes the exact tested commit without force. Supply
`--reuse-seconds` before the profile for a matching recent check. The push
does not replace required CI or run a second copy of a workflow.

Install `shared-run` alongside `dev-work` in `~/.local/bin` on the shared
Mac. For read-only checks usually under 30 seconds, use `shared-run --quick`
or add `--quick` before the check profile. One quick job may advance behind
both active slots and one ordinary waiter. Legacy tickets keep their place.
`dev-work flow --days 7` reads local numeric timings from
`~/.cache/shared-run`. Weekly reports include timed PRs and workflow counts.

`dev-work ready 123` reads remote status and uses local Git objects to check
base drift. Fetch missing commits if prompted. Inspect shared paths and keep
the printed head guard when merging. No merge or Actions run is triggered.

`dev-work measure [thread-id]` reads local Codex counters for a thread and
its workers. Compare snapshots around equivalent work. Cached input is part
of total input. Completed lead turn seconds exclude active turns and worker
durations. Missing counters produce a nonzero exit. Nothing is uploaded.

## Delivery trends

For Actions billing, put a private `billing-sources.json` under the report
directory with `organizations` and `users` arrays of GitHub account names.
`billing.csv` summarizes complete weeks of account-wide Actions usage,
discounts and net charges. Missing days leave amounts blank. `flow.csv`
separates rejected commands, stale checks, prerequisite waits, duplicate
push requests and withheld pushes. These counts do not establish savings.

Run `shared-run dev-work outcomes` from the trusted local installation.
It scans GitHub origins under `~/develop` and reads local Codex, Claude,
Antigravity and OpenCode usage. Use `--root PATH` for another workspace.
`dev-work outcomes --report-only` rebuilds the report offline. Reports, CSV
exports and normalized evidence stay under `output/delivery-metrics` outside
the repositories. Keep that directory private. Compressed Codex logs need
Python 3.14 or later or the zstd executable.

The first seven complete UTC days before collection form the baseline.
Compare complete weeks with stable coverage. The unit is a distinct revision
verified in an environment. A release can include several PRs. Rates include
all measured work, including investigations and failed attempts. Time is the
union of recorded activity intervals and may include tool waits. Tokens are
provider counters, not a common price. Reverts, failed live checks, reopened
issues and regression labels are signals for investigation. Check again after
seven days for late reports.

The collector reads GitHub Actions steps in recognized deployment workflows.
For new projects the shared contract is `verified-delivery.yml` named
`Verified delivery`, with job `Deploy production` or `Deploy development`.
Three steps must succeed in order. `Deploy revision` rolls out the run's SHA,
`Verify deployed revision` checks that SHA on the target, then
`Verify live user path` exercises the real application. Skip the rollout step
on a no-op. Older retries created more than a day before the scan window may
be missed. Coverage gaps are reported separately.

Live snapshots use Node and Playwright from the private report directory's
`runtime/node_modules/playwright` or the absolute `CC_PLAYWRIGHT_MODULE` path.
Install Chromium there with Playwright. First sightings and unchanged assets
earn no delivery credit. Changes count when checked and intermediate releases
can be missed. See `coverage.csv` for evidence and gaps. Use `matched.csv` to
compare original workflow projects against workspace local agent costs.

GitHub Agent task and review counters come from its private AWS artifact
bucket using the current AWS session. Refresh before the 30-day retention
window expires. Missing counters mean incomplete costs. The report retries
unread records and never needs task logs.

For other agents with no local log, put usage-only JSONL in the report directory's
`imports/` folder. Each record needs a stable `id`, `agent`, project directory
name as `project`, UTC epoch seconds `start` and `end`, and integer token
counts `input`, `cached` and `output`. Include cached reads in input.
Use unique agent and ID pairs. Never import already collected usage.

## Operating model

This repository is the trust root for development under `~/develop`.

The workspace is a solo project operated by a human with AI developers. AI
developers are delegated tools, not independent approving authorities. Their
identity is recorded for attribution; scoped credentials and the effect of an
action define the safety boundary.

## Normal development

```text
request -> branch/worktree -> pull request -> checks -> merge -> deploy -> verify
```

- A clear user request authorizes the requested engineering work.
- Normal code changes use a branch and pull request.
- Parallel developers use separate worktrees.
- A developer may push, open or update a pull request, review it, merge it, and
  deploy it when the relevant checks pass.
- No issue, approval, label, hold period, evidence record, attestation, or
  special merge service is required.
- GitHub commits, pull requests, checks, and deployments are the audit trail.
- The human may pause, close, revert, or override any task.

## Human boundary

Ask once, immediately before an action that is irreversible or has a material
effect outside the repository. Examples include:

- deleting production data or applying a destructive migration;
- changing credentials, access, signing keys, or broad permissions;
- spending money or transferring assets;
- making a legal or public commitment;
- disabling recovery or security controls; or
- deploying a change that has no tested rollback path.

Editing a file is not high risk by itself. Risk follows the action and its
effect. Infrastructure and workflow changes may follow the normal path when
their deployment is reversible.

## Production

- Deploy previews and development environments automatically.
- Deploy production automatically when health checks and rollback are proven.
- Use one explicit human approval only when production impact is irreversible
  or rollback is not safe.
- On failure, roll back first and report the result. Do not create paperwork as
  a substitute for recovery.

## Retired systems

The following are not governance requirements:

- `agentd` leases, verifier images, evidence schemas, or publication brokers;
- bot or human approval ceremonies;
- protected-path approval commands;
- review and merge label state machines;
- merge hold periods or polling merge queues;
- mandatory issue intake, issue-quality forms, or backlog WIP gates.

The `cenetex/agent` runtime may still create branches and pull requests, run
checks, and report status. It must use native GitHub merge and deployment state
instead of maintaining a second governance control plane.

See `AGENTS.md` for the short workspace policy,
`DEVELOP_REPO_HYGIENE_CONTRACT.md` for repository hygiene, and
`INTEROP_CONTRACTS.md` for the shared log, identity, and protocol contracts
between repositories.
