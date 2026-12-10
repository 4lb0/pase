import time

from pase import analysis, db, inbox
from pase.models import SnapshotData

from helpers import PaseTest


class InboxTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.legacy_defaults()

    def add_item(self, conn, key: str, status: str = "awaiting",
                 classification: str = "incomplete", activity: int | None = None,
                 dirty: bool = False, source: str = "llm",
                 item_status: str = "active", snooze: int | None = None,
                 detached: int = 0, unclear: bool = False) -> str:
        item = db.create_work_item(conn)
        kind, session_id = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, ?)",
            (key, kind, session_id, item, "test", "/tmp/proj", "proj",
             status, activity if activity is not None else now, now,
             detached, now, now),
        )
        conn.execute(
            "UPDATE work_items SET status=?, snoozed_until=? WHERE id=?",
            (item_status, snooze, item),
        )
        analysis.insert_snapshot(
            conn, item, key,
            SnapshotData(
                why_goal=f"goal for {key}", done="", decisions="",
                remaining="something remains", next_action="run the tests",
                classification=classification, source=source,
                unclear=unclear, git={"dirty": dirty},
            ),
        )
        conn.commit()
        return item

    def test_exclusions_done_dismissed_and_snoozed(self):
        conn = self.connect()
        now = int(time.time())
        active = self.add_item(conn, "claude:active")
        self.add_item(conn, "claude:done", item_status="done")
        self.add_item(conn, "claude:dismissed", item_status="dismissed")
        self.add_item(conn, "claude:future", snooze=now + 3600)
        past = self.add_item(conn, "claude:past", snooze=now - 3600)

        ids = [view["item"]["id"] for view in inbox.list_views(conn, self.cfg)]
        self.assertIn(active, ids)
        self.assertIn(past, ids)
        self.assertNotIn(
            conn.execute("SELECT id FROM work_items WHERE status='done'").fetchone()["id"],
            ids,
        )
        self.assertEqual(len(ids), 2)

    def test_order_checkpoint_dirty_activity(self):
        conn = self.connect()
        now = int(time.time())
        a = self.add_item(conn, "claude:a", classification="incomplete",
                          activity=now - 100, dirty=False)
        b = self.add_item(conn, "claude:b", classification="awaiting_validation",
                          activity=now, dirty=True)
        c = self.add_item(conn, "claude:c", classification="incomplete",
                          activity=now - 10, dirty=True)
        ids = [view["item"]["id"] for view in inbox.list_views(conn, self.cfg)]
        self.assertEqual(ids, [b, c, a])

    def test_hide_working_but_keep_detached(self):
        conn = self.connect()
        self.add_item(conn, "claude:busy", status="working")
        live = self.add_item(conn, "claude:waiting", status="awaiting")
        detached = self.add_item(conn, "claude:detached", status="working",
                                 detached=1)
        ids = [view["item"]["id"] for view in inbox.list_views(conn, self.cfg)]
        self.assertIn(live, ids)
        self.assertIn(detached, ids)
        self.assertEqual(len(ids), 2)

    def test_checkpoint_is_visible_while_its_session_is_working(self):
        conn = self.connect()
        item = self.add_item(conn, "claude:paused", status="working")
        conn.execute(
            "UPDATE work_items SET origin='checkpoint', checkpoint_at=? "
            "WHERE id=?",
            (int(time.time()), item),
        )
        conn.commit()
        ids = [view["item"]["id"] for view in inbox.list_views(conn, self.cfg)]
        self.assertIn(item, ids)

    def test_render_is_short_and_marks_legacy(self):
        conn = self.connect()
        self.add_item(conn, "claude:x", source="deterministic")
        text = inbox.render_inbox(conn, self.cfg)
        self.assertIn("[legacy]", text)
        self.assertIn("why:", text)
        self.assertIn("next:", text)

    def test_resume_text_has_sections_and_tmux(self):
        conn = self.connect()
        item = self.add_item(conn, "claude:r")
        conn.execute(
            "UPDATE sessions SET tmux_target='dev:2.0' WHERE work_item_id=?",
            (item,),
        )
        conn.commit()
        text = inbox.render_resume(conn, item, self.cfg)
        for heading in ("Why & Goal", "Status", "Done", "Decisions",
                        "Remaining", "Next action", "Continuation prompt"):
            self.assertIn(heading, text)
        self.assertIn("tmux switch-client -t dev:2.0", text)
        self.assertIn("goal for claude:r", text)

    def test_continuation_prompt_is_self_contained(self):
        conn = self.connect()
        item = self.add_item(conn, "claude:p")
        view = inbox.build_view(conn, db.resolve_item(conn, item), time.time())
        prompt = inbox.continuation_prompt(view)
        self.assertIn("Why & goal:", prompt)
        self.assertIn("Next action: run the tests", prompt)
        self.assertIn("claude:p", prompt)
        self.assertIn("do not commit", prompt.lower())

    def test_unclear_flag_is_visible_everywhere(self):
        conn = self.connect()
        item = self.add_item(conn, "claude:unclear", unclear=True)
        self.assertIn("[unclear]", inbox.render_inbox(conn, self.cfg))
        self.assertIn("[unclear]", inbox.render_show(conn, item, self.cfg))
        self.assertIn("[unclear]", inbox.render_resume(conn, item, self.cfg))

    def test_item_without_snapshot_is_hidden_unless_awaiting(self):
        conn = self.connect()
        self.cfg.hide_working = False
        working = db.create_work_item(conn)
        awaiting = db.create_work_item(conn)
        now = int(time.time())
        for key, item, status in (
            ("claude:nosnap-work", working, "working"),
            ("claude:nosnap-wait", awaiting, "awaiting"),
        ):
            conn.execute(
                "INSERT INTO sessions (key, kind, session_id, work_item_id, "
                "name, cwd, project, status, confirmed, last_activity, "
                "last_seen, detached, analyzed_upto, created_at, updated_at) "
                "VALUES (?, 'claude', ?, ?, 'test', '/tmp/proj', 'proj', ?, "
                "1, ?, ?, 0, 0, ?, ?)",
                (key, key.split(":")[1], item, status, now, now, now, now),
            )
        conn.commit()
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertNotIn(working, ids)
        self.assertIn(awaiting, ids)

    def test_snooze_duration_parsing(self):
        self.assertEqual(inbox.parse_duration("30m"), 1800)
        self.assertEqual(inbox.parse_duration("2h"), 7200)
        self.assertEqual(inbox.parse_duration("1d"), 86400)
        self.assertEqual(inbox.parse_duration("1d2h"), 93600)
        self.assertEqual(inbox.parse_duration("2"), 7200)
        with self.assertRaises(ValueError):
            inbox.parse_duration("soon")
