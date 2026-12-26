"""Read local usage metadata without exporting session text or identifiers."""

import json
import os
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit


def _time(value):
    if isinstance(value, str):
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is not None:
            return int(date.timestamp())
    if type(value) in (int, float):
        return int(value)
    raise ValueError()


def _project(root, cwd):
    if not cwd:
        return "_unknown"
    path = Path(os.path.normpath(cwd))
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        if ".codex" in path.parts and "worktrees" in path.parts:
            i = path.parts.index("worktrees")
            if len(path.parts) > i + 2 and (root / path.parts[i + 2]).is_dir():
                return path.parts[i + 2]
        return None
    if not parts:
        return "_workspace"
    if parts[0] in (".worktrees", "agent-worktrees"):
        if len(parts) > 1 and (root / parts[1]).is_dir():
            return parts[1]
        return "_unknown"
    return parts[0] if (root / parts[0]).is_dir() else "_unknown"


@contextmanager
def _reader(path):
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    try:
        from compression import zstd
    except ImportError:
        with subprocess.Popen(["zstd", "-dc", "--", str(path)],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            yield proc.stdout
            proc.stdout.close()
            if proc.wait():
                raise OSError()
    else:
        try:
            with zstd.open(path, "rb") as stream:
                yield stream
        except zstd.ZstdError as error:
            raise OSError() from error


def _rows(path, issues, codex=False):
    with _reader(path) as stream:
        for line in stream:
            if codex and not any(key in line[:256] for key in (
                b'"session_meta"', b'"turn_context"', b'"event_msg"', b'"token_usage_record"'
            )):
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row
            except ValueError:
                issues["unparseable lines"] += 1


def _count(value):
    if type(value) != int or value < 0:
        raise ValueError()
    return value


def _counts(data):
    return (_count(data["input_tokens"]), _count(data.get("cached_input_tokens", 0)),
            _count(data["output_tokens"]))


def _codex(path, emit, issues):
    session = None
    modern = False
    previous = (0, 0, 0)
    start = None
    for row in _rows(path, issues, True):
        p = row.get("payload")
        if not isinstance(p, dict):
            continue
        kind = row.get("type")
        if kind == "session_meta" and session is None:
            session = p.get("id") or p.get("session_id") or str(path)
            source = p.get("source")
            worker = source == "subagent" or (isinstance(source, dict) and "subagent" in source)
            agent = "codex-worker" if worker or p.get("parent_thread_id") else "codex"
            cwd = p.get("cwd")
            created = _time(p.get("timestamp") or row["timestamp"])
            start = created
            continue
        if session is None:
            continue
        end = _time(row["timestamp"])
        if end < created:
            continue
        if kind == "turn_context":
            cwd = p.get("cwd") or cwd
            continue
        if kind == "event_msg" and p.get("type") == "task_started":
            start = end
            continue
        if kind == "event_msg" and p.get("type") in ("task_complete", "turn_aborted"):
            start = None
            continue
        if kind == "token_usage_record":
            if p.get("thread_id", session) != session:
                continue
            usage = p.get("thread_token_usage")
            modern = modern or bool(usage)
        elif kind == "event_msg" and p.get("type") == "token_count":
            usage = (p.get("info") or {}).get("total_token_usage")
        else:
            continue
        if not usage:
            continue
        current = _counts(usage)
        if current == previous:
            continue
        delta = tuple(a - b for a, b in zip(current, previous))
        if min(delta) < 0:
            if not modern or kind == "token_usage_record":
                issues["Codex counter regressions ignored"] += 1
            continue
        if not any(previous) and p.get("usage") and _counts(p["usage"]) != current:
            delta = _counts(p["usage"])
            issues["Codex first records with prior unallocated usage"] += 1
        emit((session, current), cwd, agent, start, end, *delta)
        previous = current
        start = end


def _claude(path, emit, issues):
    start = None
    for row in _rows(path, issues):
        if row.get("type") == "user":
            start = _time(row["timestamp"])
        if row.get("type") != "assistant":
            continue
        message = row.get("message") or {}
        usage = message.get("usage")
        key = message.get("id") or row.get("requestId")
        if not usage or not key:
            issues["Claude records without usage or ID"] += 1
            continue
        end = _time(row["timestamp"])
        cached = _count(usage.get("cache_read_input_tokens", 0))
        inputs = _count(usage["input_tokens"]) + cached + _count(usage.get("cache_creation_input_tokens", 0))
        worker = row.get("isSidechain") or "subagents" in path.parts
        emit(("claude", key), row.get("cwd"), "claude-worker" if worker else "claude",
             start, end, inputs, cached, _count(usage["output_tokens"]))
        start = end


def _antigravity(home, since, emit, issues):
    directory = home / ".gemini/antigravity-cli"
    db = directory / "conversation_summaries.db"
    if not db.is_file():
        return
    if Path(str(db) + "-wal").exists():
        issues["Antigravity workspace index may exclude pending writes"] += 1
    with closing(sqlite3.connect(db.as_uri() + "?immutable=1", uri=True)) as conn:
        for ident, uris, parent in conn.execute(
            "SELECT conversation_id, workspace_uris, parent_conversation_id FROM conversation_summaries"
        ):
            if not ident or Path(ident).name != ident:
                continue
            paths = json.loads(uris or "[]")
            cwd = unquote(urlsplit(paths[0]).path) if len(paths) == 1 else None
            logs = directory / "brain" / ident / ".system_generated/logs"
            transcript = logs / "transcript_full.jsonl"
            if not transcript.exists():
                transcript = logs / "transcript.jsonl"
            if not transcript.exists():
                issues["Antigravity conversations missing transcripts (all dates)"] += 1
                continue
            if transcript.stat().st_mtime < since:
                continue
            start = None
            for row in _rows(transcript, issues):
                if row.get("type") == "USER_INPUT":
                    start = _time(row["created_at"])
                if row.get("type") != "PLANNER_RESPONSE":
                    continue
                if "input_tokens" not in row or "output_tokens" not in row:
                    issues["Antigravity planner steps without usage"] += 1
                    continue
                end = _time(row["created_at"])
                cached = _count(row.get("cache_read_tokens", 0))
                emit((ident, row["step_index"]), cwd, "antigravity-worker" if parent else "antigravity",
                     start, end, _count(row["input_tokens"]) + cached, cached, _count(row["output_tokens"]))
                start = end


def _opencode(home, since, until, emit):
    db = home / ".local/share/opencode/opencode.db"
    if not db.is_file():
        return
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("""
            SELECT m.id, s.directory, s.parent_id, json_extract(m.data,'$.tokens'),
                   json_extract(m.data,'$.time.created'), json_extract(m.data,'$.time.completed')
            FROM message m JOIN session s ON m.session_id=s.id
            WHERE json_extract(m.data,'$.role')='assistant'
            AND json_extract(m.data,'$.time.completed') >= ?
            AND json_extract(m.data,'$.time.completed') < ?
        """, (since * 1000, until * 1000))
        for ident, cwd, parent, data, start, end in rows:
            usage = json.loads(data)
            cache = usage.get("cache", {})
            cached = _count(cache.get("read", 0))
            emit(("opencode", ident), cwd, "opencode-worker" if parent else "opencode",
                 start // 1000, end // 1000, _count(usage["input"]) + cached + _count(cache.get("write", 0)),
                 cached, _count(usage["output"]) + _count(usage.get("reasoning", 0)))


def _missing_codex(codex, root, since, until, issues):
    states = sorted(codex.glob("state_[0-9]*.sqlite"))
    if not states:
        return
    with closing(sqlite3.connect(states[-1].as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("""
            SELECT cwd, rollout_path FROM threads
            WHERE updated_at >= ? AND created_at < ? AND tokens_used > 0
        """, (since, until))
        for cwd, name in rows:
            if _project(root, cwd) and name:
                path = Path(name)
                if not path.is_file() and not Path(str(path) + ".zst").is_file():
                    issues["Codex threads overlapping window with no local log"] += 1


def collect(root: Path, since: int, until: int):
    home = Path.home()
    issues = Counter()
    samples = []
    seen = set()

    def emit(key, cwd, agent, start, end, inputs, cached, output):
        if end >= until or key in seen or not (inputs or output):
            return
        seen.add(key)
        if end < since:
            return
        project = _project(root, cwd)
        if not project:
            return
        if cached > inputs:
            issues["usage records with inconsistent cache counts"] += 1
            return
        if start is None or start > end:
            issues["records without a usable start time"] += 1
            start = end
        samples.append(dict(project=project, agent=agent, start=max(since, start),
                            end=end, input=inputs, cached=cached, output=output))

    codex = Path(os.getenv("CODEX_HOME", home / ".codex"))
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR", home / ".claude"))
    errors = (OSError, ValueError, TypeError, KeyError, OverflowError, EOFError, sqlite3.Error)
    for folder, parser in ((codex / "sessions", _codex), (codex / "archived_sessions", _codex),
                           (claude / "projects", _claude)):
        for path in sorted(folder.rglob("*.jsonl*")):
            if not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            try:
                if path.stat().st_mtime >= since:
                    parser(path, emit, issues)
            except errors:
                issues[parser.__name__[1:] + " unreadable or incomplete logs"] += 1
    try:
        _missing_codex(codex, root, since, until, issues)
    except errors:
        issues["Codex missing-log check unavailable"] += 1
    try:
        _antigravity(home, since, emit, issues)
    except errors:
        issues["Antigravity incomplete scan"] += 1
    try:
        _opencode(home, since, until, emit)
    except errors:
        issues["OpenCode incomplete scan"] += 1
    missing = Counter(s["project"] for s in samples)
    if missing["_unknown"]:
        issues["usage records without a known project"] += missing["_unknown"]
    return sorted(samples, key=lambda s: s["end"]), [f"{count} {name}" for name, count in sorted(issues.items())]
