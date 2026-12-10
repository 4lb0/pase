"""`pase summarize` (and its `analyze` alias): selection and reporting."""

import io
import json
import os
import time
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from pase import cli, db, live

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


class SummaryCommandTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "ollama"
        self.cfg.llm_base_url = "http://127.0.0.1:9/v1"
        self.cfg.llm_model = "test-model"
        self.cfg.llm_api_key = "ollama"
        self.cfg.llm_timeout = 2

    def session(self, conn, sid: str, status: str = "awaiting",
                activity: int | None = None) -> str:
        key = f"claude:{sid}"
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, name, cwd, project, "
            "status, confirmed, transcript_kind, transcript_path, "
            "last_activity, last_seen, detached, analyzed_upto, created_at, "
            "updated_at) VALUES (?, 'claude', ?, ?, '/tmp/proj', 'proj', ?, 1, "
            "'jsonl', '/tmp/t', ?, ?, 0, 0, ?, ?)",
            (key, sid, sid, status,
             activity if activity is not None else now, now, now, now),
        )
        conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, 'u1', ?, 'user', 'user', ?, NULL, ?)",
            (key, now, f"Fix {sid}", now),
        )
        conn.commit()
        return key

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.cli.load_config", return_value=self.cfg):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def test_no_pending_never_calls_the_model(self):
        self.connect()
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, out, _err = self.run_cli("summarize")
        self.assertEqual(code, 0)
        self.assertIn("No pending sessions", out)
        urlopen.assert_not_called()

    def test_default_selection_includes_working_and_skips_blocked(self):
        conn = self.connect()
        self.session(conn, "wait", "awaiting")
        self.session(conn, "busy", "working")
        self.session(conn, "ask", "question")
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)) as urlopen:
            code, out, _err = self.run_cli("summarize")
        self.assertEqual(code, 0)
        self.assertEqual(urlopen.call_count, 2)
        self.assertIn("claude:wait", out)
        self.assertIn("claude:busy", out)
        self.assertNotIn("claude:ask", out)

    def test_all_is_an_explicit_no_cap_path(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(7):
            self.session(conn, f"s{index}", activity=now - index)
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)) as urlopen:
            code, _out, _err = self.run_cli("summarize", "--all")
        self.assertEqual(code, 0)
        self.assertEqual(urlopen.call_count, 7)

    def test_session_selects_one_by_key_or_bare_id(self):
        conn = self.connect()
        self.session(conn, "one")
        self.session(conn, "two")
        for ref in ("claude:two", "two"):
            with mock.patch("urllib.request.urlopen",
                            return_value=FakeResponse(VALID)) as urlopen:
                code, out, _err = self.run_cli("summarize", "--session", ref)
            self.assertEqual(code, 0)
            self.assertEqual(urlopen.call_count, 1)
            self.assertIn("claude:two", out)
            self.assertNotIn("claude:one", out)

    def test_unknown_session_is_an_error(self):
        self.session(self.connect(), "one")
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _out, err = self.run_cli("summarize", "--session", "nope")
        self.assertEqual(code, 1)
        self.assertIn("no such session", err)
        urlopen.assert_not_called()

    def test_missing_deepseek_key_fails_once_before_any_model_call(self):
        conn = self.connect()
        self.session(conn, "one")
        self.session(conn, "two")
        self.cfg.llm_backend = "deepseek"
        self.cfg.llm_base_url = "https://api.deepseek.com"
        self.cfg.llm_model = "deepseek-flash"
        self.cfg.llm_api_key = ""
        self.cfg.llm_api_key_env = "DEEPSEEK_API_KEY"
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""},
                             clear=False), \
                mock.patch("pase.analysis._chat") as chat:
            code, _out, err = self.run_cli("summarize")
        self.assertEqual(code, 1)
        self.assertEqual(err.count("DEEPSEEK_API_KEY is not set"), 1, err)
        chat.assert_not_called()

    def test_missing_opencode_binary_fails_once(self):
        conn = self.connect()
        self.session(conn, "one")
        self.session(conn, "two")
        self.cfg.llm_backend = "opencode"
        self.cfg.opencode_bin = "/nonexistent/opencode"
        with mock.patch("pase.analysis._chat") as chat:
            code, _out, err = self.run_cli("summarize")
        self.assertEqual(code, 1)
        self.assertEqual(err.count("opencode CLI not found"), 1, err)
        chat.assert_not_called()

    def test_json_report_has_the_summary_fields(self):
        self.session(self.connect(), "wait")
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)):
            code, out, _err = self.run_cli("summarize", "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["backend"], "ollama")
        item = report["sessions"][0]
        for field in ("key", "project", "status", "title", "what", "story",
                      "close_verdict", "close_reason", "next_action",
                      "cached"):
            self.assertIn(field, item)
        self.assertEqual(item["key"], "claude:wait")
        self.assertEqual(item["title"], "Login fix")
        self.assertEqual(item["next_action"], "Run pytest tests/test_auth.py")
        self.assertNotIn("saved_item", item)

    def test_summary_caches_without_creatings_items_or_snapshots(self):
        conn = self.connect()
        self.session(conn, "wait")
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)):
            code, out, _err = self.run_cli("summarize", "--json")
            self.assertEqual(code, 0)
            payload = json.loads(out)["sessions"][0]
            self.assertTrue(payload["cached"])

            code, out, _err = self.run_cli("summarize", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["count"], 0)

        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0
        )
        row = conn.execute(
            "SELECT * FROM session_summaries WHERE session_key='claude:wait'"
        ).fetchone()
        self.assertEqual(row["source"], "llm")
        self.assertEqual(row["title"], "Login fix")
        self.assertEqual(row["next_action"], "Run pytest tests/test_auth.py")
        self.assertGreater(row["upto_event_id"], 0)
        self.assertGreater(row["created_at"], 0)

    def test_summary_does_not_touch_a_checkpoint_snapshot(self):
        conn = self.connect()
        key = self.session(conn, "cp")
        item = db.create_work_item(conn, why_goal="user checkpoint")
        conn.execute("UPDATE sessions SET work_item_id=? WHERE key=?",
                     (item, key))
        conn.commit()
        from pase.models import SnapshotData
        from pase import analysis
        analysis.insert_snapshot(
            conn, item, key,
            SnapshotData(why_goal="user checkpoint", next_action="keep it",
                         classification="incomplete", source="user"),
        )
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)):
            code, _out, err = self.run_cli("summarize", "--session", key)
        self.assertEqual(code, 0, err)
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE work_item_id=?", (item,)
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "user")
        self.assertEqual(rows[0]["next_action"], "keep it")

    def test_failure_is_isolated_to_one_session(self):
        conn = self.connect()
        now = int(time.time())
        self.session(conn, "one", activity=now - 10)
        self.session(conn, "two", activity=now - 5)
        with mock.patch("urllib.request.urlopen", side_effect=[
            FakeResponse("not a summary"),  # first session, first attempt
            FakeResponse("still not a summary"),  # first session, retry
            FakeResponse(VALID),  # second session
        ]):
            code, out, err = self.run_cli("summarize")
        self.assertEqual(code, 0)
        self.assertIn("claude:one", err)
        self.assertIn("claude:two", out)
        self.assertIn("Login fix", out)

    def test_all_sessions_failing_exits_one(self):
        conn = self.connect()
        self.session(conn, "one")
        self.session(conn, "two")
        with mock.patch("urllib.request.urlopen",
                        side_effect=lambda *a, **k: FakeResponse("garbage")):
            code, out, _err = self.run_cli("summarize")
        self.assertEqual(code, 1)
        self.assertEqual(out.count("error:"), 2)

    def test_backend_and_model_flags_override_the_config(self):
        self.session(self.connect(), "wait")
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["auth"] = request.headers.get("Authorization")
            return FakeResponse(VALID)

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}):
            with mock.patch("urllib.request.urlopen",
                            side_effect=fake_urlopen):
                code, _out, _err = self.run_cli(
                    "summarize", "--backend", "deepseek",
                    "--model", "deepseek-v4-pro",
                )
        self.assertEqual(code, 0)
        self.assertEqual(captured["url"],
                         "https://api.deepseek.com/chat/completions")
        self.assertEqual(captured["body"]["model"], "deepseek-v4-pro")
        self.assertEqual(captured["auth"], "Bearer sk-test")
        schema = captured["body"]["response_format"]["json_schema"]
        self.assertEqual(schema["name"], "session_summary")
        self.assertIn("title", schema["schema"]["properties"])

    def test_disabled_llm_fails_clearly_without_a_request(self):
        self.session(self.connect(), "wait")
        self.cfg.no_llm = True
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _out, err = self.run_cli("summarize")
        self.assertEqual(code, 1)
        self.assertIn("LLM is disabled", err)
        urlopen.assert_not_called()

    def test_sessions_without_a_session_id_are_not_queried(self):
        conn = self.connect()
        self.session(conn, "good")
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, name, cwd, project, "
            "status, confirmed, detached, analyzed_upto, created_at, "
            "updated_at) VALUES ('claude:blank', 'claude', '', 'blank', "
            "'/tmp/proj', 'proj', 'awaiting', 1, 0, 0, ?, ?)",
            (now, now),
        )
        conn.commit()
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)) as urlopen:
            code, _out, err = self.run_cli("summarize")
        self.assertEqual(code, 0, err)
        self.assertEqual(urlopen.call_count, 1)
        self.assertIsNone(db.get_summary(conn, "claude:blank"))

    def test_analyze_alias_uses_the_same_selection(self):
        conn = self.connect()
        self.session(conn, "alias")
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)) as urlopen:
            code, out, err = self.run_cli("analyze", "--pending", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(urlopen.call_count, 1)
        self.assertIn("Login fix", out)
        self.assertIsNotNone(db.get_summary(conn, "claude:alias"))

    def test_lock_holder_is_skipped_silently(self):
        self.session(self.connect(), "one")
        with live.BriefLock(self.cfg), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, out, err = self.run_cli("summarize")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        urlopen.assert_not_called()
