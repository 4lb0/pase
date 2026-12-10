import io
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from pase import cli, db, inbox

from helpers import PaseTest


class CommandTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.legacy_defaults()

    def add_session(self, conn, key: str, status: str = "awaiting") -> str | None:
        item = db.create_work_item(conn)
        kind, session_id = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'test', '/tmp/proj', 'proj', ?, 1, ?, ?, 0, 0, ?, ?)",
            (key, kind, session_id, item, status, now, now, now, now),
        )
        conn.commit()
        return item

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def test_note_appends_and_edits_why(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:note")
        code, out, _ = self.run_cli("note", item, "remember the migration")
        self.assertEqual(code, 0)
        code, _, _ = self.run_cli("note", item, "--why", "Ship the auth fix")
        self.assertEqual(code, 0)

        row = db.resolve_item(conn, item)
        self.assertIn("remember the migration", row["note"])
        view = inbox.build_view(conn, row, time.time())
        self.assertEqual(view["why"], "Ship the auth fix")

    def test_note_requires_something(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:empty")
        code, _, err = self.run_cli("note", item)
        self.assertEqual(code, 2)
        self.assertIn("nothing to do", err)

    def test_link_and_unlink(self):
        conn = self.connect()
        first = self.add_session(conn, "claude:one")
        second = self.add_session(conn, "claude:two")
        code, _, _ = self.run_cli("link", "claude:two", first)
        self.assertEqual(code, 0)
        row = db.resolve_session(conn, "claude:two")
        self.assertEqual(row["work_item_id"], first)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE work_item_id=?", (second,)
        ).fetchone()[0], 0)

        code, _, _ = self.run_cli("unlink", "claude:two")
        self.assertEqual(code, 0)
        row = db.resolve_session(conn, "claude:two")
        self.assertIsNone(row["work_item_id"])
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertEqual(ids, [first])

    def test_merge_moves_sessions_and_hides_source(self):
        conn = self.connect()
        source = self.add_session(conn, "claude:src")
        target = self.add_session(conn, "claude:dst")
        code, out, _ = self.run_cli("merge", source, target)
        self.assertEqual(code, 0)
        self.assertIn(target, out)
        source_row = db.resolve_item(conn, source)
        self.assertEqual(source_row["merged_into"], target)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE work_item_id=?", (target,)
        ).fetchone()[0], 2)
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertEqual(ids, [target])

    def test_split_creates_new_item(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:left")
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES ('claude:right', 'claude', 'right', ?, 'test', '/tmp/proj', "
            "'proj', 'awaiting', 1, ?, ?, 0, 0, ?, ?)",
            (item, now, now, now, now),
        )
        conn.commit()
        code, out, _ = self.run_cli("split", item, "claude:right")
        self.assertEqual(code, 0)
        new_id = out.strip().split()[-1]
        self.assertTrue(new_id.startswith("w_"))
        row = db.resolve_session(conn, "claude:right")
        self.assertEqual(row["work_item_id"], new_id)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE work_item_id=?", (item,)
        ).fetchone()[0], 1)

    def test_split_requires_two_sessions(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:only")
        code, _, err = self.run_cli("split", item, "claude:only")
        self.assertEqual(code, 1)
        self.assertIn("only one session", err)

    def test_snooze_hides_and_resurfaces(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:snooze")
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertIn(item, ids)

        code, out, _ = self.run_cli("snooze", item, "30m")
        self.assertEqual(code, 0)
        self.assertIn("snoozed until", out)
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertNotIn(item, ids)

        conn.execute("UPDATE work_items SET snoozed_until=? WHERE id=?",
                     (int(time.time()) - 5, item))
        conn.commit()
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertIn(item, ids)

    def test_done_and_dismiss(self):
        conn = self.connect()
        done = self.add_session(conn, "claude:done")
        dismissed = self.add_session(conn, "claude:dismissed")
        self.assertEqual(self.run_cli("done", done)[0], 0)
        self.assertEqual(self.run_cli("dismiss", dismissed)[0], 0)
        self.assertEqual(db.resolve_item(conn, done)["status"], "done")
        self.assertEqual(db.resolve_item(conn, dismissed)["status"], "dismissed")
        self.assertEqual(inbox.list_views(conn, self.cfg), [])

    def test_resume_copy_uses_clipboard(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:copy")
        with mock.patch("pase.inbox.copy_text",
                        return_value=(True, "copied with pbcopy")):
            code, out, err = self.run_cli("resume", item, "--copy")
        self.assertEqual(code, 0)
        self.assertIn("Continuation prompt", out)
        self.assertIn("copied with pbcopy", err)

    def test_resume_unknown_item(self):
        code, _, err = self.run_cli("resume", "w_nope")
        self.assertEqual(code, 1)
        self.assertIn("no such work item", err)

    def add_raw_item(self, conn, item_id: str) -> None:
        now = int(time.time())
        conn.execute(
            "INSERT INTO work_items (id, status, created_at, updated_at) "
            "VALUES (?, 'active', ?, ?)",
            (item_id, now, now),
        )
        conn.commit()

    def test_ambiguous_and_substring_ids_are_rejected(self):
        conn = self.connect()
        self.add_raw_item(conn, "w_abc111")
        self.add_raw_item(conn, "w_abc222")
        self.add_raw_item(conn, "w_zzz999")

        # Exact ids and unambiguous prefixes resolve.
        self.assertEqual(db.resolve_item(conn, "w_abc111")["id"], "w_abc111")
        self.assertEqual(db.resolve_item(conn, "abc111")["id"], "w_abc111")
        self.assertEqual(db.resolve_item(conn, "w_zzz")["id"], "w_zzz999")
        # Ambiguous prefix and arbitrary substrings do not.
        self.assertIsNone(db.resolve_item(conn, "abc"))
        self.assertIsNone(db.resolve_item(conn, "bc1"))

        code, _, err = self.run_cli("done", "abc")
        self.assertEqual(code, 1)
        self.assertIn("no such work item", err)
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM work_items WHERE status='done'"
            ).fetchone()[0],
            0,
        )

    def test_link_enqueues_analysis_for_the_item(self):
        conn = self.connect()
        target = self.add_session(conn, "claude:link-target")
        self.add_session(conn, "claude:link-source")
        conn.execute(
            "UPDATE analysis_queue SET status='skipped' WHERE status='pending'"
        )
        conn.commit()

        code, _, _ = self.run_cli("link", "claude:link-source", target)
        self.assertEqual(code, 0)
        row = conn.execute(
            "SELECT * FROM analysis_queue WHERE session_key='claude:link-source' "
            "AND status='pending'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["work_item_id"], target)
        self.assertEqual(row["reason"], "link")

    def test_unlink_enqueues_analysis_for_remaining_session(self):
        conn = self.connect()
        item = self.add_session(conn, "claude:keep")
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES ('claude:go', 'claude', 'go', ?, 'test', '/tmp/proj', "
            "'proj', 'awaiting', 1, ?, ?, 0, 0, ?, ?)",
            (item, now, now, now, now),
        )
        conn.commit()
        conn.execute(
            "UPDATE analysis_queue SET status='skipped' WHERE status='pending'"
        )
        conn.commit()

        code, _, _ = self.run_cli("unlink", "claude:go")
        self.assertEqual(code, 0)
        row = conn.execute(
            "SELECT * FROM analysis_queue WHERE session_key='claude:keep' "
            "AND status='pending'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["reason"], "unlink")
