"""v2 return model: deliberate checkpoints, short views, no auto items."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from pase import analysis, checkpoint, cli, db, inbox, sync
from pase.models import DiscoveredSession, SnapshotData

from helpers import PaseTest, basic_claude_entries


class CheckpointTest(PaseTest):
    def add_session(self, conn, key="claude:s1", item_id=None,
                    status="awaiting", cwd=None, tmux_pane="%9"):
        kind, session_id = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, tmux_target, tmux_pane, confirmed, "
            "last_activity, last_seen, detached, analyzed_upto, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, 'test', ?, 'proj', ?, 'dev:1.0', "
            "?, 1, ?, ?, 0, 0, ?, ?)",
            (
                key, kind, session_id, item_id, cwd or str(self.tmp), status,
                tmux_pane, now, now, now, now,
            ),
        )
        conn.commit()
        return conn.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()

    def add_event(self, conn, key: str, text: str, kind: str = "user"):
        conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (key, f"e-{text[:8]}-{time.time_ns()}", time.time(), kind, kind,
             text, db.now()),
        )
        conn.commit()

    def checkpoint(self, conn, action="next step", **kwargs):
        return checkpoint.record(
            conn, self.cfg, action, project_path=str(self.tmp), **kwargs
        )

    def test_creates_one_item_with_a_user_snapshot_and_git(self):
        conn = self.connect()
        result = self.checkpoint(
            conn, "arreglar el mock de auth", why="correr los tests del front",
            done="vitest instalado", remaining="mock roto",
        )
        self.assertTrue(result["created"])
        item = db.resolve_item(conn, result["id"])
        self.assertEqual(item["origin"], "checkpoint")
        self.assertEqual(item["project"], self.tmp.name)
        self.assertIsNotNone(item["checkpoint_at"])
        snapshot = db.latest_snapshot(conn, result["id"])
        self.assertEqual(snapshot["source"], "user")
        self.assertEqual(snapshot["next_action"], "arreglar el mock de auth")
        self.assertEqual(snapshot["why_goal"], "correr los tests del front")
        self.assertEqual(snapshot["done"], "vitest instalado")
        self.assertEqual(snapshot["remaining"], "mock roto")
        self.assertIn("available", json.loads(snapshot["git_json"]))
        # No LLM, no analysis queue on the checkpoint path.
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM analysis_queue").fetchone()[0], 0
        )
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("checkpoint called the LLM")):
            self.checkpoint(conn, "second step")

    def test_second_checkpoint_same_project_updates_the_item(self):
        conn = self.connect()
        first = self.checkpoint(conn, "first", why="original why", now_ts=100)
        second = self.checkpoint(
            conn, "second", done="did the first bit", now_ts=200
        )
        self.assertEqual(first["id"], second["id"])
        self.assertFalse(second["created"])
        item = db.resolve_item(conn, first["id"])
        self.assertEqual(item["why_goal"], "original why")
        self.assertEqual(item["checkpoint_at"], 200)
        snapshot = db.latest_snapshot(conn, first["id"])
        self.assertEqual(snapshot["next_action"], "second")
        self.assertEqual(snapshot["done"], "did the first bit")
        self.assertEqual(snapshot["why_goal"], "original why")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 1
        )

    def test_subdirectory_matches_the_repo_checkpoint(self):
        conn = self.connect()
        first = self.checkpoint(conn, "first", why="repo why", now_ts=100)
        nested = self.tmp / "src" / "pkg"
        nested.mkdir(parents=True)
        second = checkpoint.record(
            conn, self.cfg, "from a subdir", project_path=str(nested),
            now_ts=200,
        )
        self.assertEqual(second["id"], first["id"])

    def test_explicit_session_attaches_and_wins_over_the_cwd(self):
        conn = self.connect()
        item = db.create_work_item(conn)
        self.add_session(conn, "claude:s1", item_id=item)
        other = self.tmp / "elsewhere"
        other.mkdir()
        result = checkpoint.record(
            conn, self.cfg, "continue the session", why="explicit session",
            session_ref="claude:s1", project_path=str(other),
        )
        self.assertEqual(result["id"], item)
        self.assertEqual(result["session"], "claude:s1")
        row = db.resolve_session(conn, "claude:s1")
        self.assertEqual(row["work_item_id"], item)
        self.assertEqual(db.resolve_item(conn, item)["origin"], "checkpoint")

    def test_promoting_a_legacy_item_keeps_only_user_fields(self):
        conn = self.connect()
        item = db.create_work_item(
            conn, origin="session", cwd=str(self.tmp),
            project=self.tmp.name,
        )
        conn.execute(
            "UPDATE work_items SET why_goal='legacy why' WHERE id=?", (item,)
        )
        conn.commit()
        self.add_session(conn, "claude:s1", item_id=item)
        analysis.insert_snapshot(
            conn, item, "claude:s1",
            SnapshotData(
                why_goal="legacy why", done="agent claims done",
                decisions="legacy decision", remaining="legacy remaining",
                next_action="legacy next", classification="likely_complete",
                source="deterministic", unclear=False,
            ),
        )
        result = self.checkpoint(
            conn, "real next", why="real why", session_ref="claude:s1"
        )
        self.assertEqual(result["id"], item)
        snapshot = db.latest_snapshot(conn, item)
        self.assertEqual(snapshot["source"], "user")
        self.assertEqual(snapshot["why_goal"], "real why")
        self.assertEqual(snapshot["done"], "")
        self.assertEqual(snapshot["remaining"], "")
        self.assertEqual(snapshot["decisions"], "")
        self.assertEqual(snapshot["classification"], "incomplete")

    def test_explicit_unattached_session_is_attached_to_the_new_item(self):
        conn = self.connect()
        self.add_session(conn, "claude:loose", item_id=None)
        result = checkpoint.record(
            conn, self.cfg, "pick it up", session_ref="claude:loose",
            project_path=str(self.tmp),
        )
        row = db.resolve_session(conn, "claude:loose")
        self.assertEqual(row["work_item_id"], result["id"])
        self.assertEqual(result["session"], "claude:loose")

    def test_tmux_pane_session_attaches_to_its_existing_item(self):
        conn = self.connect()
        first = checkpoint.record(
            conn, self.cfg, "pane work", why="pane why",
            project_path=str(self.tmp / "one"),
        )
        self.add_session(conn, "claude:pane", item_id=first["id"],
                         tmux_pane="%1")
        discovered = DiscoveredSession(
            kind="claude", session_id="pane", status="awaiting",
            cwd=str(self.tmp / "elsewhere"), tmux_pane="%7",
        )
        other = self.tmp / "elsewhere"
        other.mkdir()
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}), \
                mock.patch("pase.checkpoint.sessions_ls.discover",
                           return_value=[discovered]):
            result = checkpoint.record(
                conn, self.cfg, "from the pane",
                project_path=str(other),
            )
        self.assertEqual(result["id"], first["id"])
        self.assertEqual(result["session"], "claude:pane")

    def test_missing_sessions_ls_degrades_to_cwd_matching(self):
        conn = self.connect()
        first = self.checkpoint(conn, "first", why="cwd why")
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%7"}), \
                mock.patch("pase.checkpoint.sessions_ls.discover",
                           side_effect=RuntimeError("no sessions-ls")):
            second = checkpoint.record(
                conn, self.cfg, "second", project_path=str(self.tmp)
            )
        self.assertEqual(second["id"], first["id"])

    def test_why_is_inferred_from_the_first_user_prompt_else_unclear(self):
        conn = self.connect()
        self.add_session(conn, "claude:infer", item_id=None)
        self.add_event(conn, "claude:infer", "Ship the auth fix")
        result = checkpoint.record(
            conn, self.cfg, "run the tests", session_ref="claude:infer",
            project_path=str(self.tmp),
        )
        self.assertEqual(result["why"], "Ship the auth fix")
        self.assertFalse(result["unclear"])

        blank = tempfile.TemporaryDirectory()
        self.addCleanup(blank.cleanup)
        unknown = checkpoint.record(
            conn, self.cfg, "start something", project_path=blank.name
        )
        self.assertEqual(unknown["why"], "")
        self.assertTrue(unknown["unclear"])
        self.assertIn("[unclear]", check_for := checkpoint.format_result(unknown))
        self.assertIn("pase resume", check_for)

    def test_omitted_fields_keep_previous_and_blocked_is_a_flag(self):
        conn = self.connect()
        first = self.checkpoint(
            conn, "first", why="why", done="done", remaining="remaining"
        )
        self.checkpoint(conn, "second", blocked=True)
        item = db.resolve_item(conn, first["id"])
        self.assertTrue(item["blocked"])
        snap = db.latest_snapshot(conn, first["id"])
        self.assertEqual(snap["done"], "done")
        self.assertEqual(snap["remaining"], "remaining")
        self.assertEqual(snap["classification"], "needs_decision")
        # A later checkpoint does not silently clear the blocked flag.
        self.checkpoint(conn, "third")
        self.assertTrue(db.resolve_item(conn, first["id"])["blocked"])

    def test_checkpoint_requires_a_next_action(self):
        conn = self.connect()
        with self.assertRaises(checkpoint.CheckpointError):
            checkpoint.record(conn, self.cfg, "   ")


class ReturnViewTest(PaseTest):
    def checkpoint(self, conn, action, project, now_ts=None, **kwargs):
        path = self.tmp / project
        path.mkdir(exist_ok=True)
        return checkpoint.record(
            conn, self.cfg, action, project_path=str(path),
            now_ts=now_ts, **kwargs,
        )["id"]

    def test_default_view_is_capped_and_ordered_by_checkpoint(self):
        conn = self.connect()
        ids = []
        for index in range(7):
            ids.append(self.checkpoint(
                conn, f"step {index}", f"p{index}", now_ts=100 + index
            ))
        views = inbox.list_views(conn, self.cfg)
        self.assertEqual(len(views), 7)
        self.assertEqual([v["item"]["id"] for v in views[:5]], list(reversed(ids[2:])))
        text = inbox.render_inbox(conn, self.cfg)
        self.assertIn("2 more items", text)
        self.assertIn("pase --all", text)
        payload = inbox.views_json(conn, self.cfg)
        self.assertEqual(payload["count"], 5)
        self.assertEqual(payload["total"], 7)

    def test_empty_state_is_explicit_and_never_uses_sessions(self):
        conn = self.connect()
        text = inbox.render_inbox(conn, self.cfg)
        self.assertEqual(text, inbox.RETURN_EMPTY)
        self.assertIn("No checkpoints yet", text)
        self.assertNotIn("Nothing needs attention", text)

    def test_legacy_items_are_hidden_until_all(self):
        conn = self.connect()
        item = db.create_work_item(conn, why_goal="legacy goal")
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES ('claude:old', 'claude', 'old', ?, 'test', '/tmp/old', "
            "'old', 'awaiting', 1, ?, ?, 0, 0, ?, ?)",
            (item, now, now, now, now),
        )
        from pase import analysis
        from pase.models import SnapshotData

        analysis.insert_snapshot(
            conn, item, "claude:old",
            SnapshotData(why_goal="legacy goal", next_action="old next",
                         classification="incomplete", source="deterministic"),
        )
        conn.commit()
        self.assertEqual(inbox.list_views(conn, self.cfg), [])
        all_views = inbox.list_views(conn, self.cfg, show_all=True)
        self.assertEqual(len(all_views), 1)
        self.assertTrue(all_views[0]["legacy"])
        text = inbox.render_inbox(conn, self.cfg, show_all=True)
        self.assertIn("[legacy]", text)

    def test_checkpoint_item_without_sessions_still_renders(self):
        conn = self.connect()
        item = self.checkpoint(conn, "next", "solo", why="no sessions")
        view = inbox.list_views(conn, self.cfg)[0]
        self.assertEqual(view["sessions"], [])
        self.assertEqual(view["glyph"], "●")
        self.assertIn("checkpoint only", inbox.render_show(conn, item, self.cfg))
        self.assertIn("checkpoint only", inbox.render_resume(conn, item, self.cfg))

    def test_all_shows_working_items_and_legacy(self):
        conn = self.connect()
        item = db.create_work_item(
            conn, origin="session", cwd=str(self.tmp), project="busy"
        )
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, confirmed, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES ('claude:busy', 'claude', 'busy', ?, 'test', ?, 'busy', "
            "'working', 1, ?, ?, 0, 0, ?, ?)",
            (item, str(self.tmp / "busy"), now, now, now, now),
        )
        conn.commit()
        self.assertEqual(inbox.list_views(conn, self.cfg), [])
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg, show_all=True)]
        self.assertEqual(ids, [item])

    def test_stale_blocked_unclear_badges_and_glyphs(self):
        conn = self.connect()
        now = int(time.time())
        stale = self.checkpoint(
            conn, "old step", "stale", now_ts=now - 4 * 86400
        )
        blocked = self.checkpoint(conn, "decide", "blocked", blocked=True)
        unclear = self.checkpoint(conn, "guess", "unclear", now_ts=now - 1000)
        text = inbox.render_inbox(conn, self.cfg)
        self.assertIn("[stale]", text)
        self.assertIn("[blocked]", text)
        self.assertIn("[unclear]", text)
        views = {v["item"]["id"]: v for v in inbox.list_views(conn, self.cfg)}
        self.assertEqual(views[stale]["glyph"], "○")
        self.assertEqual(views[blocked]["glyph"], "!")
        self.assertEqual(views[unclear]["glyph"], "●")

    def test_dirty_breaks_ties_before_activity(self):
        conn = self.connect()
        clean = self.checkpoint(conn, "clean", "clean", now_ts=500)
        dirty = self.checkpoint(conn, "dirty", "dirty", now_ts=500)
        conn.execute(
            "UPDATE snapshots SET git_json=? WHERE work_item_id=?",
            (json.dumps({"dirty": True, "available": True, "branch": "main"}),
             dirty),
        )
        conn.commit()
        ids = [v["item"]["id"] for v in inbox.list_views(conn, self.cfg)]
        self.assertEqual(ids, [dirty, clean])


class CliReturnTest(PaseTest):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, "--no-sync"])
        return code, out.getvalue(), err.getvalue()

    def test_checkpoint_prints_id_next_and_resume(self):
        code, out, err = self.run_cli(
            "checkpoint", "arreglar el mock", "--why", "correr tests",
            "--project", str(self.tmp),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("next: arreglar el mock", out)
        self.assertIn("pase resume w_", out)

    def test_default_all_and_json_views(self):
        conn = self.connect()
        checkpoint.record(
            conn, self.cfg, "visible", why="visible why",
            project_path=str(self.tmp),
        )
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
        from pase.models import SnapshotData

        analysis.insert_snapshot(
            conn, legacy, "claude:hid",
            SnapshotData(why_goal="hidden legacy", next_action="legacy next",
                         classification="incomplete", source="deterministic"),
        )
        conn.commit()

        code, out, _ = self.run_cli("returns")
        self.assertEqual(code, 0)
        self.assertIn("visible why", out)
        self.assertNotIn("hidden legacy", out)

        code, out, _ = self.run_cli("returns", "--all")
        self.assertEqual(code, 0)
        self.assertIn("hidden legacy", out)
        self.assertIn("[legacy]", out)

        code, out, _ = self.run_cli("returns", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["next_action"], "visible")
        self.assertIn("resume", payload["items"][0])

        code, out, _ = self.run_cli("returns", "--all", "--json")
        payload = json.loads(out)
        self.assertEqual(payload["count"], 2)
        self.assertTrue(any(item["legacy"] for item in payload["items"]))

    def test_sync_is_deterministic_and_analyze_is_opt_in(self):
        report = {
            "discovered": 1, "new": 1, "new_items": 0, "events": 2,
            "queued": 0, "detached": 0, "analysis": {}, "errors": [],
        }
        with mock.patch("pase.cli.sync.run", return_value=report) as run:
            code, _, _ = self.run_cli("sync")
        self.assertEqual(code, 0)
        self.assertFalse(run.call_args.kwargs.get("analyze"))

        with mock.patch("pase.cli.sync.run", return_value=report) as run:
            code, _, _ = self.run_cli("sync", "--analyze")
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs.get("analyze"))


class SyncDefaultTest(PaseTest):
    def test_sync_ingests_but_creates_no_items_and_calls_no_llm(self):
        ds = self.claude_session(status="awaiting")
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("sync called the LLM")):
            report = sync.run(
                self.cfg, discover=lambda: [ds], log=lambda *_: None
            )
        self.assertGreater(report["events"], 0)
        self.assertEqual(report["new_items"], 0)
        self.assertEqual(report["queued"], 0)
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM analysis_queue").fetchone()[0], 0)
        row = conn.execute("SELECT * FROM sessions WHERE key=?", (ds.key,)).fetchone()
        self.assertIsNone(row["work_item_id"])
        self.assertGreater(
            conn.execute("SELECT COUNT(*) FROM events WHERE session_key=?",
                         (ds.key,)).fetchone()[0], 0
        )

    def test_awaiting_session_without_checkpoint_never_appears(self):
        ds = self.claude_session(status="awaiting")
        sync.run(self.cfg, discover=lambda: [ds], log=lambda *_: None)
        conn = self.connect()
        self.assertEqual(inbox.list_views(conn, self.cfg), [])
        self.assertEqual(inbox.render_inbox(conn, self.cfg), inbox.RETURN_EMPTY)
        self.assertEqual(inbox.views_json(conn, self.cfg)["count"], 0)

    def test_legacy_config_still_creates_items(self):
        self.legacy_defaults()
        ds = self.claude_session(status="awaiting")
        report = sync.run(
            self.cfg, analyze=False, discover=lambda: [ds], log=lambda *_: None
        )
        self.assertEqual(report["new_items"], 1)
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 1)
        self.assertEqual(len(inbox.list_views(conn, self.cfg)), 1)


class SchemaMigrationTest(PaseTest):
    def test_v1_database_is_migrated_without_losing_items(self):
        import sqlite3

        path = self.tmp / "v1.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '1');
            CREATE TABLE work_items (
                id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'active',
                why_goal TEXT, note TEXT, snoozed_until INTEGER,
                merged_into TEXT, created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            INSERT INTO work_items (id, status, why_goal, created_at, updated_at)
                VALUES ('w_old001', 'active', 'old intent', 1, 1);
            """
        )
        conn.commit()
        conn.close()
        migrated = db.open_db(path)
        try:
            row = migrated.execute(
                "SELECT * FROM work_items WHERE id='w_old001'"
            ).fetchone()
            self.assertEqual(row["origin"], "session")
            self.assertEqual(row["why_goal"], "old intent")
            self.assertEqual(row["blocked"], 0)
            version = migrated.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()["value"]
            self.assertEqual(version, str(db.SCHEMA_VERSION))
        finally:
            migrated.close()
