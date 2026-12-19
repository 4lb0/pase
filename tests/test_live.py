"""The live expanded list: `pase`, `pase returns`, `show`, briefs and the TUI."""

from __future__ import annotations

import io
import json
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from pase import checkpoint, cli, db, history, inbox, live, sessions_ls, tui
from pase.models import DiscoveredSession, SnapshotData, SummaryData

from helpers import FakeResponse, PaseTest

VALID = json.dumps({
    "title": "Login fix",
    "what": "You fixed the login bug and added a regression test.",
    "story": ("You inspected the auth module. The session check was inverted. "
              "You corrected it and added a test."),
    "close_verdict": "keep_open",
    "close_reason": "The full suite still has to run.",
    "next_action": "Run pytest tests/test_auth.py",
})


class LiveFixture(PaseTest):
    def add_session(self, conn, key: str, status: str = "awaiting",
                    name: str | None = None, cwd: str | None = None,
                    activity: int | None = None, detached: int = 0,
                    item: str | None = None,
                    transcript: str = "/tmp/live.jsonl") -> None:
        kind, session_id = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, tmux_target, tmux_pane, status, confirmed, "
            "transcript_kind, transcript_path, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'dev:1.0', '%1', ?, 1, 'jsonl', "
            "?, ?, ?, ?, 0, ?, ?)",
            (
                key, kind, session_id, item,
                name if name is not None else key.split(":")[1],
                cwd or str(self.tmp / "proj"),
                (cwd or str(self.tmp / "proj")).rstrip("/").rsplit("/", 1)[-1],
                status,
                transcript,
                activity if activity is not None else now,
                now,
                detached,
                now,
                now,
            ),
        )
        conn.commit()

    def add_event(self, conn, key: str, event_id: str, kind: str,
                  text: str, ts: int | None = None) -> int:
        cur = conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (key, event_id, ts if ts is not None else time.time(), kind,
             kind, text, int(time.time())),
        )
        conn.commit()
        return int(cur.lastrowid)

    def save_summary(self, conn, key: str, upto: int,
                     title: str = "Human title",
                     verdict: str = "keep_open",
                     next_action: str = "run the tests") -> None:
        db.save_summary(conn, key, SummaryData(
            title=title,
            what="You fixed the login flow.",
            story="You read the module. You fixed the check. Tests passed.",
            close_verdict=verdict,
            close_reason="The suite has not run." if verdict != "safe_to_close"
            else "The conversation ended.",
            next_action=next_action,
            upto_event_id=upto,
        ))

    def discovered(self, key: str, status: str = "awaiting",
                   name: str | None = None, cwd: str | None = None,
                   activity: float | None = None) -> DiscoveredSession:
        kind, session_id = key.split(":", 1)
        return DiscoveredSession(
            kind=kind,
            session_id=session_id,
            status=status,
            name=name if name is not None else key.split(":")[1],
            cwd=cwd or str(self.tmp / "proj"),
            last_activity=activity,
            tmux_target="dev:1.0",
            tmux_pane="%1",
            transcript_kind="jsonl",
            transcript_path="/tmp/live.jsonl",
        )


class LiveViewTest(LiveFixture):
    def test_order_status_name_age_and_expansion_follow_sessions_ls(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:one", status="awaiting", name="Login",
                         activity=now - 30)
        self.add_session(conn, "claude:two", status="working", name="Docs",
                         activity=now - 120)
        self.add_session(conn, "claude:three", status="question", name="API",
                         activity=now - 7200)
        self.add_event(conn, "claude:one", "u1", "user",
                       "Fix the login bug and add a test", now - 50)
        self.add_event(conn, "claude:one", "a1", "assistant",
                       "Found it: the check is inverted.", now - 20)
        self.add_event(conn, "claude:one", "t1", "tool",
                       "Bash: pytest -q", now - 10)

        discovered = [
            self.discovered("claude:three", "question", "API", activity=now - 7200),
            self.discovered("claude:one", "awaiting", "Login", activity=now - 30),
            self.discovered("claude:two", "working", "Docs", activity=now - 120),
        ]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            views = live.build(conn, self.cfg, now=now)

        self.assertEqual(views["source"], "sessions-ls")
        self.assertEqual(
            [v["key"] for v in views["sessions"]],
            ["claude:three", "claude:one", "claude:two"],
        )
        three, one, two = views["sessions"]
        self.assertEqual(three["status"], "question")
        self.assertEqual(two["status"], "working")
        self.assertEqual(one["title"], "Login")
        self.assertEqual(one["age"], "30s")
        self.assertEqual(two["age"], "2m")
        self.assertEqual(three["age"], "2h")
        self.assertEqual(one["why"], "Fix the login bug and add a test")
        self.assertEqual(one["last"]["label"], "assistant")
        self.assertIn("check is inverted", one["last"]["text"])
        self.assertEqual(one["last"]["age"], "20s")
        self.assertEqual(one["next_action"], "")
        self.assertEqual(one["next_source"], None)
        self.assertEqual(one["badges"], ["[unsummarized]"])
        self.assertFalse(one["summarized"])
        self.assertEqual(two["why"], "")
        self.assertEqual(two["last"]["label"], "")

        text = live.render(views)
        self.assertIn("claude", text)
        self.assertIn("Login", text)
        self.assertIn("what: Fix the login bug", text)
        self.assertIn("[unsummarized]", text)
        self.assertNotIn("why:", text)
        self.assertNotIn("git:", text)

    def test_working_session_shows_the_latest_tool_action(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:busy", status="working", name="Audit",
                         activity=now - 5)
        self.add_event(conn, "claude:busy", "u1", "user",
                       "audit this repo", now - 60)
        self.add_event(conn, "claude:busy", "a1", "assistant",
                       "Starting the audit.", now - 30)
        self.add_event(conn, "claude:busy", "t1", "tool",
                       "Bash: rg secret", now - 5)
        discovered = [
            self.discovered("claude:busy", "working", "Audit",
                            activity=now - 5)
        ]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            views = live.build(conn, self.cfg, now=now)
        view = views["sessions"][0]
        self.assertEqual(view["last"]["label"], "tool")
        self.assertIn("rg secret", view["last"]["text"])

    def test_checkpoint_owns_next_and_the_live_and_return_views(self):
        conn = self.connect()
        project = self.tmp / "proj"
        project.mkdir()
        self.add_session(conn, "claude:cp", cwd=str(project))
        item = checkpoint.record(
            conn, self.cfg, "finish sw.ar and curl https://sw.ar/",
            why="ship the landing pages", session_ref="claude:cp",
            project_path=str(project),
        )["id"]

        with mock.patch("pase.sessions_ls.discover", return_value=[
            self.discovered("claude:cp", cwd=str(project)),
        ]):
            view = live.build(conn, self.cfg)["sessions"][0]

        self.assertEqual(
            view["next_action"], "finish sw.ar and curl https://sw.ar/"
        )
        self.assertEqual(view["next_source"], "checkpoint")
        self.assertIn("[unsummarized]", view["badges"])
        self.assertEqual(view["why"], "ship the landing pages")
        self.assertIn("[unsummarized]", live.render({"sessions": [view]}))

        # The checkpoint return list is unrelated and still shows the item.
        returns = inbox.list_views(conn, self.cfg)
        self.assertEqual([v["item"]["id"] for v in returns], [item])
        text = inbox.render_inbox(conn, self.cfg)
        self.assertIn("finish sw.ar", text)

    def test_summary_supplies_title_close_and_next_then_turns_stale(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:summary", activity=now,
                         name="agent title")
        latest = self.add_event(conn, "claude:summary", "u1", "user",
                                "Add the cache", now - 30)
        self.save_summary(conn, "claude:summary", latest, title="Cache handoff",
                          verdict="keep_open", next_action="write the cache test")
        discovered = [self.discovered("claude:summary", activity=now)]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            view = live.build(conn, self.cfg, now=now)["sessions"][0]
        self.assertEqual(view["title"], "Cache handoff")
        self.assertEqual(view["next_action"], "write the cache test")
        self.assertEqual(view["next_source"], "summary")
        self.assertEqual(view["badges"], ["[keep]"])
        self.assertFalse(view["stale"])
        self.assertEqual(view["close_text"], "Not yet — The suite has not run.")

        self.add_event(conn, "claude:summary", "a1", "assistant",
                       "Cache written.", now)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            stale = live.build(conn, self.cfg, now=now)["sessions"][0]
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["badges"], ["[keep]", "[stale]"])

    def test_close_badge_and_blocked_pinning(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:done", status="awaiting", activity=now - 10)
        self.add_session(conn, "claude:blocked", status="approval",
                         activity=now)
        self.add_session(conn, "claude:question", status="question",
                         activity=now - 5)
        latest = self.add_event(conn, "claude:done", "u1", "user", "ship it", now)
        self.save_summary(conn, "claude:done", latest, title="Ship it",
                          verdict="safe_to_close", next_action="")
        discovered = [
            self.discovered("claude:done", "awaiting", activity=now - 10),
            self.discovered("claude:blocked", "approval", activity=now),
            self.discovered("claude:question", "question", activity=now - 5),
        ]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            views = live.build(conn, self.cfg, now=now)["sessions"]
        self.assertEqual(
            [view["key"] for view in views],
            ["claude:blocked", "claude:question", "claude:done"],
        )
        self.assertEqual(views[0]["badges"], ["[needs you]"])
        self.assertEqual(views[1]["badges"], ["[needs you]"])
        self.assertEqual(views[2]["badges"], ["[close]"])
        self.assertEqual(views[2]["close_verdict"], "safe_to_close")

    def test_discovery_failure_falls_back_to_non_detached_db_sessions(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live1", activity=now, name="live one")
        self.add_session(conn, "claude:live2", activity=now - 60,
                         name="live two")
        self.add_session(conn, "claude:gone", activity=now - 10, detached=1)
        with mock.patch(
            "pase.sessions_ls.discover",
            side_effect=sessions_ls.DiscoveryError("sessions-ls exploded"),
        ):
            views = live.build(conn, self.cfg, now=now)
        self.assertEqual(views["source"], "db")
        self.assertEqual(
            [v["key"] for v in views["sessions"]],
            ["claude:live1", "claude:live2"],
        )
        self.assertIn("no live session", live.render(
            {"sessions": []}
        ).lower())

    def test_git_is_kept_in_json_but_not_shown_in_the_human_view(self):
        conn = self.connect()
        self.add_session(conn, "claude:git", cwd=str(self.tmp))
        info = {
            "available": True, "branch": "main", "dirty": True,
            "status_short": " M app.py", "ahead": 0, "behind": 0,
            "reason": "",
        }
        with mock.patch("pase.sessions_ls.discover", return_value=[
            self.discovered("claude:git", cwd=str(self.tmp)),
        ]), mock.patch("pase.live.gitinfo.collect", return_value=info):
            views = live.build(conn, self.cfg)
        text = live.render(views)
        self.assertNotIn("Git", text)
        self.assertNotIn("main 1 changed", text)
        self.assertTrue(views["sessions"][0]["git"]["dirty"])
        show = live.render_session_show(
            conn, self.cfg,
            conn.execute("SELECT * FROM sessions WHERE key='claude:git'").fetchone(),
        )
        self.assertNotIn("Git", show)
        self.assertNotIn("app.py", show)


class LiveCliTest(LiveFixture):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.cli.load_config", return_value=self.cfg):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def test_pase_default_and_json_are_the_live_list(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:one", name="Login", activity=now - 40)
        self.add_event(conn, "claude:one", "u1", "user", "Fix the login bug",
                       now - 30)
        discovered = [self.discovered("claude:one", "awaiting", "Login",
                                      activity=now - 40)]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            code, out, err = self.run_cli()
            self.assertEqual(code, 0, err)
            self.assertIn("what: Fix the login bug", out)
            self.assertIn("Login", out)
            self.assertIn("[unsummarized]", out)

            code, out, err = self.run_cli("--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
        self.assertEqual(payload["source"], "sessions-ls")
        self.assertEqual(payload["count"], 1)
        session = payload["sessions"][0]
        self.assertEqual(session["key"], "claude:one")
        self.assertEqual(session["why"], "Fix the login bug")
        self.assertEqual(session["last"]["label"], "")
        self.assertEqual(session["next_action"], "")
        self.assertNotIn("item", session)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )

    def test_pase_history_flag_appends_past_sessions(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:active", name="Active",
                         activity=now)
        discovered = [self.discovered("claude:active", "awaiting", "Active",
                                      activity=now)]
        past = [
            history.PastSession(
                kind="opencode", session_id="ses_old", title="Old work",
                cwd=str(self.tmp / "old"), last_activity=now - 3600,
                transcript_kind="sqlite", transcript_path="/tmp/oc.db",
            )
        ]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered), \
                mock.patch("pase.history.discover", return_value=past):
            code, out, err = self.run_cli("--history", "2")
            self.assertEqual(code, 0, err)
            self.assertIn("Old work", out)
            self.assertIn("[inactive]", out)

            code, out, _ = self.run_cli("--json", "--history", "2")
            payload = json.loads(out)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["sessions"][1]["key"], "opencode:ses_old")
        self.assertTrue(payload["sessions"][1]["inactive"])
        self.assertEqual(payload["history_total"], 1)

    def test_returns_keeps_the_checkpoint_view_and_all(self):
        conn = self.connect()
        project = self.tmp / "returns"
        project.mkdir()
        visible = checkpoint.record(
            conn, self.cfg, "visible next", why="visible why",
            project_path=str(project),
        )["id"]
        legacy = db.create_work_item(conn, why_goal="hidden legacy")
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES ('claude:hid', 'claude', 'hid', ?, 'test', '/tmp/hid', "
            "'hid', 'awaiting', 1, ?, ?, 0, 0, ?, ?)",
            (legacy, now, now, now, now),
        )
        from pase import analysis
        analysis.insert_snapshot(
            conn, legacy, "claude:hid",
            SnapshotData(why_goal="hidden legacy", next_action="legacy next",
                         classification="incomplete", source="deterministic"),
        )
        conn.commit()

        with mock.patch("pase.sessions_ls.discover", return_value=[]):
            code, out, _ = self.run_cli("returns")
            self.assertEqual(code, 0)
            self.assertIn("visible why", out)
            self.assertNotIn("hidden legacy", out)

            code, out, _ = self.run_cli("returns", "--json")
            payload = json.loads(out)
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["items"][0]["id"], visible)

            code, out, _ = self.run_cli("returns", "--all", "--json")
            payload = json.loads(out)
        self.assertEqual(payload["count"], 2)
        self.assertTrue(any(item["legacy"] for item in payload["items"]))

        # Compatibility door: `pase --all` still means the old return view.
        with mock.patch("pase.sessions_ls.discover", return_value=[]):
            code, out, _ = self.run_cli("--all")
        self.assertEqual(code, 0)
        self.assertIn("hidden legacy", out)
        self.assertIn("[legacy]", out)

    def test_show_session_prints_the_full_expansion(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:show", name="Show me",
                         activity=now - 20)
        self.add_event(conn, "claude:show", "u1", "user",
                       "Explain the expansion", now - 19)
        self.add_event(conn, "claude:show", "a1", "assistant",
                       "Here is the expansion.", now - 18)
        self.add_event(conn, "claude:show", "t1", "tool",
                       "Read: pase/live.py", now - 17)
        code, out, err = self.run_cli("show", "claude:show")
        self.assertEqual(code, 0, err)
        for expected in ("claude:show", "What", "Explain the expansion",
                         "Story", "Here is the expansion.", "Close", "unknown",
                         "Next", "key:", "transcript:", "tmux:"):
            self.assertIn(expected, out)
        # It is a conversation-only handoff: no tool tail and no git section.
        for removed in ("Last events", "tool:", "Git", "Read: pase/live.py"):
            self.assertNotIn(removed, out)

    def test_show_session_with_a_summary_has_the_human_sections(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:handoff", name="agent title",
                         activity=now)
        latest = self.add_event(conn, "claude:handoff", "u1", "user",
                                "Ship the landing page", now)
        self.save_summary(conn, "claude:handoff", latest,
                          title="Landing page", verdict="safe_to_close",
                          next_action="")
        code, out, err = self.run_cli("show", "claude:handoff")
        self.assertEqual(code, 0, err)
        self.assertIn("[close]", out)
        self.assertIn("Landing page", out)
        self.assertNotIn("agent title", out)
        for removed in ("Last events", "tool:", "Git", "git:"):
            self.assertNotIn(removed, out)

    def test_blocked_session_detail_does_not_ask_for_a_summary(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:blocked", status="question",
                         activity=now)
        self.add_event(conn, "claude:blocked", "u1", "user",
                       "Which branch should I use?", now)
        code, out, err = self.run_cli("show", "claude:blocked")
        self.assertEqual(code, 0, err)
        self.assertIn("[needs you]", out)
        self.assertIn("answer the pending question", out)
        self.assertNotIn("pase summarize --session", out)

    def test_show_work_item_keeps_the_existing_behavior(self):
        conn = self.connect()
        project = self.tmp / "item"
        project.mkdir()
        item = checkpoint.record(
            conn, self.cfg, "next step", why="item why",
            project_path=str(project),
        )["id"]
        code, out, err = self.run_cli("show", item)
        self.assertEqual(code, 0, err)
        self.assertIn("Why & Goal", out)
        self.assertIn("item why", out)
        self.assertIn(f"pase resume {item}", out)


class SchemaBriefTest(LiveFixture):
    def test_v2_database_gains_session_briefs_and_summaries_in_place(self):
        import sqlite3

        path = self.tmp / "v2.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '2')")
        conn.commit()
        conn.close()

        opened = db.open_db(path)
        try:
            version = opened.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()["value"]
            self.assertEqual(int(version), db.SCHEMA_VERSION)
            for name in ("session_briefs", "session_summaries"):
                table = opened.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name=?",
                    (name,),
                ).fetchone()
                self.assertIsNotNone(table, name)
        finally:
            opened.close()

    def test_v3_database_migrates_to_v4_and_keeps_legacy_briefs(self):
        import sqlite3

        path = self.tmp / "v3.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES ('schema_version', '3');
            CREATE TABLE session_briefs (
                session_key TEXT PRIMARY KEY,
                why_goal TEXT NOT NULL DEFAULT '',
                done TEXT NOT NULL DEFAULT '',
                decisions TEXT NOT NULL DEFAULT '',
                remaining TEXT NOT NULL DEFAULT '',
                next_action TEXT NOT NULL DEFAULT '',
                classification TEXT NOT NULL DEFAULT 'no_clear_next_step',
                unclear INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'llm',
                upto_event_id INTEGER NOT NULL DEFAULT 0,
                git_json TEXT,
                updated_at INTEGER NOT NULL
            );
            INSERT INTO session_briefs (session_key, why_goal, updated_at)
                VALUES ('claude:old', 'legacy brief', 1);
            """
        )
        conn.commit()
        conn.close()

        opened = db.open_db(path)
        try:
            version = opened.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()["value"]
            self.assertEqual(int(version), 4)
            # The table exists and starts empty; legacy briefs are untouched.
            self.assertIsNone(opened.execute(
                "SELECT * FROM session_summaries"
            ).fetchone())
            brief = opened.execute(
                "SELECT * FROM session_briefs WHERE session_key='claude:old'"
            ).fetchone()
            self.assertEqual(brief["why_goal"], "legacy brief")
            columns = {
                row["name"] for row in opened.execute(
                    "PRAGMA table_info(session_summaries)"
                )
            }
            self.assertEqual(columns, {
                "session_key", "title", "what", "story", "close_verdict",
                "close_reason", "next_action", "source", "model",
                "upto_event_id", "created_at", "updated_at",
            })
        finally:
            opened.close()


class SummaryCliTest(LiveFixture):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "ollama"
        self.cfg.llm_base_url = "http://127.0.0.1:9/v1"
        self.cfg.llm_model = "test-model"
        self.cfg.llm_api_key = "ollama"
        self.cfg.llm_timeout = 2

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.cli.load_config", return_value=self.cfg):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def test_summarize_session_writes_only_a_summary(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:summarize", activity=now - 30,
                         name="agent title")
        self.add_event(conn, "claude:summarize", "u1", "user",
                       "Fix the login bug", now - 20)
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)):
            code, out, err = self.run_cli(
                "summarize", "--session", "claude:summarize", "--json"
            )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)["sessions"][0]
        self.assertTrue(payload["cached"])
        self.assertEqual(payload["title"], "Login fix")
        self.assertEqual(payload["next_action"], "Run pytest tests/test_auth.py")

        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0
        )
        summary = conn.execute(
            "SELECT * FROM session_summaries "
            "WHERE session_key='claude:summarize'"
        ).fetchone()
        self.assertIsNotNone(summary)
        self.assertEqual(summary["title"], "Login fix")
        self.assertEqual(summary["next_action"], "Run pytest tests/test_auth.py")

        discovered = [self.discovered("claude:summarize", activity=now - 30,
                                      name="agent title")]
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            view = live.build(conn, self.cfg, now=now)["sessions"][0]
        self.assertEqual(view["title"], "Login fix")
        self.assertEqual(view["next_action"], "Run pytest tests/test_auth.py")
        self.assertEqual(view["badges"], ["[keep]"])
        self.assertFalse(view["stale"])

        self.add_event(conn, "claude:summarize", "a2", "assistant",
                       "New work after the summary.", now)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            stale = live.build(conn, self.cfg, now=now)["sessions"][0]
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["badges"], ["[keep]", "[stale]"])

    def test_analyze_is_an_alias_for_summarize(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:alias", activity=now)
        self.add_event(conn, "claude:alias", "u1", "user", "Fix it", now)
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)):
            code, out, err = self.run_cli(
                "analyze", "--session", "claude:alias"
            )
        self.assertEqual(code, 0, err)
        self.assertIn("title: Login fix", out)
        self.assertIn("[keep]", out)
        self.assertIsNotNone(conn.execute(
            "SELECT * FROM session_summaries WHERE session_key='claude:alias'"
        ).fetchone())


class LiveTuiTest(LiveFixture):
    def seed(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:tui", name="TUI live", activity=now - 30)
        self.add_event(conn, "claude:tui", "u1", "user",
                       "Show the live expansion", now - 20)
        latest = self.add_event(conn, "claude:tui", "a1", "assistant",
                                "Expansion ready.", now - 10)
        self.save_summary(conn, "claude:tui", latest, title="TUI handoff",
                          verdict="keep_open", next_action="run the TUI test")
        discovered = [self.discovered("claude:tui", "awaiting", "TUI live",
                                      activity=now - 30)]
        return conn, discovered

    def test_default_tab_is_live_with_summary_preview_and_tab_toggles(self):
        conn, discovered = self.seed()
        app = tui.PaseTui(conn, self.cfg)
        app.terminal = mock.Mock()
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            app.refresh_all()
            self.assertEqual(app.tab, "live")
            self.assertEqual(
                [v["key"] for v in app.live.views], ["claude:tui"]
            )
            preview = "\n".join(app.live.preview(
                app.live.selected_view(), 100, False, 24
            ))
            for expected in ("claude:tui", "what", "You fixed the login flow.",
                             "story", "close", "Not yet", "next",
                             "run the TUI test", "key", "transcript"):
                self.assertIn(expected, preview)
            for removed in ("git", "events", "last"):
                self.assertNotIn(removed, preview)
            self.assertIn("TUI handoff", app.live.views[0]["title"])

            app.handle("tab")
            self.assertEqual(app.tab, "returns")
            app.handle("v")
            self.assertEqual(app.tab, "live")

    def test_r_resummarizes_the_selected_live_session_and_refreshes(self):
        conn, discovered = self.seed()
        app = tui.PaseTui(conn, self.cfg)
        app.terminal = mock.Mock()
        latest = db.latest_event_id(conn, "claude:tui")
        summary = SummaryData(
            title="From the TUI", what="Refreshed from the TUI.",
            story="A refreshed story.", close_verdict="keep_open",
            close_reason="Still open.", next_action="run the TUI test",
            source="llm", upto_event_id=latest,
        )
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            app.refresh_all()
            with mock.patch("pase.tui.analysis.preflight"), \
                    mock.patch("pase.tui.summaries.summarize_session",
                               return_value=summary) as summarize, \
                    mock.patch.object(app, "draw"):
                app.handle("r")
        summarize.assert_called_once()
        row = conn.execute(
            "SELECT * FROM session_summaries WHERE session_key='claude:tui'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["title"], "From the TUI")
        self.assertEqual(app.live.selected_view()["next_action"],
                         "run the TUI test")
        self.assertEqual(app.live.selected_view()["title"], "From the TUI")
        self.assertIn("summarized claude:tui", app.state.message)

    def test_live_draw_is_width_safe_and_plain_without_color(self):
        conn, discovered = self.seed()
        app = tui.PaseTui(conn, self.cfg)
        app.terminal = mock.Mock()
        app.color = False
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            app.refresh_all()
            with mock.patch("pase.tui.terminal_size", return_value=(100, 24)):
                app.draw()
        text = app.terminal.write.call_args.args[0]
        self.assertIn("live", text)
        self.assertIn("TUI handoff", text)
        self.assertIn("You fixed the login flow.", text)
        self.assertNotIn("\x1b[7m", text)
        rows = [
            tui.render_live_row(view, 100, color=False)
            for view in app.live.views
        ]
        for row in rows:
            self.assertNotIn("\x1b", row)
            self.assertLessEqual(tui.cell_width(row), 99)

    def test_no_color_and_narrow_live_row_drops_columns(self):
        view = self.discovered("claude:narrow", "awaiting", "Narrow title")
        row = tui.render_live_row({
            "key": "claude:narrow", "kind": "claude", "status": "awaiting",
            "project": "proj", "title": "Narrow title", "name": "Narrow title",
            "age": "2m", "badges": ["[unsummarized]"],
            "item": {"id": "claude:narrow"},
        }, 50)
        self.assertIn("Narrow title", row)
        self.assertNotIn("[unsummarized]", row)
        self.assertLessEqual(tui.cell_width(row), 49)

        view = {
            "key": "claude:wide", "kind": "claude", "status": "awaiting",
            "project": "proj", "title": "Wide title", "name": "Wide title",
            "age": "2m", "badges": ["[unsummarized]"],
            "item": {"id": "claude:wide"},
        }
        coloured = tui.render_live_row(view, 100, selected=True, color=True)
        self.assertIn(tui.REVERSE, coloured)
        self.assertLessEqual(tui.cell_width(tui.strip_ansi(coloured)), 99)
        with mock.patch.dict("os.environ", {"NO_COLOR": "1"}, clear=False):
            self.assertFalse(tui.color_enabled(self.cfg))


class DetailColourTest(unittest.TestCase):
    def test_live_detail_colours_and_plain_mode(self):
        text = (
            "opencode:ses_x  opencode  awaiting  2h  bialet  [analyzed]\n"
            "  Full security audit\n"
            "\n"
            "Why\n"
            "  @security-audit full\n"
            "\n"
            "Last events\n"
            "  08:39 tool: shell: sleep 120\n"
            "  08:43 assistant: Full audit complete.\n"
            "\n"
            "Brief  [stale]\n"
            "  why: @security-audit full\n"
            "  done: four waves\n"
        )
        self.assertEqual(live.colour_session_document(text, False), text)
        coloured = live.colour_session_document(text, True)
        self.assertIn("\x1b[", coloured)
        self.assertIn(live.KIND_COLORS["opencode"], coloured)
        self.assertIn(live.STATUS_COLORS["awaiting"], coloured)
        self.assertIn(live.EVENT_COLORS["tool"], coloured)
        self.assertIn(live.EVENT_COLORS["assistant"], coloured)
        self.assertIn("Full security audit", coloured)
        self.assertIn("Why", coloured)

    def test_summary_detail_sections_and_close_badge_are_coloured(self):
        text = (
            "claude:abc  claude  awaiting  2m  izar  [close]\n"
            "  Landing page deploy\n"
            "\n"
            "What\n"
            "  You deployed the landings.\n"
            "\n"
            "Story\n"
            "  You validated them one by one.\n"
            "\n"
            "Close\n"
            "  Safe to close — the last check finished.\n"
            "\n"
            "Next\n"
            "  -\n"
        )
        coloured = live.colour_session_document(text, True)
        self.assertIn(live.BADGE_COLORS["[close]"], coloured)
        for label in ("What", "Story", "Close", "Next"):
            self.assertIn(live.BOLD + live.TITLE_COLOR + label, coloured)
        self.assertEqual(live.colour_session_document(text, False), text)


class GitCacheTest(unittest.TestCase):
    def test_ttl_reuses_git_info_until_it_expires(self):
        cache = {}
        with mock.patch("pase.live.gitinfo.collect",
                        return_value={"dirty": False}) as collect:
            live._cached_git(cache, "/repo", now=100.0, ttl=10.0)
            live._cached_git(cache, "/repo", now=105.0, ttl=10.0)
            live._cached_git(cache, "/repo", now=111.0, ttl=10.0)
        self.assertEqual(collect.call_count, 2)

    def test_zero_ttl_always_recollects(self):
        cache = {}
        with mock.patch("pase.live.gitinfo.collect",
                        return_value={"dirty": False}) as collect:
            live._cached_git(cache, "/repo", now=100.0)
            live._cached_git(cache, "/repo", now=101.0)
        self.assertEqual(collect.call_count, 2)


class HistoryBuildTest(LiveFixture):
    def past(self, count: int, now: int | None = None) -> list:
        now = int(time.time()) if now is None else now
        return [
            history.PastSession(
                kind="claude",
                session_id=f"past-{index}",
                title=f"Past work {index}",
                cwd=str(self.tmp / "proj"),
                last_activity=now - index * 60,
                transcript_kind="jsonl",
                transcript_path=f"/tmp/past-{index}.jsonl",
            )
            for index in range(count)
        ]

    def test_page_zero_completes_twenty_and_later_pages_are_twenty(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live", status="awaiting",
                         name="Live", activity=now)
        discovered = [self.discovered("claude:live", "awaiting", "Live",
                                      activity=now)]
        rows = self.past(45, now=now - 3600)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            first = live.build(conn, self.cfg, now=now, past=rows)
            second = live.build(conn, self.cfg, now=now, past=rows,
                                history_page=1)
            third = live.build(conn, self.cfg, now=now, past=rows,
                               history_page=2)

        self.assertEqual(first["active_count"], 1)
        self.assertEqual(first["count"], 20)
        self.assertEqual(first["history_total"], 45)
        self.assertEqual(first["history_page"], 0)
        self.assertEqual(first["sessions"][0]["key"], "claude:live")
        self.assertFalse(first["sessions"][0]["inactive"])
        self.assertTrue(first["sessions"][1]["inactive"])
        self.assertEqual(first["sessions"][1]["badges"][0], "[inactive]")

        self.assertEqual(second["history_page"], 1)
        self.assertEqual(second["count"], 20)
        self.assertTrue(second["sessions"][0]["inactive"])
        self.assertEqual(second["sessions"][0]["title"], "Past work 19")
        self.assertNotIn(
            "claude:live", [view["key"] for view in second["sessions"]]
        )
        self.assertTrue(second["history_has_newer"])

        self.assertEqual(third["history_page"], 2)
        self.assertEqual(third["count"], 6)
        self.assertFalse(third["history_has_older"])

        unfilled = live.build(conn, self.cfg, now=now, past=rows,
                              history_page_size=20, history_fill=False)
        self.assertEqual(unfilled["count"], 21)
        self.assertEqual(unfilled["sessions"][1]["title"], "Past work 0")

    def test_db_detached_sessions_fill_history_when_discovery_lacks_them(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:old", status="awaiting", name="Old",
                         activity=now - 100, detached=1)
        with mock.patch("pase.sessions_ls.discover", return_value=[]):
            doc = live.build(conn, self.cfg, now=now, past=[])
        self.assertEqual(doc["history_total"], 1)
        self.assertEqual(doc["sessions"][0]["key"], "claude:old")
        self.assertTrue(doc["sessions"][0]["inactive"])

    def test_past_rows_do_not_shell_out_to_git(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live", status="awaiting",
                         name="Live", activity=now)
        discovered = [self.discovered("claude:live", "awaiting", "Live",
                                      activity=now)]
        rows = self.past(5, now=now - 100)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered), \
                mock.patch("pase.live.gitinfo.collect",
                           return_value={"available": False}) as collect:
            live.build(conn, self.cfg, now=now, past=rows)
        self.assertEqual(collect.call_count, 1)

    def test_query_filters_across_all_history_pages(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live", status="awaiting",
                         name="Live", activity=now)
        discovered = [self.discovered("claude:live", "awaiting", "Live",
                                      activity=now)]
        rows = self.past(45, now=now - 3600)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            unfiltered = live.build(conn, self.cfg, now=now, past=rows)
            filtered = live.build(conn, self.cfg, now=now, past=rows,
                                  query="Past work 40")

        # The match lives on the third unfiltered page.
        self.assertNotIn(
            "Past work 40",
            [view["title"] for view in unfiltered["sessions"]],
        )
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["sessions"][0]["title"], "Past work 40")
        self.assertTrue(filtered["sessions"][0]["inactive"])
        self.assertEqual(filtered["history_page"], 0)
        self.assertEqual(filtered["history_pages"], 1)
        self.assertEqual(filtered["history_matches"], 1)
        self.assertEqual(filtered["history_total"], 45)
        self.assertEqual(filtered["active_matches"], 0)
        self.assertEqual(filtered["active_count"], 1)

    def test_query_matches_live_rows_and_pages_the_matches(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live", status="awaiting",
                         name="Work live", activity=now)
        discovered = [self.discovered("claude:live", "awaiting", "Work live",
                                      activity=now)]
        rows = self.past(45, now=now - 3600)
        with mock.patch("pase.sessions_ls.discover", return_value=discovered):
            first = live.build(conn, self.cfg, now=now, past=rows,
                               query="work")
            second = live.build(conn, self.cfg, now=now, past=rows,
                                query="work", history_page=1)
        self.assertEqual(first["count"], 20)
        self.assertEqual(first["sessions"][0]["key"], "claude:live")
        self.assertEqual(first["active_matches"], 1)
        self.assertEqual(first["history_matches"], 45)
        self.assertEqual(first["history_total"], 45)
        self.assertEqual(second["count"], 20)
        self.assertTrue(second["sessions"][0]["inactive"])
        self.assertNotIn(
            "claude:live", [view["key"] for view in second["sessions"]]
        )

    def test_query_matches_stored_summary_text(self):
        conn = self.connect()
        now = int(time.time())
        rows = self.past(30, now=now - 3600)
        self.save_summary(conn, rows[25].key, 0, title="Hidden needle")
        with mock.patch("pase.sessions_ls.discover", return_value=[]):
            doc = live.build(conn, self.cfg, now=now, past=rows,
                             query="needle")
        self.assertEqual([view["title"] for view in doc["sessions"]],
                         ["Hidden needle"])

    def test_live_state_filters_all_pages_without_rediscovery(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:live", status="awaiting",
                         name="Work live", activity=now)
        discovered = [self.discovered("claude:live", "awaiting", "Work live",
                                      activity=now)]
        rows = self.past(45, now=now - 3600)
        with mock.patch("pase.sessions_ls.discover",
                        return_value=discovered) as discover, \
                mock.patch("pase.history.discover", return_value=rows):
            state = tui.LiveState()
            self.assertTrue(state.refresh(conn, self.cfg, now=now))
            self.assertEqual(discover.call_count, 1)
            self.assertNotIn("Past work 40",
                             [view["title"] for view in state.views])
            state.set_query("Past work 40")
            self.assertEqual([view["title"] for view in state.views],
                             ["Past work 40"])
            self.assertEqual(state.history_matches, 1)
            self.assertEqual(state.history_total, 45)
            self.assertEqual(state.active_total, 1)
            self.assertEqual(state.active_matches, 0)
            state.set_query("Work live")
            self.assertEqual([view["title"] for view in state.views],
                             ["Work live"])
            # Typing filters the cached catalogue: no new shell-out or scan.
            self.assertEqual(discover.call_count, 1)
            state.set_query("")
            self.assertEqual(state.history_page, 0)
            self.assertEqual(len(state.views), 20)
            self.assertEqual(discover.call_count, 1)

    def test_past_summary_is_used_without_reading_events(self):
        conn = self.connect()
        now = int(time.time())
        row = self.past(1, now=now)[0]
        self.save_summary(conn, row.key, 0, title="Stored title",
                          verdict="safe_to_close")
        with mock.patch("pase.sessions_ls.discover", return_value=[]):
            doc = live.build(conn, self.cfg, now=now, past=[row])
        view = doc["sessions"][0]
        self.assertEqual(view["title"], "Stored title")
        self.assertTrue(view["summarized"])
        self.assertIn("[close]", view["badges"])
        self.assertIn("[inactive]", view["badges"])

    def test_ensure_past_session_ingests_a_history_row(self):
        conn = self.connect()
        past = self.claude_session(sid="past-tui")
        view = {
            "key": "claude:past-tui", "kind": "claude",
            "session_id": "past-tui", "title": "Past work",
            "cwd": str(self.tmp / "proj"),
            "last_activity": 1_700_000_000,
            "transcript_kind": "jsonl", "transcript_path": past.transcript_path,
        }
        row = live.ensure_past_session(conn, self.cfg, view)
        self.assertIsNotNone(row)
        self.assertEqual(row["detached"], 1)
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key='claude:past-tui'"
        ).fetchone()[0]
        self.assertGreater(events, 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
