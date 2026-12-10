"""Automatic session summaries: pending queue, lock and worker."""

from __future__ import annotations

import io
import json
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from pase import analysis, cli, db, live, sync, tui
from pase.models import SummaryData

from helpers import PaseTest


class AutoFixture(PaseTest):
    def add_session(self, conn, key: str, status: str = "awaiting",
                    detached: int = 0, activity: int | None = None,
                    name: str | None = None, project: str = "proj",
                    session_id: str | None = None) -> None:
        kind, default_sid = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, name, cwd, project, "
            "tmux_target, tmux_pane, status, confirmed, transcript_kind, "
            "transcript_path, last_activity, last_seen, detached, "
            "analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'dev:1.0', '%1', ?, 1, 'jsonl', "
            "'/tmp/live.jsonl', ?, ?, ?, 0, ?, ?)",
            (
                key, kind, default_sid if session_id is None else session_id,
                name if name is not None else default_sid,
                f"/tmp/{project}", project,
                status,
                activity if activity is not None else now,
                now, detached, now, now,
            ),
        )
        conn.commit()

    def add_event(self, conn, key: str, event_id: str, text: str = "work",
                  kind: str = "user") -> int:
        cur = conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (key, event_id, time.time(), kind, kind, text, int(time.time())),
        )
        conn.commit()
        return int(cur.lastrowid)

    def save_summary(self, conn, key: str, upto: int,
                     title: str = "Cached") -> None:
        db.save_summary(
            conn, key,
            SummaryData(
                title=title, what="cached what", story="cached story",
                close_verdict="keep_open", close_reason="still open",
                next_action="resume", source="llm", upto_event_id=upto,
            ),
        )


class PendingSelectionTest(AutoFixture):
    def test_no_summary_awaiting_is_pending_and_detached_is_not(self):
        conn = self.connect()
        self.add_session(conn, "claude:awaiting")
        self.add_session(conn, "claude:detached", detached=1)
        pending = live.pending_summaries(conn, self.cfg)
        self.assertEqual([row["key"] for row in pending], ["claude:awaiting"])

    def test_blocked_sessions_are_never_queued(self):
        conn = self.connect()
        self.add_session(conn, "claude:question", status="question")
        self.add_session(conn, "claude:approval", status="approval")
        self.add_session(conn, "claude:awaiting", status="awaiting")
        pending = live.pending_summaries(conn, self.cfg)
        self.assertEqual([row["key"] for row in pending], ["claude:awaiting"])

    def test_completed_summaries_are_not_pending_even_when_stale(self):
        conn = self.connect()
        self.add_session(conn, "claude:fresh")
        self.add_session(conn, "claude:stale")
        latest = self.add_event(conn, "claude:fresh", "u1")
        self.save_summary(conn, "claude:fresh", latest)
        stale = self.add_event(conn, "claude:stale", "u1")
        self.save_summary(conn, "claude:stale", stale)
        self.add_event(conn, "claude:stale", "a1", kind="assistant")
        self.assertEqual(live.pending_summaries(conn, self.cfg), [])

    def test_selection_is_oldest_activity_first(self):
        conn = self.connect()
        now = int(time.time())
        self.add_session(conn, "claude:new", activity=now)
        self.add_session(conn, "claude:old", activity=now - 500)
        self.assertEqual(
            [row["key"] for row in live.pending_summaries(conn, self.cfg)],
            ["claude:old", "claude:new"],
        )

    def test_batch_caps_at_five_and_all_is_explicit(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(7):
            self.add_session(conn, f"claude:s{index}", activity=now - index)
        pending = live.pending_summaries(conn, self.cfg)
        self.assertEqual(len(pending), 5)
        self.assertEqual(
            [row["key"] for row in pending],
            [f"claude:s{index}" for index in (6, 5, 4, 3, 2)],
        )
        everything = live.pending_summaries(conn, self.cfg, limit=0)
        self.assertEqual(len(everything), 7)

    def test_summary_batch_is_configurable(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(4):
            self.add_session(conn, f"claude:c{index}", activity=now - index)
        self.cfg.live_summary_batch = 2
        self.assertEqual(len(live.pending_summaries(conn, self.cfg)), 2)

    def test_sessions_without_a_session_id_are_not_queued(self):
        conn = self.connect()
        self.add_session(conn, "claude:blank", session_id="")
        self.assertEqual(live.pending_summaries(conn, self.cfg), [])


class LockAndWorkerTest(AutoFixture):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "ollama"

    def summarizer(self, calls=None):
        def run(conn, cfg, session):
            if calls is not None:
                calls.append(session["key"])
            return SummaryData(
                title="Auto", what="what", story="story",
                close_verdict="keep_open", close_reason="open",
                next_action="auto next", source="llm",
            )
        return run

    def test_lock_is_shared_and_skips_without_touching_summaries(self):
        conn = self.connect()
        self.add_session(conn, "claude:locked")
        self.add_event(conn, "claude:locked", "u1")
        calls = []
        with live.BriefLock(self.cfg):
            with self.assertRaises(sync.LockHeld):
                live.summarize_pending(conn, self.cfg,
                                       summarizer=self.summarizer(calls))
            worker = live.SummaryWorker(
                self.cfg, summarizer=self.summarizer(calls)
            )
            worker._run()
        self.assertEqual(worker.state, "locked")
        self.assertEqual(calls, [])
        self.assertIsNone(db.get_summary(conn, "claude:locked"))

    def test_lock_is_reclaimed_when_the_pid_is_gone(self):
        lock_path = live.BriefLock(self.cfg).path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("99999999 1")  # no live process
        with live.BriefLock(self.cfg):
            pass
        self.assertFalse(lock_path.exists())

    def test_summarize_pending_writes_summaries_and_never_items(self):
        conn = self.connect()
        self.add_session(conn, "claude:one")
        self.add_session(conn, "claude:two")
        self.add_event(conn, "claude:one", "u1")
        self.add_event(conn, "claude:two", "u1")
        calls = []
        report = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer(calls)
        )
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["done"], 2)
        self.assertEqual(len(report["written"]), 2)
        self.assertEqual(sorted(calls), ["claude:one", "claude:two"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0],
            2,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM session_briefs").fetchone()[0], 0
        )

    def test_backend_unavailable_stops_the_worker_and_leaves_rows(self):
        conn = self.connect()
        self.add_session(conn, "claude:one")
        self.add_session(conn, "claude:two")
        self.add_event(conn, "claude:one", "u1")
        self.add_event(conn, "claude:two", "u1")
        calls = []

        def broken(conn, cfg, session):
            calls.append(session["key"])
            raise analysis.LLMUnavailable("endpoint down")

        worker = live.SummaryWorker(self.cfg, summarizer=broken)
        worker._run()
        self.assertEqual(worker.state, "error")
        self.assertIn("endpoint down", worker.error)
        self.assertEqual(len(calls), 1)  # no retry loop across the batch
        self.assertIsNone(db.get_summary(conn, "claude:one"))
        self.assertIsNone(db.get_summary(conn, "claude:two"))

    def test_worker_progress_and_stop(self):
        conn = self.connect()
        self.add_session(conn, "claude:one", project="pase", name="One")
        self.add_event(conn, "claude:one", "u1")
        progress = []

        worker = live.SummaryWorker(
            self.cfg, summarizer=self.summarizer(),
            progress=lambda done, total, key, written, session: progress.append(
                (done, total, key, written)
            ),
        )
        worker.start()
        worker.wait(5)
        self.assertFalse(worker.active())
        self.assertEqual(worker.state, "done")
        self.assertEqual(progress, [
            (0, 1, "claude:one", False),
            (1, 1, "claude:one", True),
        ])
        self.assertIn("claude:one", worker.written)
        summary = db.get_summary(conn, "claude:one")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["next_action"], "auto next")

    def test_worker_progress_names_the_project_and_title(self):
        conn = self.connect()
        self.add_session(conn, "claude:one", project="izar", name="Login")
        self.add_event(conn, "claude:one", "u1")
        seen = []

        def progress(done, total, key, written, session):
            seen.append(worker.short_status())

        worker = live.SummaryWorker(
            self.cfg, summarizer=self.summarizer(), progress=progress
        )
        worker.start()
        worker.wait(5)
        snap = worker.snapshot()
        self.assertEqual(snap["state"], "done")
        self.assertEqual(worker.done, 1)
        self.assertEqual(worker.total, 1)
        self.assertTrue(any("summarizing 0/1 · izar · Login" in text
                            for text in seen))

    def test_worker_exposes_each_summary_while_still_running(self):
        conn = self.connect()
        self.add_session(conn, "claude:first", activity=int(time.time()) - 5)
        self.add_session(conn, "claude:second", activity=int(time.time()))
        self.add_event(conn, "claude:first", "u1")
        self.add_event(conn, "claude:second", "u1")
        second = threading.Event()
        release = threading.Event()

        def summarizer(conn, cfg, session):
            if session["key"] == "claude:second":
                second.set()
                release.wait(2)
            return SummaryData(
                title="Auto", what="what", story="story",
                close_verdict="keep_open", close_reason="open",
                next_action="auto next", source="llm",
            )

        worker = live.SummaryWorker(self.cfg, summarizer=summarizer)
        worker.start()
        try:
            self.assertTrue(second.wait(2))
            snap = worker.snapshot()
            self.assertEqual(snap["state"], "running")
            self.assertEqual(snap["written"], 1)
            self.assertEqual(snap["done"], 1)
        finally:
            release.set()
            worker.wait(2)

    def test_worker_stop_is_cooperative(self):
        started = threading.Event()
        release = threading.Event()

        def slow(conn, cfg, session):
            started.set()
            release.wait(2)
            return SummaryData(
                title="Auto", what="what", story="story",
                close_verdict="keep_open", close_reason="open",
                next_action="auto next", source="llm",
            )

        conn = self.connect()
        self.add_session(conn, "claude:slow")
        self.add_event(conn, "claude:slow", "u1")
        worker = live.SummaryWorker(self.cfg, summarizer=slow)
        worker.start()
        self.assertTrue(started.wait(2))
        worker.stop()
        release.set()
        worker.wait(2)
        self.assertFalse(worker.active())
        # Stopping never leaves the daemon thread holding the process open.
        self.assertTrue(worker._stop.is_set())

    def test_cached_summaries_are_skipped_on_the_next_batch(self):
        conn = self.connect()
        self.add_session(conn, "claude:one")
        self.add_event(conn, "claude:one", "u1")
        first = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer()
        )
        self.assertEqual(first["total"], 1)
        second = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer()
        )
        self.assertEqual(second["total"], 0)

    def test_reopening_continues_with_the_next_batch(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(7):
            self.add_session(conn, f"claude:s{index}", activity=now - index)
            self.add_event(conn, f"claude:s{index}", "u1")
        first = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer()
        )
        self.assertEqual(first["total"], 5)
        second = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer()
        )
        self.assertEqual(second["total"], 2)
        third = live.summarize_pending(
            conn, self.cfg, summarizer=self.summarizer()
        )
        self.assertEqual(third["total"], 0)


class PendingCliTest(AutoFixture):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "ollama"

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.cli.load_config", return_value=self.cfg):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def fake_summarize(self, calls=None):
        def run(conn, cfg, session):
            if calls is not None:
                calls.append(session["key"])
            return SummaryData(
                title=f"Title {session['key']}", what="pending what",
                story="pending story", close_verdict="keep_open",
                close_reason="open", next_action="pending next", source="llm",
            )
        return run

    def test_pending_fills_only_sessions_without_a_summary(self):
        conn = self.connect()
        self.add_session(conn, "claude:missing")
        self.add_session(conn, "claude:fresh")
        self.add_session(conn, "claude:stale")
        self.add_event(conn, "claude:missing", "u1")
        fresh = self.add_event(conn, "claude:fresh", "u1")
        self.save_summary(conn, "claude:fresh", fresh)
        stale = self.add_event(conn, "claude:stale", "u1")
        self.save_summary(conn, "claude:stale", stale)
        self.add_event(conn, "claude:stale", "a1", kind="assistant")

        calls = []
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize(calls)):
            code, out, err = self.run_cli("summarize", "--pending", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["pending"], 1)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(calls, ["claude:missing"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0],
            3,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0
        )

    def test_pending_is_oldest_first_and_capped_at_five(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(7):
            self.add_session(conn, f"claude:s{index}", activity=now - index)
            self.add_event(conn, f"claude:s{index}", "u1")
        calls = []
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize(calls)):
            code, out, err = self.run_cli("summarize", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 5)
        self.assertEqual(
            calls, ["claude:s6", "claude:s5", "claude:s4",
                    "claude:s3", "claude:s2"],
        )
        self.assertEqual(json.loads(out)["pending"], 5)

    def test_all_summarizes_every_pending_session(self):
        conn = self.connect()
        now = int(time.time())
        for index in range(7):
            self.add_session(conn, f"claude:s{index}", activity=now - index)
            self.add_event(conn, f"claude:s{index}", "u1")
        calls = []
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize(calls)):
            code, _out, err = self.run_cli("summarize", "--all")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 7)

    def test_blocked_sessions_are_not_summarized(self):
        conn = self.connect()
        self.add_session(conn, "claude:q", status="question")
        self.add_session(conn, "claude:a", status="approval")
        self.add_event(conn, "claude:q", "u1")
        self.add_event(conn, "claude:a", "u1")
        calls = []
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize(calls)):
            code, _out, err = self.run_cli("summarize", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [])

    def test_pending_skips_silently_while_the_lock_is_held(self):
        conn = self.connect()
        self.add_session(conn, "claude:busy")
        self.add_event(conn, "claude:busy", "u1")
        calls = []
        with live.BriefLock(self.cfg):
            with mock.patch("pase.summaries.summarize_session",
                            side_effect=self.fake_summarize(calls)):
                code, _out, err = self.run_cli("summarize", "--pending")
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [])
        self.assertIsNone(db.get_summary(conn, "claude:busy"))

    def test_pending_with_no_work_says_so(self):
        self.connect()
        code, out, err = self.run_cli("summarize", "--pending")
        self.assertEqual(code, 0, err)
        self.assertIn("No pending sessions", out)

    def test_session_re_summarizes_a_cached_session(self):
        conn = self.connect()
        self.add_session(conn, "claude:refresh")
        latest = self.add_event(conn, "claude:refresh", "u1")
        self.save_summary(conn, "claude:refresh", latest, title="Old")
        calls = []
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize(calls)):
            code, out, err = self.run_cli(
                "summarize", "--session", "claude:refresh"
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, ["claude:refresh"])
        self.assertIn("Title claude:refresh", out)
        row = db.get_summary(conn, "claude:refresh")
        self.assertEqual(row["title"], "Title claude:refresh")

    def test_unknown_session_is_an_error(self):
        self.connect()
        code, _out, err = self.run_cli("summarize", "--session", "nope")
        self.assertEqual(code, 1)
        self.assertIn("no such session", err)

    def test_blocked_session_can_be_summarized_explicitly(self):
        conn = self.connect()
        self.add_session(conn, "claude:q", status="question")
        self.add_event(conn, "claude:q", "u1")
        with mock.patch("pase.summaries.summarize_session",
                        side_effect=self.fake_summarize()):
            code, _out, err = self.run_cli(
                "summarize", "--session", "claude:q"
            )
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(db.get_summary(conn, "claude:q"))

    def test_deepseek_without_a_key_fails_before_any_call(self):
        conn = self.connect()
        self.add_session(conn, "claude:one")
        self.add_event(conn, "claude:one", "u1")
        self.cfg.llm_backend = "deepseek"
        self.cfg.llm_api_key = ""
        self.cfg.llm_api_key_env = "DEEPSEEK_API_KEY"
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""},
                             clear=False), \
                mock.patch("pase.analysis._chat") as chat:
            code, _out, err = self.run_cli("summarize", "--json")
        self.assertEqual(code, 1)
        self.assertIn("DEEPSEEK_API_KEY is not set", err)
        chat.assert_not_called()


class FakeWorker:
    def __init__(self):
        self.state = "running"
        self.total = 2
        self.done = 0
        self.current = "claude:one"
        self.current_project = "pase"
        self.current_title = "Login"
        self.error = ""
        self.written = 1
        self.stopped = False
        self.started = False

    def start(self):
        self.started = True
        return self

    def snapshot(self):
        return {
            "state": self.state, "total": self.total, "done": self.done,
            "current": self.current,
            "current_project": self.current_project,
            "current_title": self.current_title,
            "error": self.error, "written": self.written,
        }

    def short_status(self):
        if self.state == "running":
            return (f"summarizing {self.done}/{self.total} · "
                    f"{self.current_project} · {self.current_title}")
        return ""

    def stop(self):
        self.stopped = True


class TuiAutoTest(AutoFixture):
    def test_progress_is_shown_and_a_new_summary_refreshes_the_list(self):
        conn = self.connect()
        app = tui.PaseTui(conn, self.cfg, auto_analyze=False)
        worker = FakeWorker()
        app.worker = worker
        app._worker_snapshot = worker.snapshot()
        app._worker_written = 0
        with mock.patch.object(app.live, "refresh") as refresh:
            worker.done = 1
            self.assertTrue(app._poll_worker())
            refresh.assert_called_once()
            self.assertIn("summarizing 1/2", app.analysis_note())
            self.assertIn("pase", app.analysis_note())
            self.assertIn("Login", app.analysis_note())
            self.assertIn("analyzing pase · Login", app._footer(120))

            worker.state = "done"
            self.assertTrue(app._poll_worker())
        self.assertIsNone(app.worker)
        self.assertIn("summarized 1/2", app.state.message)

    def test_start_and_stop_use_the_shared_worker(self):
        conn = self.connect()
        self.add_session(conn, "claude:pending")
        self.add_event(conn, "claude:pending", "u1")
        self.cfg.no_llm = False
        app = tui.PaseTui(conn, self.cfg)
        fake = FakeWorker()
        with mock.patch("pase.tui.live.SummaryWorker",
                        return_value=fake) as factory:
            self.assertIs(app.start_auto_analysis(), fake)
        factory.assert_called_once()
        app._stop_worker()
        self.assertTrue(fake.stopped)

    def test_start_skips_blocked_and_cached_sessions(self):
        conn = self.connect()
        self.add_session(conn, "claude:q", status="question")
        self.add_session(conn, "claude:done")
        latest = self.add_event(conn, "claude:done", "u1")
        self.save_summary(conn, "claude:done", latest)
        self.add_event(conn, "claude:q", "u1")
        self.cfg.no_llm = False
        app = tui.PaseTui(conn, self.cfg)
        with mock.patch("pase.tui.live.SummaryWorker") as factory:
            self.assertIsNone(app.start_auto_analysis())
        factory.assert_not_called()

    def test_no_llm_or_disabled_config_does_not_start_a_worker(self):
        conn = self.connect()
        self.add_session(conn, "claude:pending")
        self.add_event(conn, "claude:pending", "u1")
        self.cfg.no_llm = True
        app = tui.PaseTui(conn, self.cfg)
        with mock.patch("pase.tui.live.SummaryWorker") as factory:
            self.assertIsNone(app.start_auto_analysis())
        factory.assert_not_called()

        self.cfg.no_llm = False
        app = tui.PaseTui(conn, self.cfg, auto_analyze=False)
        with mock.patch("pase.tui.live.SummaryWorker") as factory:
            self.assertIsNone(app.start_auto_analysis())
        factory.assert_not_called()
