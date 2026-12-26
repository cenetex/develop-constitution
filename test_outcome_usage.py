import json
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from outcome_usage import collect


class UsageTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / "work"
        self.project = self.root / "sample"
        self.project.mkdir(parents=True)
        env = patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                         CLAUDE_CONFIG_DIR=str(self.home / ".claude"))
        env.start()
        self.addCleanup(env.stop)

    def write(self, filename, rows):
        path = self.home / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_counter_deltas_across_window_archive_and_fork(self):
        def event(t, kind, **payload):
            return dict(timestamp=t, type=kind, payload=payload)

        def usage(n):
            return dict(input_tokens=n, cached_input_tokens=n // 2, output_tokens=n // 4)

        def count(t, n):
            return event(t, "event_msg", type="token_count", info=dict(total_token_usage=usage(n)))

        rows = [
            event(10, "session_meta", id="thread", cwd=str(self.root), source={"subagent": {}}),
            event(2, "session_meta", id="parent", cwd=str(self.home)),
            count(3, 12345), count(11, 40),
            event(12, "event_msg", type="task_started"),
            event(12, "turn_context", cwd=str(self.root / ".worktrees/sample/feature")),
            event(13, "token_usage_record", thread_id="thread", thread_token_usage=usage(48)),
            count(13, 48), count(14, 40), count(15, 60), count(16, 90),
        ]
        for directory in ("sessions", "archived_sessions"):
            self.write(".codex/" + directory + "/log.jsonl", rows)
        samples, warnings = collect(self.root, 12, 16)
        self.assertFalse(warnings)
        self.assertEqual(samples, [
            dict(project="sample", agent="codex-worker", start=12, end=13, input=8, cached=4, output=2),
            dict(project="sample", agent="codex-worker", start=13, end=15, input=12, cached=6, output=3)
        ])

    def test_truncated_first_record_counts_only_its_own_usage(self):
        self.write(".codex/sessions/partial.jsonl", [
            dict(type="session_meta", timestamp=1, payload=dict(id="s", cwd=str(self.root))),
            dict(type="token_usage_record", timestamp=4, payload=dict(
                usage=dict(input_tokens=5, output_tokens=1),
                thread_token_usage=dict(input_tokens=150, output_tokens=81))),
            dict(type="token_usage_record", timestamp=5, payload=dict(
                thread_token_usage=dict(input_tokens=156, output_tokens=83))),
        ])
        samples, warnings = collect(self.root, 1, 6)
        self.assertEqual([(r["input"], r["output"]) for r in samples], [(5, 1), (6, 2)])
        self.assertIn("1 Codex first records with prior unallocated usage", warnings)

    def test_claude_split_messages_and_outside_workspace(self):
        usage = dict(input_tokens=10, cache_creation_input_tokens=8, cache_read_input_tokens=30, output_tokens=5)
        record = dict(cwd=str(self.root), type="assistant", timestamp="1970-01-01T00:00:20Z",
                      message=dict(id="private", usage=usage, content="private"))
        self.write(".claude/projects/test/subagents/log.jsonl", [
            dict(type="user", timestamp=8), record, dict(record, timestamp=21),
            dict(record, cwd=str(self.home), message=dict(id="outside", usage=usage))
        ])
        self.assertEqual(collect(self.root, 10, 25), ([
            dict(project="_workspace", agent="claude-worker", start=10, end=20, input=48, cached=30, output=5)
        ], []))
        self.assertEqual(collect(self.root, 21, 25)[0], [])

    def test_transcript_and_opencode_message(self):
        folder = self.home / ".gemini/antigravity-cli"
        folder.mkdir(parents=True)
        db = sqlite3.connect(folder / "conversation_summaries.db")
        db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,parent_conversation_id)")
        db.execute("INSERT INTO conversation_summaries VALUES(?,?,?)", ("id", json.dumps([self.project.as_uri()]), "p"))
        db.commit()
        db.close()
        for name in ("transcript", "transcript_full"):
            self.write(".gemini/antigravity-cli/brain/id/.system_generated/logs/" + name + ".jsonl", [
                dict(type="USER_INPUT", created_at=2),
                dict(type="PLANNER_RESPONSE", step_index=2, created_at=6, input_tokens=4,
                     cache_read_tokens=11, output_tokens=7)
            ])
        folder = self.home / ".local/share/opencode"
        folder.mkdir(parents=True)
        db = sqlite3.connect(folder / "opencode.db")
        db.execute("CREATE TABLE session(id,directory,parent_id)")
        db.execute("CREATE TABLE message(id,session_id,data)")
        db.execute("INSERT INTO session VALUES(1,?,NULL)", (str(self.project),))
        data = dict(role="assistant", time=dict(created=5100, completed=9300),
                    tokens=dict(input=7, output=16, reasoning=9, cache=dict(read=14, write=3)))
        db.execute("INSERT INTO message VALUES(2,1,?)", (json.dumps(data),))
        db.commit()
        db.close()
        self.assertEqual(collect(self.root, 0, 10), ([
            dict(project="sample", agent="antigravity-worker", start=2, end=6, input=15, cached=11, output=7),
            dict(project="sample", agent="opencode", start=5, end=9, input=24, cached=14, output=25)
        ], []))


if __name__ == "__main__":
    unittest.main()
