"""Shared fixtures for the PASE test suite."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pase import config, db
from pase.models import DiscoveredSession


class PaseTest(unittest.TestCase):
    """Temp state DB + isolated env + a parsed config."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.claude_dir = self.tmp / "claude"
        self.claude_dir.mkdir()
        self.opencode_path = self.tmp / "opencode.db"

        self._env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "PASE_DB": str(self.tmp / "state.db"),
                "PASE_CONFIG": str(self.tmp / "missing-config.toml"),
                "PASE_NO_LLM": "1",
                "PASE_CLAUDE_DIR": str(self.claude_dir),
                "PASE_OPENCODE_DB": str(self.opencode_path),
                "PASE_LLM_BASE_URL": "http://127.0.0.1:9/v1",
                "PASE_LLM_MODEL": "test-model",
                "PASE_LLM_API_KEY": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        self._env.start()
        self._sessions_ls = mock.patch("pase.sessions_ls.find_sessions_ls",
                                       return_value="/bin/false")
        self._sessions_ls.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._sessions_ls.stop)
        self.addCleanup(self._tmpdir.cleanup)

        self.cfg = config.load_config()
        self.cfg.no_llm = True
        self.cfg.llm_timeout = 2
        self.cfg.hide_working = True
        # The host may have pi installed; tests that exercise the OpenCode
        # backend must not silently switch. Preference tests opt back in.
        self.cfg.prefer_pi = False

    # -- helpers -------------------------------------------------------
    def legacy_defaults(self) -> None:
        """Opt back into the pre-v2 session auto-flow for legacy coverage."""
        self.cfg.sync_auto_items = True
        self.cfg.only_checkpointed = False
        self.cfg.max_rows = 100

    def connect(self) -> sqlite3.Connection:
        conn = db.open_db(self.cfg.db_path)
        self.addCleanup(conn.close)
        return conn

    def claude_file(self, entries: list, sid: str = "sess-1") -> Path:
        path = self.claude_dir / f"{sid}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for entry in entries:
                if isinstance(entry, str):
                    fh.write(entry + "\n")
                else:
                    fh.write(json.dumps(entry) + "\n")
        return path

    def claude_session(
        self,
        entries: list | None = None,
        sid: str = "sess-1",
        status: str = "awaiting",
        cwd: str | None = None,
    ) -> DiscoveredSession:
        if entries is None:
            entries = basic_claude_entries()
        path = self.claude_file(entries, sid)
        return DiscoveredSession(
            kind="claude",
            session_id=sid,
            status=status,
            name="test session",
            cwd=cwd or str(self.tmp / "proj"),
            last_activity=1_700_000_000,
            confirmed=True,
            tmux_target="dev:1.0",
            tmux_pane="%1",
            transcript_kind="jsonl",
            transcript_path=str(path),
        )

    def opencode_session(self, sid: str = "ses_1", status: str = "awaiting") -> DiscoveredSession:
        if not self.opencode_path.exists():
            make_opencode_db(self.opencode_path, sid)
        return DiscoveredSession(
            kind="opencode",
            session_id=sid,
            status=status,
            name="opencode test",
            cwd=str(self.tmp / "proj"),
            last_activity=1_700_000_100,
            confirmed=True,
            tmux_target="dev:2.0",
            tmux_pane="%2",
            transcript_kind="sqlite",
            transcript_path=str(self.opencode_path),
        )

    def run_sync(self, sessions: list[DiscoveredSession], analyze: bool | None = None):
        from pase import sync

        return sync.run(
            self.cfg,
            analyze=self.cfg.no_llm if analyze is None else analyze,
            discover=lambda: list(sessions),
            log=lambda *_: None,
        )


def basic_claude_entries() -> list:
    sid = "sess-1"
    return [
        {"type": "mode", "mode": "normal", "sessionId": sid},
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-11-30T01:00:00.000Z",
            "message": {
                "role": "user",
                "content": "Fix the login bug and add a regression test in src/auth.py",
            },
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-11-30T01:01:00.000Z",
            "message": {
                "id": "msg_1",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will inspect the auth module."},
                    {"type": "tool_use", "id": "t1", "name": "Read",
                     "input": {"file_path": "src/auth.py"}},
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-11-30T01:01:30.000Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1",
                     "content": "x" * 5000},
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-11-30T01:02:00.000Z",
            "message": {
                "id": "msg_2",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Found it: the session check is inverted. Test added."},
                    {"type": "tool_use", "id": "t2", "name": "Edit",
                     "input": {"file_path": "src/auth.py"}},
                    {"type": "tool_use", "id": "t3", "name": "Bash",
                     "input": {"command": "pytest -q tests/test_auth.py"}},
                ],
            },
        },
        {"type": "system", "subtype": "compact_boundary", "uuid": "c1",
         "timestamp": "2026-11-30T01:03:00.000Z", "content": "context compacted"},
    ]


def make_opencode_db(path: Path, sid: str = "ses_1") -> None:
    """Create a tiny current-schema OpenCode DB with both message formats."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT,
                title TEXT, time_created INTEGER, time_updated INTEGER
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE UNIQUE INDEX session_message_session_seq_idx
                ON session_message (session_id, seq);
            CREATE TABLE session_part (
                message_id TEXT NOT NULL, session_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL, type TEXT NOT NULL, call_id TEXT,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY (message_id, ordinal)
            );
            """
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, NULL, ?, ?, ?, ?)",
            (sid, "/tmp/proj", "test", 1, 2),
        )
        messages = [
            ("m1", "user", 1, 1000,
             {"time": {"created": 1000},
              "text": "Add a --json flag to the CLI and test it"}),
            ("m2", "assistant", 2, 2000,
             {"time": {"created": 2000}, "content": []}),
            ("m3", "assistant", 3, 3000,
             {"time": {"created": 3000},
              "content": [{"type": "text", "text": "Embedded old format text."},
                          {"type": "tool", "name": "read",
                           "state": {"input": {"file_path": "pkg/cli.py"}}}]}),
            ("m4", "idle", 4, 4000, {"time": {"created": 4000}}),
        ]
        for mid, mtype, seq, created, data in messages:
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
                (mid, sid, mtype, seq, created, created, json.dumps(data)),
            )
        parts = [
            ("m2", 0, "reasoning", 2000,
             {"type": "reasoning", "text": "internal chain of thought"}),
            ("m2", 1, "text", 2001,
             {"type": "text", "text": "I will add the flag and a test."}),
            ("m2", 2, "tool", 2002,
             {"type": "tool", "name": "shell",
              "state": {"input": {"command": "pytest -q"}}}),
        ]
        for mid, ordinal, ptype, created, data in parts:
            conn.execute(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                (mid, sid, ordinal, ptype, created, created, json.dumps(data)),
            )
        conn.commit()
    finally:
        conn.close()


def add_opencode_message(path: Path, sid: str, mid: str, seq: int, text: str,
                         mtype: str = "user") -> None:
    conn = sqlite3.connect(path)
    try:
        created = 1000 + seq * 1000
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (mid, sid, mtype, seq, created, created,
             json.dumps({"time": {"created": created}, "text": text})),
        )
        conn.commit()
    finally:
        conn.close()


def add_opencode_assistant_message(
    path: Path, sid: str, mid: str, seq: int
) -> None:
    """An assistant row whose parts arrive later (streaming)."""
    conn = sqlite3.connect(path)
    try:
        created = 1000 + seq * 1000
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, 'assistant', ?, ?, ?, ?)",
            (mid, sid, seq, created, created,
             json.dumps({"time": {"created": created}, "content": []})),
        )
        conn.commit()
    finally:
        conn.close()


def add_opencode_part(
    path: Path,
    sid: str,
    mid: str,
    ordinal: int,
    text: str,
    ptype: str = "text",
) -> None:
    conn = sqlite3.connect(path)
    try:
        stamp = 999_000_000 + ordinal * 1000
        conn.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            (mid, sid, ordinal, ptype, stamp, stamp,
             json.dumps({"type": ptype, "text": text})),
        )
        conn.commit()
    finally:
        conn.close()


def update_opencode_part(
    path: Path, mid: str, ordinal: int, text: str, stamp: int = 999_999_999_000
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE session_part SET data=?, time_updated=? "
            "WHERE message_id=? AND ordinal=?",
            (json.dumps({"type": "text", "text": text}), stamp, mid, ordinal),
        )
        conn.commit()
    finally:
        conn.close()


class FakeResponse:
    def __init__(self, content: str, usage: dict | None = None):
        payload = {"choices": [{"message": {"content": content}}]}
        if usage is not None:
            payload["usage"] = usage
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False
