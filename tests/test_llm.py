import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest import mock

from pase import analysis, cli
from pase.models import CLASSIFICATIONS

from helpers import FakeResponse, PaseTest, basic_claude_entries

VALID = json.dumps({
    "why_goal": "Fix the login bug",
    "done": "Added a regression test",
    "decisions": "Kept the existing session format",
    "remaining": "Run the full suite",
    "next_action": "Run pytest tests/test_auth.py",
    "classification": "awaiting_validation",
    "unclear": False,
})


class LLMTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.legacy_defaults()

    def prepare_queue(self):
        ds = self.claude_session()
        self.run_sync([ds])
        conn = self.connect()
        session = conn.execute(
            "SELECT * FROM sessions WHERE key=?", (ds.key,)
        ).fetchone()
        item_id = session["work_item_id"]
        max_event = conn.execute(
            "SELECT MAX(id) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        analysis.enqueue(conn, ds.key, item_id, "delta", max_event)
        self.cfg.no_llm = False
        return conn, ds.key, item_id, max_event

    def latest(self, conn, item_id):
        return conn.execute(
            "SELECT * FROM snapshots WHERE work_item_id=? ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()

    def test_valid_response_is_stored(self):
        conn, key, item, upto = self.prepare_queue()
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(VALID)) as urlopen:
            report = analysis.process_queue(conn, self.cfg, now_ts=10_000)
        self.assertEqual(report["done"], 1)
        snap = self.latest(conn, item)
        self.assertEqual(snap["source"], "llm")
        self.assertEqual(snap["classification"], "awaiting_validation")
        self.assertEqual(snap["next_action"], "Run pytest tests/test_auth.py")
        session = conn.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()
        self.assertEqual(session["analyzed_upto"], upto)
        pending = conn.execute(
            "SELECT COUNT(*) FROM analysis_queue WHERE status='pending'"
        ).fetchone()[0]
        self.assertEqual(pending, 0)
        self.assertEqual(urlopen.call_count, 1)

    def test_malformed_twice_keeps_previous_and_stays_queued(self):
        conn, key, item, _ = self.prepare_queue()
        before = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE work_item_id=?", (item,)
        ).fetchone()[0]
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[FakeResponse("not json"), FakeResponse("still not json")],
        ) as urlopen:
            report = analysis.process_queue(conn, self.cfg, now_ts=10_000)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(urlopen.call_count, 2)
        after = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE work_item_id=?", (item,)
        ).fetchone()[0]
        self.assertEqual(after, before)
        self.assertEqual(self.latest(conn, item)["source"], "deterministic")
        queue = conn.execute("SELECT * FROM analysis_queue ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(queue["status"], "pending")
        self.assertEqual(queue["attempts"], 1)

    def test_retry_after_one_malformed_reply(self):
        conn, key, item, _ = self.prepare_queue()
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[FakeResponse("oops"), FakeResponse(VALID)],
        ) as urlopen:
            report = analysis.process_queue(conn, self.cfg, now_ts=10_000)
        self.assertEqual(report["done"], 1)
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(self.latest(conn, item)["source"], "llm")

    def test_unreachable_endpoint_keeps_deterministic_and_queued(self):
        conn, key, item, _ = self.prepare_queue()
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            report = analysis.process_queue(conn, self.cfg, now_ts=10_000)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(self.latest(conn, item)["source"], "deterministic")
        queue = conn.execute("SELECT * FROM analysis_queue ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(queue["status"], "pending")
        self.assertIn("refused", queue["last_error"])

    def test_retry_gate_skips_recent_failure(self):
        conn, key, item, _ = self.prepare_queue()
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            analysis.process_queue(conn, self.cfg, now_ts=10_000)
            report = analysis.process_queue(conn, self.cfg, now_ts=10_001)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["processed"], 0)

    def test_request_uses_strict_json_schema(self):
        cfg = self.cfg
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["auth"] = request.headers.get("Authorization")
            return FakeResponse(VALID)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            analysis._chat(cfg, [{"role": "user", "content": "hi"}])

        body = captured["body"]
        self.assertEqual(body["model"], cfg.llm_model)
        self.assertFalse(body["stream"])
        fmt = body["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertEqual(fmt["json_schema"]["name"], "snapshot")
        self.assertTrue(fmt["json_schema"]["strict"])
        schema = fmt["json_schema"]["schema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), {
            "why_goal", "done", "decisions", "remaining", "next_action",
            "classification", "unclear",
        })
        self.assertEqual(schema["properties"]["classification"]["enum"],
                         list(CLASSIFICATIONS))
        self.assertEqual(schema["properties"]["unclear"]["type"], "boolean")
        self.assertEqual(captured["auth"], "Bearer " + cfg.llm_api_key)


    def test_http_error_is_closed(self):
        import io

        payload = {
            "model": self.cfg.llm_model,
            "messages": [{"role": "user", "content": "hi"}],
        }
        fp = io.BytesIO(b"error body")
        error = urllib.error.HTTPError(
            "http://127.0.0.1:9/v1/chat/completions", 500, "boom", {}, fp
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(analysis.LLMUnavailable):
                analysis._post(
                    self.cfg, "http://127.0.0.1:9/v1/chat/completions",
                    payload, allow_schema_fallback=False,
                )
        self.assertTrue(fp.closed)

    def test_server_rejecting_schema_gets_one_relaxed_retry(self):
        bodies = []

        def fake_urlopen(request, timeout=None):
            bodies.append(json.loads(request.data.decode("utf-8")))
            if len(bodies) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 400, "bad request", {}, None
                )
            return FakeResponse(VALID)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            content = analysis._chat(
                self.cfg, [{"role": "user", "content": "hi"}]
            )
        self.assertEqual(len(bodies), 2)
        self.assertIn("response_format", bodies[0])
        self.assertNotIn("response_format", bodies[1])
        self.assertEqual(analysis.parse_snapshot(content).why_goal,
                         "Fix the login bug")


    def test_merged_item_prompt_covers_every_session_and_keeps_why(self):
        a = self.claude_session(entries=basic_claude_entries(), sid="a")
        b = self.claude_session(entries=[{
            "type": "user", "uuid": "b1",
            "timestamp": "2026-11-30T04:00:00.000Z",
            "message": {"role": "user",
                        "content": "Add the deployment docs."},
        }], sid="b")
        a.last_activity, b.last_activity = 1_700_000_000, 1_700_000_100
        self.run_sync([a, b])
        conn = self.connect()
        item_a = conn.execute(
            "SELECT work_item_id FROM sessions WHERE key=?", (a.key,)
        ).fetchone()[0]
        item_b = conn.execute(
            "SELECT work_item_id FROM sessions WHERE key=?", (b.key,)
        ).fetchone()[0]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.main(["merge", item_b, item_a, "--no-sync"]), 0
            )

        upto = conn.execute(
            "SELECT MAX(id) FROM events WHERE session_key=?", (b.key,)
        ).fetchone()[0]
        analysis.enqueue(conn, b.key, item_a, "delta", upto)
        self.cfg.no_llm = False
        wrong_goal = json.dumps({
            "why_goal": "Add the deployment docs",
            "done": "Drafted docs",
            "decisions": "",
            "remaining": "Publish them",
            "next_action": "Review docs",
            "classification": "incomplete",
            "unclear": False,
        })
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse(wrong_goal)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            report = analysis.process_queue(
                conn, self.cfg, now_ts=10_000, limit=1
            )
        self.assertEqual(report["done"], 1)
        prompt = captured["body"]["messages"][-1]["content"]
        self.assertIn(f"## session {a.key}", prompt)
        self.assertIn(f"## session {b.key}", prompt)
        self.assertIn("login bug", prompt)
        self.assertIn("deployment docs", prompt)
        snap = self.latest(conn, item_a)
        self.assertEqual(snap["source"], "llm")
        self.assertIn("login bug", snap["why_goal"])
        self.assertNotEqual(snap["why_goal"], "Add the deployment docs")


class NormalizationTest(PaseTest):
    def test_arrays_booleans_and_placeholders(self):
        raw = json.dumps({
            "why_goal": ["Fix login", "keep the API stable"],
            "done": True,
            "decisions": "None",
            "remaining": None,
            "next_action": ["Run tests", "Update docs"],
            "classification": "totally_done",
            "unclear": "yes",
        })
        snap = analysis.parse_snapshot(raw)
        self.assertEqual(snap.why_goal, "Fix login; keep the API stable")
        self.assertEqual(snap.done, "")
        self.assertEqual(snap.decisions, "")
        self.assertEqual(snap.remaining, "")
        self.assertEqual(snap.next_action, "Run tests; Update docs")
        self.assertEqual(snap.classification, "no_clear_next_step")
        self.assertTrue(snap.unclear)

    def test_bare_affirmative_done_keeps_previous(self):
        raw = json.dumps({
            "why_goal": "Fix login",
            "done": "Yes",
            "decisions": "",
            "remaining": "",
            "next_action": "Run tests",
            "classification": "incomplete",
            "unclear": False,
        })
        snap = analysis.parse_snapshot(
            raw, previous={"done": "Added regression test"}
        )
        self.assertEqual(snap.done, "Added regression test")

    def test_literal_boolean_done_is_not_progress(self):
        raw = json.dumps({
            "why_goal": "x", "done": False, "decisions": "No",
            "remaining": "y", "next_action": "z",
            "classification": "incomplete", "unclear": False,
        })
        snap = analysis.parse_snapshot(raw)
        self.assertEqual(snap.done, "")
        self.assertEqual(snap.decisions, "")

    def test_empty_snapshot_is_rejected(self):
        raw = json.dumps({
            "why_goal": "", "done": "", "decisions": "", "remaining": "",
            "next_action": "", "classification": "incomplete", "unclear": False,
        })
        with self.assertRaises(analysis.LLMInvalid):
            analysis.parse_snapshot(raw)

    def test_code_fenced_json_is_accepted(self):
        snap = analysis.parse_snapshot("```json\n" + VALID + "\n```")
        self.assertEqual(snap.why_goal, "Fix the login bug")

    def test_template_echoes_are_rejected_and_previous_kept(self):
        raw = json.dumps({
            "why_goal": "original motivation + objective",
            "done": "done",
            "decisions": "non-obvious choices only",
            "remaining": "unfinished or blocked work",
            "next_action": "Run the tests",
            "classification": "incomplete",
            "unclear": False,
        })
        snap = analysis.parse_snapshot(raw, previous={
            "why_goal": "Ship the auth fix",
            "done": "Added a regression test",
            "decisions": "Kept the session format",
            "remaining": "Run the full suite",
        })
        self.assertEqual(snap.why_goal, "Ship the auth fix")
        self.assertEqual(snap.done, "Added a regression test")
        self.assertEqual(snap.decisions, "Kept the session format")
        self.assertEqual(snap.remaining, "Run the full suite")
        self.assertEqual(snap.next_action, "Run the tests")

    def test_ansi_and_control_characters_are_stripped_from_values(self):
        raw = json.dumps({
            "why_goal": "\x1b[31mFix\x1b[0m the \x00login\x07 bug",
            "done": "",
            "decisions": "",
            "remaining": "",
            "next_action": "\x1b]0;title\x07Run tests\x1b[0m",
            "classification": "incomplete",
            "unclear": False,
        })
        snap = analysis.parse_snapshot(raw)
        self.assertEqual(snap.why_goal, "Fix the login bug")
        self.assertEqual(snap.next_action, "Run tests")
        self.assertNotIn("\x1b", snap.why_goal + snap.next_action)

    def test_field_name_echo_is_not_content(self):
        snap = analysis.parse_snapshot(json.dumps({
            "why_goal": "why_goal", "done": "done", "decisions": "",
            "remaining": "remaining", "next_action": "Implement the fix",
            "classification": "incomplete", "unclear": False,
        }), previous={"why_goal": "Original goal"})
        self.assertEqual(snap.why_goal, "Original goal")
        self.assertEqual(snap.done, "")
        self.assertEqual(snap.remaining, "")


@unittest.skipUnless(os.environ.get("PASE_LLM_LIVE") == "1",
                     "set PASE_LLM_LIVE=1 to hit a real Ollama")
class LiveOllamaTest(PaseTest):
    """Opt-in live smoke test; never part of the default run."""

    def setUp(self):
        super().setUp()
        self.cfg.llm_base_url = "http://127.0.0.1:11434/v1"
        self.cfg.llm_model = "gemma3:1b"
        self.cfg.llm_api_key = "ollama"
        self.cfg.llm_timeout = 60

    def test_live_snapshot(self):
        import urllib.request

        try:
            with urllib.request.urlopen(
                self.cfg.llm_base_url + "/models", timeout=3
            ):
                pass
        except Exception as exc:
            self.skipTest(f"Ollama not reachable: {exc}")
        content = analysis._chat(self.cfg, [{
            "role": "user",
            "content": "Produce the snapshot for: fix the login bug in "
                       "src/auth.py and add a regression test.",
        }])
        snap = analysis.parse_snapshot(content, {})
        self.assertIn(snap.classification, CLASSIFICATIONS)
        self.assertIsInstance(snap.why_goal, str)
        self.assertIsInstance(snap.unclear, bool)
