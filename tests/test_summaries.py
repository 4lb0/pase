"""Conversation-only summary generation: parsing, close rules and chunking."""

from __future__ import annotations

import json
import time
from unittest import mock

from pase import db, summaries
from pase.models import CLOSE_KEEP, CLOSE_NEEDS_USER, CLOSE_SAFE

from helpers import PaseTest


def reply(**overrides) -> str:
    data = {
        "title": "Login fix",
        "what": "You fixed the login flow and added a test.",
        "story": ("You read the auth module. The session check was inverted. "
                  "You corrected it and added a regression test. The suite "
                  "passed locally."),
        "close_verdict": "keep_open",
        "close_reason": "The full suite still has to run.",
        "next_action": "Run the full test suite.",
    }
    data.update(overrides)
    return json.dumps(data)


class ParseSummaryTest(PaseTest):
    def test_parses_fenced_json_and_coerces_fields(self):
        raw = "```json\n" + json.dumps({
            "title": "  **Login fix**  ",
            "what": ["You fixed login.", "A test was added."],
            "story": ["Read auth.", "Fixed the check."],
            "close_verdict": "keep-open",
            "close_reason": "Suite pending.",
            "next_action": ["run pytest", "then curl /login"],
        }) + "\n```"
        summary = summaries.parse_summary(raw)
        self.assertEqual(summary.title, "Login fix")
        self.assertIn("You fixed login.; A test was added.", summary.what)
        self.assertEqual(summary.close_verdict, CLOSE_KEEP)
        self.assertIn("run pytest; then curl /login", summary.next_action)

    def test_placeholders_and_empty_reply_are_rejected(self):
        with self.assertRaises(summaries.analysis.LLMInvalid):
            summaries.parse_summary("not json")
        with self.assertRaises(summaries.analysis.LLMInvalid):
            summaries.parse_summary(json.dumps({
                "title": "done", "what": "n/a", "story": "todo",
                "close_verdict": "keep_open", "close_reason": "",
                "next_action": "",
            }))

    def test_unknown_verdict_defaults_to_keep_open(self):
        summary = summaries.parse_summary(reply(close_verdict="maybe"))
        self.assertEqual(summary.close_verdict, CLOSE_KEEP)

    def test_short_title_is_capped(self):
        summary = summaries.parse_summary(reply(title="word " * 60))
        self.assertLessEqual(len(summary.title), 90)
        self.assertTrue(summary.title.endswith("…"))


class ConservativeCloseTest(PaseTest):
    def entries(self, *specs):
        return [(kind, text) for kind, text in specs]

    def test_safe_requires_a_complete_assistant_conclusion(self):
        summary = summaries.parse_summary(reply(
            close_verdict="safe_to_close", close_reason="Done.",
            next_action="run tests",
        ))
        done = summaries.finalize_summary(
            summary,
            self.entries(("user", "fix it"), ("assistant",
                                             "Fixed the check. Tests pass.")),
            {"status": "awaiting"},
        )
        self.assertEqual(done.close_verdict, CLOSE_SAFE)
        self.assertEqual(done.next_action, "")

    def test_safe_is_rejected_when_the_assistant_asks_a_question(self):
        summary = summaries.parse_summary(reply(
            close_verdict="safe_to_close", close_reason="Done.",
            next_action="",
        ))
        kept = summaries.finalize_summary(
            summary,
            self.entries(("user", "fix it"),
                         ("assistant", "Should I also update the docs?")),
            {"status": "awaiting"},
        )
        self.assertEqual(kept.close_verdict, CLOSE_KEEP)
        self.assertIn("did not clearly end", kept.close_reason)
        self.assertTrue(kept.next_action)

    def test_safe_is_rejected_when_the_user_spoke_last(self):
        summary = summaries.parse_summary(reply(close_verdict="safe_to_close"))
        kept = summaries.finalize_summary(
            summary,
            self.entries(("assistant", "Done. Tests pass."),
                         ("user", "great, also add a changelog")),
            {"status": "awaiting"},
        )
        self.assertEqual(kept.close_verdict, CLOSE_KEEP)

    def test_needs_user_only_survives_for_a_blocked_status(self):
        summary = summaries.parse_summary(reply(close_verdict="needs_user"))
        kept = summaries.finalize_summary(
            summary,
            self.entries(("user", "go"), ("assistant", "Which branch?")),
            {"status": "awaiting"},
        )
        self.assertEqual(kept.close_verdict, CLOSE_KEEP)

        summary = summaries.parse_summary(reply(close_verdict="needs_user"))
        needs = summaries.finalize_summary(
            summary,
            self.entries(("user", "go"), ("assistant", "Which branch?")),
            {"status": "question"},
        )
        self.assertEqual(needs.close_verdict, CLOSE_NEEDS_USER)


class SummarizeSessionTest(PaseTest):
    def seed(self, conn, text="Fix the login bug", key="claude:sum"):
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, name, cwd, project, "
            "status, confirmed, transcript_kind, transcript_path, "
            "last_activity, last_seen, detached, analyzed_upto, created_at, "
            "updated_at) VALUES (?, 'claude', ?, 'orig', '/tmp/proj', 'proj', "
            "'awaiting', 1, 'jsonl', '/tmp/t', ?, ?, 0, 0, ?, ?)",
            (key, key.split(":", 1)[1], now, now, now, now),
        )
        conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, 'u1', ?, 'user', 'user', ?, NULL, ?)",
            (key, now, text, now),
        )
        conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, 'a1', ?, 'assistant', 'assistant', "
            "'Fixed it. All tests pass.', NULL, ?)",
            (key, now, now),
        )
        conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, 't1', ?, 'tool', 'tool', "
            "'Bash: pytest -q secret-tool-output', NULL, ?)",
            (key, now, now),
        )
        conn.commit()
        return conn.execute(
            "SELECT * FROM sessions WHERE key=?", (key,)
        ).fetchone()

    def test_prompt_contains_conversation_but_no_tools_and_stores_upto(self):
        conn = self.connect()
        session = self.seed(conn)
        captured = {}

        def fake_chat(cfg, messages, schema=None, schema_name="snapshot"):
            captured["body"] = messages[-1]["content"]
            captured["schema"] = schema
            return reply()

        with mock.patch("pase.analysis._chat", side_effect=fake_chat):
            summary = summaries.summarize_session(conn, self.cfg, session)

        self.assertIn("Fix the login bug", captured["body"])
        self.assertIn("Fixed it. All tests pass.", captured["body"])
        self.assertNotIn("pytest", captured["body"])
        self.assertNotIn("secret-tool-output", captured["body"])
        self.assertEqual(captured["schema"], summaries.SUMMARY_SCHEMA)
        self.assertEqual(summary.upto_event_id, db.latest_event_id(
            conn, "claude:sum"
        ))
        self.assertEqual(summary.title, "Login fix")

    def test_chunked_conversation_uses_map_then_reduce(self):
        conn = self.connect()
        session = self.seed(conn, text="start " + "hello world " * 400)
        for index in range(40):
            conn.execute(
                "INSERT INTO events (session_key, event_id, ts, kind, role, "
                "text, tool, created_at) VALUES (?, ?, ?, 'assistant', "
                "'assistant', ?, NULL, ?)",
                ("claude:sum", f"a{index + 2}", time.time(),
                 f"step {index} " + "some prose here " * 250, time.time()),
            )
        conn.commit()

        calls = []

        def fake_chat(cfg, messages, schema=None, schema_name="snapshot"):
            calls.append(messages[-1]["content"])
            if schema is None:
                return "The engineer made progress on the login flow."
            return reply(close_verdict="keep_open")

        with mock.patch("pase.analysis._chat", side_effect=fake_chat):
            summaries.summarize_session(conn, self.cfg, session)

        self.assertGreater(len(calls), 2)
        self.assertIn("CHUNK SUMMARIES", calls[-1])
        self.assertIn("LATEST MESSAGES", calls[-1])
        self.assertTrue(any("SLICE 1 OF" in call for call in calls))
        self.assertFalse(any("pytest" in call for call in calls))

    def test_no_events_never_calls_the_model(self):
        conn = self.connect()
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, name, cwd, project, "
            "status, confirmed, transcript_kind, transcript_path, "
            "last_activity, last_seen, detached, analyzed_upto, created_at, "
            "updated_at) VALUES ('claude:empty', 'claude', 'empty', 'e', "
            "'/tmp/p', 'p', 'awaiting', 1, 'jsonl', '/tmp/t', ?, ?, 0, 0, ?, ?)",
            (now, now, now, now),
        )
        conn.commit()
        session = conn.execute(
            "SELECT * FROM sessions WHERE key='claude:empty'"
        ).fetchone()
        with mock.patch("pase.analysis._chat") as chat:
            with self.assertRaises(summaries.analysis.LLMInvalid):
                summaries.summarize_session(conn, self.cfg, session)
        chat.assert_not_called()
