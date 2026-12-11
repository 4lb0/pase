"""Past-session discovery from OpenCode, Claude Code and pi stores."""

from __future__ import annotations

import json
import sqlite3
import unittest
from unittest import mock

from pase import history

from helpers import PaseTest


class HistoryTest(PaseTest):
    def opencode_db(self) -> None:
        conn = sqlite3.connect(self.opencode_path)
        try:
            conn.executescript(
                """
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT,
                    slug TEXT, title TEXT, time_created INTEGER,
                    time_updated INTEGER, time_archived INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    type TEXT NOT NULL, seq INTEGER NOT NULL,
                    time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
                    data TEXT NOT NULL
                );
                """
            )
            sessions = [
                ("ses_real", None, "/tmp/real", "real-session", "Real work",
                 1_000_000, 3_000_000, None,
                 "Fix the login bug"),
                ("ses_archived", None, "/tmp/old", "archived", "Archived",
                 1_000_000, 4_000_000, 4_100_000, "archived prompt"),
                ("ses_child", "ses_real", "/tmp/real", "child", "Child",
                 1_000_000, 5_000_000, None, "child prompt"),
                ("ses_pase", None, "/tmp/pase", "pase", "Looks real",
                 1_000_000, 6_000_000, None,
                 "Do not use tools. Return only the requested JSON.\n\nYou write..."),
                ("ses_pase_title", None, "/tmp/pase", "pase2", "PASE summary",
                 1_000_000, 6_500_000, None, "hello"),
            ]
            for sid, parent, directory, slug, title, created, updated, archived, text in sessions:
                conn.execute(
                    "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, parent, directory, slug, title, created, updated, archived),
                )
                conn.execute(
                    "INSERT INTO session_message VALUES (?, ?, 'user', 1, ?, ?, ?)",
                    (f"m_{sid}", sid, created, updated,
                     json.dumps({"time": {"created": created}, "text": text})),
                )
            conn.commit()
        finally:
            conn.close()

    def claude_project(self, name: str, sid: str, entries: list) -> None:
        project = self.claude_dir / name
        project.mkdir(parents=True, exist_ok=True)
        with (project / f"{sid}.jsonl").open("w", encoding="utf-8") as fh:
            for entry in entries:
                fh.write(json.dumps(entry) + "\n")

    def pi_project(self, name: str, sid: str, entries: list) -> None:
        root = self.tmp / "pi"
        project = root / name
        project.mkdir(parents=True, exist_ok=True)
        with (project / f"2026-12-10T00-00-00-000Z_{sid}.jsonl").open(
            "w", encoding="utf-8"
        ) as fh:
            for entry in entries:
                fh.write(json.dumps(entry) + "\n")
        self.cfg.pi_dir = str(root)

    def test_discovers_all_sources_skips_archived_children_and_pase(self):
        self.opencode_db()
        self.claude_project("proj", "claude-1", [
            {"type": "user", "uuid": "u1", "cwd": "/tmp/claude",
             "timestamp": "2026-12-09T10:00:00Z",
             "message": {"role": "user", "content": "A real Claude prompt"}},
            {"type": "ai-title", "aiTitle": "Claude work"},
        ])
        self.pi_project("--tmp-pi--", "pi-1", [
            {"type": "session", "id": "pi-1", "cwd": "/tmp/pi",
             "timestamp": "2026-12-08T10:00:00Z"},
            {"type": "message", "timestamp": "2026-12-08T10:01:00Z",
             "message": {"role": "user",
                         "content": [{"type": "text", "text": "A real pi prompt"}]}},
            {"type": "session_info", "name": "Pi work"},
        ])

        rows = history.discover(self.cfg)
        keys = {row.key: row for row in rows}
        self.assertIn("opencode:ses_real", keys)
        self.assertIn("claude:claude-1", keys)
        self.assertIn("pi:pi-1", keys)
        self.assertNotIn("opencode:ses_archived", keys)
        self.assertNotIn("opencode:ses_child", keys)
        self.assertNotIn("opencode:ses_pase", keys)
        self.assertNotIn("opencode:ses_pase_title", keys)
        self.assertEqual(keys["claude:claude-1"].title, "Claude work")
        self.assertEqual(keys["claude:claude-1"].cwd, "/tmp/claude")
        self.assertEqual(keys["pi:pi-1"].title, "Pi work")
        self.assertEqual(keys["pi:pi-1"].cwd, "/tmp/pi")
        self.assertEqual(keys["opencode:ses_real"].title, "Real work")
        self.assertEqual(keys["opencode:ses_real"].last_activity, 3000.0)

    def test_claude_pase_prompt_is_ignored(self):
        self.claude_project("proj", "claude-pase", [
            {"type": "user", "uuid": "u1",
             "timestamp": "2026-12-09T10:00:00Z",
             "message": {"role": "user",
                         "content": "Do not use tools. Return only the requested JSON."}},
        ])
        self.assertEqual(history.discover(self.cfg), [])

    def test_index_reuses_results_until_the_ttl_expires(self):
        rows = [history.PastSession(kind="claude", session_id="x", title="X")]
        with mock.patch("pase.history.discover", return_value=rows) as discover:
            index = history.HistoryIndex(ttl=10)
            self.assertEqual(index.sessions(self.cfg, now=100), rows)
            self.assertEqual(index.sessions(self.cfg, now=105), rows)
            self.assertEqual(discover.call_count, 1)
            index.sessions(self.cfg, now=111)
            self.assertEqual(discover.call_count, 2)
            index.clear()
            index.sessions(self.cfg, now=112)
            self.assertEqual(discover.call_count, 3)

    def test_pase_session_detection(self):
        self.assertTrue(history.is_pase_session("PASE summary"))
        self.assertTrue(history.is_pase_session("pase summary 12"))
        self.assertTrue(history.is_pase_session(
            "", "Do not use tools. Return only the requested JSON."
        ))
        self.assertFalse(history.is_pase_session("Real work", "Fix the login bug"))


if __name__ == "__main__":
    unittest.main()
