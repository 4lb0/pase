import json
import os
import time
import urllib.error
from unittest import mock

from pase import analysis, cli, inbox, sync

from helpers import (
    PaseTest,
    add_opencode_part,
    basic_claude_entries,
    update_opencode_part,
)


class SyncTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.legacy_defaults()

    def queue_rows(self, conn):
        return conn.execute(
            "SELECT * FROM analysis_queue ORDER BY id"
        ).fetchall()

    def test_first_sync_tracks_session_and_enqueues(self):
        ds = self.claude_session()
        report = self.run_sync([ds])
        self.assertEqual(report["new"], 1)
        self.assertGreater(report["events"], 0)
        self.assertEqual(report["queued"], 1)

        conn = self.connect()
        session = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual(session["key"], ds.key)
        self.assertEqual(session["status"], "awaiting")
        self.assertEqual(session["analyzed_upto"] > 0, True)
        item = conn.execute("SELECT * FROM work_items").fetchone()
        self.assertEqual(session["work_item_id"], item["id"])

        snapshot = conn.execute("SELECT * FROM snapshots").fetchone()
        self.assertEqual(snapshot["source"], "deterministic")
        self.assertIn("login bug", snapshot["why_goal"])
        self.assertEqual(snapshot["done"], "")

        queue = self.queue_rows(conn)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["status"], "done")

    def test_ingest_one_stores_a_detached_session_without_items(self):
        ds = self.claude_session(sid="past-1")
        conn = self.connect()
        row = sync.ingest_one(conn, self.cfg, ds)
        self.assertIsNotNone(row)
        self.assertEqual(row["key"], ds.key)
        self.assertEqual(row["detached"], 1)
        self.assertEqual(row["status"], "awaiting")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0
        )
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertGreater(events, 0)

        # A second call is incremental and does not duplicate events.
        sync.ingest_one(conn, self.cfg, ds)
        again = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(again, events)

    def test_delta_while_awaiting_enqueues_again(self):
        ds = self.claude_session()
        self.run_sync([ds])
        self.run_sync([ds])
        conn = self.connect()
        self.assertEqual(len(self.queue_rows(conn)), 1)  # no new events

        entry = {
            "type": "assistant", "uuid": "delta-1",
            "timestamp": "2026-11-30T03:00:00.000Z",
            "message": {"id": "msg_delta", "role": "assistant",
                        "content": [{"type": "text", "text": "Also update docs."}]},
        }
        with open(ds.transcript_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        report = self.run_sync([ds])
        self.assertEqual(report["queued"], 1)
        queue = self.queue_rows(conn)
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[-1]["reason"], "delta")

    def test_transition_working_to_awaiting(self):
        ds = self.claude_session(status="working")
        report = self.run_sync([ds])
        self.assertEqual(report["queued"], 0)
        conn = self.connect()
        self.assertEqual(self.queue_rows(conn), [])

        ds.status = "awaiting"
        report = self.run_sync([ds])
        self.assertEqual(report["queued"], 1)
        self.assertEqual(self.queue_rows(conn)[0]["reason"], "transition")

    def test_resumed_session_is_analyzed_again_on_return(self):
        ds = self.claude_session(status="awaiting")
        self.run_sync([ds])
        ds.status = "working"
        self.run_sync([ds])
        ds.status = "awaiting"
        self.run_sync([ds])
        conn = self.connect()
        queue = self.queue_rows(conn)
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[-1]["reason"], "transition")

    def test_detached_sessions_are_retained_and_not_deleted(self):
        ds = self.claude_session()
        self.run_sync([ds])
        report = self.run_sync([])
        self.assertEqual(report["detached"], 1)

        conn = self.connect()
        session = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual(session["detached"], 1)
        self.assertEqual(session["status"], "awaiting")
        self.assertIsNotNone(session["last_seen"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)

        self.run_sync([])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
        views = inbox.list_views(conn, self.cfg)
        self.assertEqual(len(views), 1)
        self.assertTrue(any(view["detached"] for view in views))

    def test_one_broken_session_does_not_abort_sync(self):
        broken = self.claude_session(sid="broken", status="awaiting")
        broken.transcript_path = str(self.tmp / "missing.jsonl")
        good = self.claude_session(sid="good", status="awaiting")

        report = self.run_sync([broken, good])
        self.assertEqual(report["new"], 2)
        self.assertGreater(report["events"], 0)
        conn = self.connect()
        row = conn.execute(
            "SELECT * FROM sessions WHERE key=?", ("claude:broken",)
        ).fetchone()
        self.assertIn("not readable", row["issue"])

    def test_truncation_rescan_dedupes_events(self):
        ds = self.claude_session()
        self.run_sync([ds])
        conn = self.connect()
        before = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertGreater(before, 0)

        entries = basic_claude_entries()
        with open(ds.transcript_path, "w", encoding="utf-8") as fh:
            for entry in entries[:2]:
                fh.write(json.dumps(entry) + "\n")
        self.run_sync([ds])
        after = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(after, before)

        entry = {
            "type": "assistant", "uuid": "after-truncate",
            "message": {"id": "m", "role": "assistant",
                        "content": [{"type": "text", "text": "new after reset"}]},
        }
        with open(ds.transcript_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        self.run_sync([ds])
        final = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(final, before + 1)

    def test_two_sessions_get_two_items(self):
        one = self.claude_session(sid="one")
        two = self.claude_session(sid="two")
        self.run_sync([one, two])
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 2)

    def test_closed_item_is_not_reanalyzed(self):
        ds = self.claude_session()
        self.run_sync([ds])
        conn = self.connect()
        item = conn.execute("SELECT id FROM work_items").fetchone()["id"]
        conn.execute("UPDATE work_items SET status='done' WHERE id=?", (item,))
        conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM analysis_queue").fetchone()[0]

        entry = {
            "type": "assistant", "uuid": "closed-delta",
            "message": {"id": "m", "role": "assistant",
                        "content": [{"type": "text", "text": "more work"}]},
        }
        with open(ds.transcript_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        report = self.run_sync([ds])
        self.assertEqual(report["queued"], 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM analysis_queue").fetchone()[0], before
        )

    def test_discovery_failure_does_not_detach(self):
        from pase import sessions_ls

        ds = self.claude_session()
        self.run_sync([ds])
        with mock.patch("pase.sync.sessions_ls.discover",
                        side_effect=sessions_ls.DiscoveryError("boom")):
            report = sync.run(self.cfg, analyze=True, log=lambda *_: None)
        self.assertTrue(report["errors"])
        conn = self.connect()
        session = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual(session["detached"], 0)
        self.assertEqual(session["status"], "awaiting")

    def test_opencode_late_part_is_stored_and_updated_once(self):
        from helpers import add_opencode_assistant_message

        ds = self.opencode_session()
        add_opencode_assistant_message(self.opencode_path, ds.session_id, "m9", 9)
        self.run_sync([ds])
        conn = self.connect()
        before = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_id='m9:p0'"
        ).fetchone()[0], 0)

        add_opencode_part(self.opencode_path, ds.session_id, "m9", 0, "late text")
        self.run_sync([ds])
        after = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(after, before + 1)
        row = conn.execute("SELECT * FROM events WHERE event_id='m9:p0'").fetchone()
        self.assertEqual(row["text"], "late text")

        update_opencode_part(self.opencode_path, "m9", 0, "late text, updated")
        self.run_sync([ds])
        final = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        self.assertEqual(final, after)  # update, never duplicate
        row = conn.execute("SELECT * FROM events WHERE event_id='m9:p0'").fetchone()
        self.assertEqual(row["text"], "late text, updated")

    def test_missing_opencode_db_records_issue(self):
        ds = self.opencode_session()
        ds.transcript_path = str(self.tmp / "missing.db")
        self.run_sync([ds])
        conn = self.connect()
        row = conn.execute("SELECT * FROM sessions WHERE key=?", (ds.key,)).fetchone()
        self.assertIn("not found", row["issue"] or "")

    def test_working_session_gets_snapshot_and_detached_row_is_not_blank(self):
        ds = self.claude_session(status="working")
        self.run_sync([ds])
        conn = self.connect()
        self.assertIsNotNone(db_snapshot := conn.execute(
            "SELECT * FROM snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone())
        self.assertIn("login bug", db_snapshot["why_goal"])

        # The pane disappears: the session is detached, still not blank.
        self.run_sync([])
        self.assertTrue(conn.execute(
            "SELECT detached FROM sessions WHERE key=?", (ds.key,)
        ).fetchone()["detached"])
        view = inbox.list_views(conn, self.cfg)[0]
        self.assertIn("login bug", view["why"])
        self.assertTrue(view["next_action"])

        text = inbox.render_inbox(conn, self.cfg)
        self.assertNotIn("(no goal captured yet)", text)
        self.assertNotIn("(unknown)", text)

    def test_merged_item_keeps_original_why_and_latest_remaining(self):
        entries_a = basic_claude_entries()
        entries_b = [{
            "type": "user", "uuid": "b1",
            "timestamp": "2026-11-30T04:00:00.000Z",
            "message": {"role": "user", "content": "Add the missing docs."},
        }]
        a = self.claude_session(entries=entries_a, sid="a")
        b = self.claude_session(entries=entries_b, sid="b")
        a.last_activity, b.last_activity = 1_700_000_000, 1_700_000_100
        self.run_sync([a, b])
        conn = self.connect()
        item_a = conn.execute(
            "SELECT work_item_id FROM sessions WHERE key=?", (a.key,)
        ).fetchone()[0]
        item_b = conn.execute(
            "SELECT work_item_id FROM sessions WHERE key=?", (b.key,)
        ).fetchone()[0]

        import io
        from contextlib import redirect_stdout

        with redirect_stdout(io.StringIO()):
            code = cli.main(["merge", item_b, item_a, "--no-sync"])
        self.assertEqual(code, 0)

        entry = {
            "type": "assistant", "uuid": "b2",
            "message": {"id": "bmsg2", "role": "assistant",
                        "content": [{"type": "text", "text": "Docs drafted."}]},
        }
        with open(b.transcript_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        self.run_sync([a, b])

        snap = conn.execute(
            "SELECT * FROM snapshots WHERE work_item_id=? ORDER BY id DESC LIMIT 1",
            (item_a,),
        ).fetchone()
        self.assertIn("login bug", snap["why_goal"])
        self.assertIn("docs", snap["remaining"].lower())
        view = inbox.build_view(conn, conn.execute(
            "SELECT * FROM work_items WHERE id=?", (item_a,)
        ).fetchone(), time.time())
        self.assertIn("login bug", view["why"])

    def test_analysis_queue_does_not_starve_the_sixth_session(self):
        sessions = [
            self.claude_session(sid=f"s{i}", status="awaiting")
            for i in range(6)
        ]
        self.cfg.no_llm = False
        self.cfg.llm_retry_seconds = 300
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            self.run_sync(sessions, analyze=True)
            conn = self.connect()
            first = conn.execute(
                "SELECT session_key, attempts FROM analysis_queue ORDER BY id"
            ).fetchall()
            self.assertEqual(len(first), 6)
            self.assertEqual(sum(1 for r in first if r["attempts"] == 0), 1)

            self.run_sync(sessions, analyze=True)
            rows = conn.execute(
                "SELECT session_key, attempts, status FROM analysis_queue ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["attempts"] >= 1 for r in rows))
        self.assertTrue(all(r["status"] == "pending" for r in rows))

    def test_repeated_failures_are_dead_lettered(self):
        ds = self.claude_session()
        self.run_sync([ds])
        conn = self.connect()
        session = conn.execute(
            "SELECT * FROM sessions WHERE key=?", (ds.key,)
        ).fetchone()
        upto = conn.execute(
            "SELECT MAX(id) FROM events WHERE session_key=?", (ds.key,)
        ).fetchone()[0]
        analysis.enqueue(conn, ds.key, session["work_item_id"], "test", upto)
        self.cfg.no_llm = False
        self.cfg.llm_retry_seconds = 0
        self.cfg.llm_max_attempts = 2
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            analysis.process_queue(conn, self.cfg, now_ts=10_000)
            analysis.process_queue(conn, self.cfg, now_ts=10_001)
        rows = conn.execute("SELECT * FROM analysis_queue ORDER BY id").fetchall()
        failed = [r for r in rows if r["status"] == "failed"]
        self.assertTrue(failed)
        self.assertGreaterEqual(failed[0]["attempts"], 2)

    def test_git_ignores_inherited_git_dir_environment(self):
        import shutil
        import subprocess

        from pase import gitinfo

        if shutil.which("git") is None:
            self.skipTest("git is not available")
        repo = self.tmp / "repo"
        repo.mkdir()
        proc = subprocess.run(
            ["git", "init", "-q", str(repo)],
            capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            self.skipTest(f"git init failed: {proc.stderr}")
        with mock.patch.dict(os.environ, {
            "GIT_DIR": "/nonexistent/git-dir",
            "GIT_WORK_TREE": "/nonexistent/work-tree",
            "GIT_INDEX_FILE": "/nonexistent/index",
        }):
            info = gitinfo.collect(str(repo))
        self.assertTrue(info["available"], info)
        self.assertEqual(info["reason"], "")

    def test_state_dir_and_db_permissions_are_private(self):
        import os
        import stat

        from pase import db

        nested = self.tmp / "private" / "state.db"
        previous_umask = os.umask(0)  # a naive mkdir/open would be world-accessible
        try:
            conn = db.open_db(nested)
        finally:
            os.umask(previous_umask)
        conn.close()
        self.assertEqual(
            stat.S_IMODE(os.stat(nested.parent).st_mode), 0o700
        )
        self.assertEqual(stat.S_IMODE(os.stat(nested).st_mode), 0o600)

    def test_lock_blocks_concurrent_sync_and_reclaims_stale(self):
        path = sync.lock_path(self.cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{os.getpid()} {int(time.time())}")
        with self.assertRaises(sync.LockHeld):
            self.run_sync([])
        path.unlink()

        path.write_text("999999 0")
        self.run_sync([])
        self.assertFalse(path.exists())
