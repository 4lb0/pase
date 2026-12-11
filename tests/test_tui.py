"""Tests for the sessions-ls-style return-view TUI."""

from __future__ import annotations

import io
import json
import os
import select
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pase import checkpoint, cli, db, inbox, tui
from pase import config as pase_config

from helpers import PaseTest

REPO = Path(__file__).resolve().parents[1]

try:  # pty is POSIX-only; the smoke test skips cleanly when unavailable.
    import fcntl
    import pty
    import struct
    import termios as _termios
except ImportError:  # pragma: no cover - not reached on macOS/Linux
    fcntl = pty = struct = _termios = None


def make_view(
    item_id: str = "w_ab12cd",
    project: str = "pase",
    why: str = "Fix the login bug",
    next_action: str = "run pytest -q",
    done: str = "",
    remaining: str = "",
    classification: str = "incomplete",
    unclear: bool = False,
    blocked: bool = False,
    legacy: bool = False,
    stale: bool = False,
    dirty: bool = False,
    age: str = "5m",
    checkpoint_at: int | None = 1_700_000_000,
    last_activity: float | None = None,
    statuses: tuple[str, ...] = ("awaiting",),
    sessions: list | None = None,
    git: dict | None = None,
) -> dict:
    if legacy:
        checkpoint_at = None
    if blocked:
        glyph, kind = "!", "blocked"
    elif legacy:
        glyph, kind = "?", "legacy"
    elif stale:
        glyph, kind = "○", "stale"
    else:
        glyph, kind = "●", "active"
    badges = []
    if blocked:
        badges.append("[blocked]")
    if unclear:
        badges.append("[unclear]")
    if legacy:
        badges.append("[legacy]")
    if stale:
        badges.append("[stale]")
    return {
        "item": {"id": item_id, "status": "active"},
        "project": project,
        "cwd": "/tmp/" + project,
        "why": why,
        "next_action": next_action,
        "done": done,
        "decisions": "",
        "remaining": remaining,
        "classification": classification,
        "unanalyzed": False,
        "unclear": unclear,
        "blocked": blocked,
        "legacy": legacy,
        "stale": stale,
        "dirty": dirty,
        "glyph": glyph,
        "glyph_kind": kind,
        "badges": badges,
        "age": age,
        "checkpoint_at": checkpoint_at,
        "last_activity": (
            last_activity if last_activity is not None else time.time() - 300
        ),
        "statuses": list(statuses),
        "sessions": sessions if sessions is not None else [],
        "git": git if git is not None else {
            "available": True, "branch": "main", "dirty": dirty,
            "status_short": " M app.py" if dirty else "", "ahead": 0,
            "behind": 0, "reason": "",
        },
    }


class TextTest(unittest.TestCase):
    def test_cell_width_counts_wide_cjk_and_ignores_combining(self):
        self.assertEqual(tui.cell_width("abc"), 3)
        self.assertEqual(tui.cell_width("漢字"), 4)
        self.assertEqual(tui.cell_width("e\u0301"), 1)
        self.assertEqual(tui.cell_width("é"), 1)
        self.assertEqual(tui.cell_width("→"), 1)

    def test_truncate_never_splits_a_wide_glyph(self):
        self.assertEqual(tui.truncate("漢字漢", 10), "漢字漢")
        clipped = tui.truncate("漢字漢", 4)
        self.assertLessEqual(tui.cell_width(clipped), 4)
        self.assertTrue(clipped.endswith("…"))
        self.assertEqual(tui.truncate("abcdef", 0), "")
        self.assertEqual(tui.truncate("abcdef", 1), "…")

    def test_truncate_left_keeps_the_tail(self):
        self.assertEqual(tui.truncate_left("abcdef", 3), "…ef")
        self.assertLessEqual(tui.cell_width(tui.truncate_left("漢字漢", 4)), 4)

    def test_wrap_text_keeps_wide_glyphs_whole(self):
        lines = tui.wrap_text("漢" * 5, 4)
        self.assertEqual("".join(lines), "漢" * 5)
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertLessEqual(tui.cell_width(line), 4)
        self.assertEqual(tui.wrap_text("a\n\nb", 10), ["a", "", "b"])

    def test_fold_text_is_accent_and_case_insensitive(self):
        self.assertIn("sincronizacion", tui.fold_text("Sincronización"))
        self.assertEqual(tui.fold_text("MAYÚSCULAS"), "mayusculas")

    def test_color_is_disabled_by_no_color_and_dumb_terms(self):
        cfg = mock.Mock(color=True)
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            self.assertFalse(tui.color_enabled(cfg))
        with mock.patch.dict(os.environ, {"TERM": "dumb"}, clear=True), \
                mock.patch("pase.tui.sys.stdout.isatty", return_value=True):
            self.assertFalse(tui.color_enabled(cfg))
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color"},
                             clear=True), \
                mock.patch("pase.tui.sys.stdout.isatty", return_value=True):
            self.assertTrue(tui.color_enabled(cfg))


class FilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.views = [
            make_view(
                "w_aaa111", project="pase", why="Sincronización de datos",
                next_action="correr tests", classification="incomplete",
                statuses=("awaiting",),
            ),
            make_view(
                "w_bbb222", project="otro", why="Otra cosa",
                next_action="leer docs", classification="exploratory",
                statuses=("working",),
            ),
        ]

    def ids(self, query: str) -> list[str]:
        return [view["item"]["id"] for view in tui.filter_views(self.views, query)]

    def test_accent_and_case_insensitive(self):
        self.assertEqual(self.ids("SINCRONIZACION"), ["w_aaa111"])
        self.assertEqual(self.ids("sincronización"), ["w_aaa111"])

    def test_terms_are_anded_across_fields(self):
        self.assertEqual(self.ids("pase tests"), ["w_aaa111"])
        self.assertEqual(self.ids("incomplete awaiting"), ["w_aaa111"])
        self.assertEqual(self.ids("pase nope"), [])
        self.assertEqual(self.ids("w_bbb222 docs"), ["w_bbb222"])
        self.assertEqual(self.ids("awaiting working"), [])

    def test_match_on_id_project_why_next_classification_status(self):
        for query in ("w_aaa111", "pase", "sincronizacion", "tests",
                      "incomplete", "awaiting"):
            self.assertEqual(self.ids(query), ["w_aaa111"], query)

    def test_empty_query_matches_everything(self):
        self.assertEqual(self.ids(""), ["w_aaa111", "w_bbb222"])
        self.assertEqual(self.ids("   "), ["w_aaa111", "w_bbb222"])


class KeysTest(unittest.TestCase):
    def test_arrow_sequences(self):
        self.assertEqual(tui.parse_keys("\x1b[A"), ["up"])
        self.assertEqual(tui.parse_keys("\x1b[B"), ["down"])
        self.assertEqual(tui.parse_keys("\x1bOA"), ["up"])
        self.assertEqual(tui.parse_keys("\x1bOB"), ["down"])
        self.assertEqual(tui.parse_keys("\x1b[5~"), ["pgup"])
        self.assertEqual(tui.parse_keys("\x1b[6~"), ["pgdown"])
        self.assertEqual(tui.parse_keys("\x1b[H"), ["home"])
        self.assertEqual(tui.parse_keys("\x1b[F"), ["end"])
        self.assertEqual(tui.parse_keys("\x1b[1~"), ["home"])
        self.assertEqual(tui.parse_keys("\x1b[4~"), ["end"])

    def test_plain_keys(self):
        self.assertEqual(tui.parse_keys("\r"), ["enter"])
        self.assertEqual(tui.parse_keys("\n"), ["enter"])
        self.assertEqual(tui.parse_keys("\x03"), ["quit"])
        self.assertEqual(tui.parse_keys("\x7f"), ["backspace"])
        self.assertEqual(tui.parse_keys("\x15"), ["clear"])
        self.assertEqual(tui.parse_keys("q"), ["q"])
        self.assertEqual(tui.parse_keys("S"), ["S"])

    def test_lone_escape_and_multiple_keys(self):
        self.assertEqual(tui.parse_keys("\x1b"), ["esc"])
        self.assertEqual(
            tui.parse_keys("\x1b[Bj\x1b[A"), ["down", "j", "up"]
        )

    def test_unknown_escape_sequences_are_not_stray_escapes(self):
        self.assertEqual(tui.parse_keys("\x1b[Z"), ["unknown"])
        self.assertEqual(tui.parse_keys("\x1b[200~"), ["unknown"])
        self.assertEqual(tui.parse_keys("\x1bOP"), ["unknown"])


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.views = [
            make_view("w_aaa111", project="uno"),
            make_view("w_bbb222", project="dos"),
            make_view("w_ccc333", project="tres"),
        ]
        self.state = tui.TuiState()
        self.state.set_views(self.views)

    def test_movement_clamps_instead_of_wrapping(self):
        self.assertEqual(self.state.cursor, 0)
        self.state.move(-1)
        self.assertEqual(self.state.cursor, 0)
        self.state.bottom()
        self.assertEqual(self.state.cursor, 2)
        self.state.move(50)
        self.assertEqual(self.state.cursor, 2)
        self.state.top()
        self.assertEqual(self.state.cursor, 0)
        self.state.move(1)
        self.assertEqual(self.state.selected_id(), "w_bbb222")

    def test_digit_jump_and_out_of_range_noop(self):
        self.state.jump(2)
        self.assertEqual(self.state.selected_id(), "w_ccc333")
        self.state.jump(9)
        self.assertEqual(self.state.selected_id(), "w_ccc333")
        self.state.jump(-1)
        self.assertEqual(self.state.selected_id(), "w_ccc333")

    def test_filter_preserves_selection_by_id(self):
        self.state.jump(1)  # w_bbb222
        self.state.set_query("dos")
        self.assertEqual(self.state.selected_id(), "w_bbb222")
        self.assertEqual(len(self.state.views), 1)
        self.state.set_query("")
        self.assertEqual(self.state.selected_id(), "w_bbb222")
        self.assertEqual(self.state.cursor, 1)

    def test_filter_without_match_clamps_cursor(self):
        self.state.jump(2)
        self.state.set_query("no-such-item")
        self.assertEqual(self.state.views, [])
        self.assertEqual(self.state.cursor, 0)
        self.assertIsNone(self.state.selected_view())

    def test_refresh_set_views_keeps_id_then_clamps(self):
        self.state.jump(1)  # w_bbb222
        self.state.set_views(self.views + [make_view("w_ddd444")])
        self.assertEqual(self.state.selected_id(), "w_bbb222")
        self.assertEqual(self.state.cursor, 1)
        self.state.set_views([self.views[0], self.views[2]])
        self.assertEqual(self.state.selected_id(), "w_ccc333")

    def test_cancel_filter_restores_previous_query_and_selection(self):
        self.state.jump(1)
        self.state.start_filter()
        self.state.set_query("dos")
        self.state.cancel_filter()
        self.assertEqual(self.state.query, "")
        self.assertEqual(self.state.selected_id(), "w_bbb222")
        self.assertFalse(self.state.editing_filter)

    def test_q_is_typed_into_a_filter_but_ctrl_c_still_quits(self):
        app = tui.PaseTui(None, mock.Mock(color=False))
        app.tab = "returns"
        app.state.start_filter()
        app.handle("q")
        self.assertEqual(app.state.query, "q")
        self.assertTrue(app.running)
        app.handle("quit")
        self.assertFalse(app.running)

    def test_enter_resumes_and_r_opens_detail(self):
        app = tui.PaseTui(None, mock.Mock(color=False))
        app.tab = "returns"
        app.state.set_views([make_view()])
        with mock.patch("pase.tui.inbox.render_resume", return_value="R"), \
                mock.patch("pase.tui.inbox.render_show", return_value="D"):
            app.handle("enter")
            self.assertEqual(app.state.mode, "resume")
            app.handle("esc")
            self.assertEqual(app.state.mode, "list")
            app.handle("r")
            self.assertEqual(app.state.mode, "detail")

    def test_toggle_all_flips_the_view(self):
        self.state.toggle_all()
        self.assertTrue(self.state.show_all)
        self.state.toggle_all()
        self.assertFalse(self.state.show_all)

    def test_preview_is_cached_until_cleared(self):
        view = self.views[0]
        self.state.preview(view, 80, False, 8)
        key = ("w_aaa111", 80)
        self.assertIn(key, self.state.preview_cache)
        self.state.clear_cache()
        self.assertNotIn(key, self.state.preview_cache)

    def test_refresh_failure_is_a_status_message(self):
        state = self.state
        with mock.patch("pase.tui.inbox.list_views",
                        side_effect=RuntimeError("db gone")):
            self.assertFalse(state.refresh(None, mock.Mock(max_rows=5)))
        self.assertIn("refresh failed", state.message)
        self.assertIn("db gone", state.message)

    def test_exception_still_restores_the_terminal(self):
        app = tui.PaseTui(None, mock.Mock(color=False))
        app.terminal = mock.Mock()
        with mock.patch.object(app.state, "refresh"), \
                mock.patch.object(app, "draw",
                                  side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                app.run()
        app.terminal.enter.assert_called_once()
        app.terminal.leave.assert_called_once()


class RowTest(unittest.TestCase):
    def test_one_line_fits_and_shows_the_visual_language(self):
        view = make_view(
            why="Fix the login bug " + "漢" * 80,
            project="project-with-a-long-name",
            blocked=True,
        )
        line = tui.render_row(view, 100, index=0)
        self.assertLessEqual(tui.cell_width(line), 99)
        self.assertTrue(line.startswith(" 1 "))
        self.assertIn("w_ab12cd", line)
        self.assertIn("!", line)
        self.assertIn("[blocked]", line)
        self.assertIn("5m", line)
        self.assertIn("Fix the login bug", line)

    def test_narrow_width_drops_badges_age_then_keeps_why(self):
        view = make_view(why="Keep this goal", project="pase", blocked=True)
        narrow = tui.render_row(view, 40)
        self.assertNotIn("[blocked]", narrow)
        self.assertNotIn("5m", narrow)
        self.assertIn("Keep this goal", narrow)
        self.assertLessEqual(tui.cell_width(narrow), 39)

        medium = tui.render_row(view, 60)  # age, still no badges
        self.assertIn("5m", medium)
        self.assertNotIn("[blocked]", medium)

        wide = tui.render_row(view, 80)  # badges return
        self.assertIn("[blocked]", wide)

    def test_selection_marker_and_no_ansi_without_color(self):
        view = make_view()
        selected = tui.render_row(view, 80, selected=True, color=False, index=0)
        unselected = tui.render_row(view, 80, selected=False, color=False, index=1)
        self.assertTrue(selected.startswith(" 1 >"))
        self.assertTrue(unselected.startswith(" 2  "))
        self.assertNotIn("\x1b", selected + unselected)

    def test_color_selection_is_width_safe(self):
        line = tui.render_row(make_view(), 80, selected=True, color=True)
        self.assertIn(tui.REVERSE, line)
        self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 79)

    def test_badge_set_and_glyphs(self):
        cases = [
            (make_view(blocked=True), "!", "[blocked]"),
            (make_view(unclear=True), "●", "[unclear]"),
            (make_view(legacy=True), "?", "[legacy]"),
            (make_view(stale=True), "○", "[stale]"),
        ]
        for view, glyph, badge in cases:
            line = tui.render_row(view, 100, index=0)
            self.assertIn(glyph, line)
            self.assertIn(badge, line)

    def test_preview_contains_the_return_fields(self):
        view = make_view(
            why="correr los tests", done="vitest instalado",
            remaining="mock roto", next_action="arreglar el mock",
            sessions=[{"key": "claude:abc", "status": "awaiting",
                       "tmux_target": "dev:1.0"}],
        )
        text = "\n".join(tui.render_preview(view, 100))
        for expected in ("why", "correr los tests", "done", "vitest instalado",
                         "git", "main", "remain", "mock roto", "next",
                         "arreglar el mock", "claude:abc", "pase resume"):
            self.assertIn(expected, text)


class DrawTest(unittest.TestCase):
    def _app(self, views=None, width=100, height=24) -> tui.PaseTui:
        app = tui.PaseTui(None, mock.Mock(color=False, max_rows=5))
        app.tab = "returns"  # this class covers the checkpoint return tab
        app.terminal = mock.Mock()
        app.state.set_views(views or [])
        self._size = (width, height)
        return app

    def _draw(self, app) -> list[str]:
        with mock.patch("pase.tui.terminal_size", return_value=self._size):
            app.draw()
        text = app.terminal.write.call_args.args[0]
        return text.replace("\x1b[H", "").split("\r\n")

    def test_header_preview_and_footer(self):
        app = self._app([make_view(why="Fix the login bug", dirty=True)])
        lines = self._draw(app)
        text = "".join(lines)
        self.assertIn("pase", text)
        self.assertIn("1 item", text)
        self.assertIn("1 dirty", text)
        self.assertIn("updated", text)
        self.assertIn("Fix the login bug", text)
        self.assertIn("pase resume", text)
        self.assertIn("? shortcuts", lines[-1])
        for line in lines:
            self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 99)

    def test_footer_shows_summarized_counts_and_tokens(self):
        from pase import analysis

        analysis.USAGE.reset()
        analysis.USAGE.add(900, 350)
        try:
            app = self._app()
            app.tab = "live"
            app.live.set_views([
                {"key": "claude:done", "status": "awaiting", "badges": []},
                {"key": "claude:todo", "status": "working",
                 "badges": ["[unsummarized]"]},
                {"key": "claude:blocked", "status": "question", "badges": []},
            ])
            footer = self._draw(app)[-1]
            self.assertIn("[1/2]", footer)  # blocked sessions are not queued
            self.assertIn("1.2k tok", footer)
            self.assertIn("? shortcuts", footer)
        finally:
            analysis.USAGE.reset()

    def test_footer_shows_the_session_being_analyzed(self):
        app = self._app()
        app.tab = "live"
        app.worker = mock.Mock()
        app.worker.snapshot.return_value = {
            "state": "running", "done": 1, "total": 2,
            "current": "claude:one", "current_project": "pase",
            "current_title": "Login", "error": "", "written": 0,
        }
        footer = self._draw(app)[-1]
        self.assertIn("analyzing pase · Login", footer)

    def test_narrow_footer_keeps_the_help_key(self):
        app = self._app(width=42, height=20)
        footer = self._draw(app)[-1]
        self.assertIn("?", footer)
        self.assertLessEqual(tui.cell_width(tui.strip_ansi(footer)), 41)

    def test_empty_state_never_falls_back_to_sessions(self):
        app = self._app()
        text = "".join(self._draw(app))
        self.assertIn("No checkpoints yet", text)
        self.assertNotIn("Nothing needs attention", text)

    def test_too_small_terminal_shows_a_message_and_stays_in_bounds(self):
        app = self._app([make_view()], width=30, height=20)
        lines = self._draw(app)
        self.assertTrue(any("terminal too small" in line for line in lines))
        for line in lines:
            self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 29)

    def test_colored_frame_is_still_width_safe(self):
        app = self._app([make_view(blocked=True)])
        app.color = True
        lines = self._draw(app)
        text = app.terminal.write.call_args.args[0]
        self.assertIn("\x1b[1m", text)   # bold title
        self.assertIn(tui.REVERSE, text)  # selected row
        for line in lines:
            self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 99)

    def test_narrow_terminal_drops_badges_and_preview(self):
        app = self._app([make_view(why="Fix the login bug", blocked=True)],
                        width=50, height=20)
        lines = self._draw(app)
        text = "".join(lines)
        self.assertNotIn("[blocked]", text)
        self.assertNotIn("pase resume", text)
        self.assertIn("Fix the login bug", text)
        for line in lines:
            self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 49)

    def test_help_overlay_is_drawn(self):
        app = self._app([make_view()])
        app.state.mode = "help"
        text = "".join(self._draw(app))
        self.assertIn("keys", text)
        self.assertIn("copy the continuation prompt", text)


class IntegrationTest(PaseTest):
    def _checkpoint(self, conn, next_action="run the tests", why="goal for the tui",
                    now_ts=None, blocked=False, project_path=None):
        return checkpoint.record(
            conn, self.cfg, next_action, why=why, blocked=blocked,
            project_path=project_path or str(self.tmp), now_ts=now_ts,
        )["id"]

    def _legacy_item(self, conn, key="claude:legacy"):
        item = db.create_work_item(conn)
        kind, session_id = key.split(":", 1)
        now = int(time.time())
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, status, tmux_target, confirmed, last_activity, "
            "last_seen, detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'test', ?, 'proj', 'awaiting', 'dev:1.0', 1, "
            "?, ?, 0, 1, ?, ?)",
            (key, kind, session_id, item, str(self.tmp), now, now, now, now),
        )
        conn.commit()
        return item

    def test_detail_and_resume_render_from_temp_db(self):
        conn = self.connect()
        item = self._checkpoint(conn, why="goal for the tui")
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        self.assertEqual(state.views[0]["item"]["id"], item)

        state.open_detail(conn, self.cfg)
        detail = state.current_document(conn, self.cfg)
        self.assertIn("Why & Goal", detail)
        self.assertIn("goal for the tui", detail)
        self.assertIn("Git", detail)

        state.open_resume(conn, self.cfg)
        self.assertEqual(state.mode, "resume")
        resume = state.current_document(conn, self.cfg)
        self.assertIn("Continuation prompt", resume)
        self.assertIn("next action", resume.lower())

        state.back_to_list()
        self.assertEqual(state.mode, "list")
        self.assertEqual(state.scroll, 0)

    def test_live_git_runs_once_until_cache_is_cleared(self):
        conn = self.connect()
        self._checkpoint(conn)
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        with mock.patch("pase.tui.inbox.render_show",
                        wraps=inbox.render_show) as render:
            state.open_detail(conn, self.cfg)
            first = state.current_document(conn, self.cfg)
            second = state.current_document(conn, self.cfg)
            self.assertEqual(first, second)
            self.assertEqual(render.call_count, 1)
            self.assertTrue(render.call_args.kwargs.get("live_git"))
            state.clear_cache()
            state.current_document(conn, self.cfg)
            self.assertEqual(render.call_count, 2)

    def test_broken_render_is_reported_and_tui_keeps_going(self):
        conn = self.connect()
        self._checkpoint(conn)
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        with mock.patch("pase.tui.inbox.render_show",
                        side_effect=RuntimeError("boom")):
            state.open_detail(conn, self.cfg)
            text = state.current_document(conn, self.cfg)
        self.assertIn("render failed", text)
        self.assertIn("boom", text)
        self.assertIn("render failed", state.message)
        state.back_to_list()
        self.assertEqual(state.mode, "list")

    def test_copy_uses_the_continuation_prompt(self):
        conn = self.connect()
        self._checkpoint(conn, why="goal for the tui")
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        with mock.patch("pase.tui.inbox.copy_text",
                        return_value=(True, "copied with fake")) as copy:
            self.assertTrue(state.copy_selected())
        self.assertIn("copied", state.message)
        prompt = copy.call_args.args[0]
        self.assertIn("Continue from the next action", prompt)
        self.assertIn("goal for the tui", prompt)

    def test_copy_without_selection_is_a_status_message(self):
        state = tui.TuiState()
        self.assertFalse(state.copy_selected())
        self.assertIn("nothing to copy", state.message)

    def test_sync_from_the_tui_is_deterministic_and_refreshes(self):
        conn = self.connect()
        self._checkpoint(conn)
        app = tui.PaseTui(conn, self.cfg)
        app.state.refresh(conn, self.cfg)
        report = {
            "discovered": 1, "new": 0, "events": 2, "queued": 0,
            "new_items": 0, "analysis": {}, "errors": [],
        }
        with mock.patch.object(app, "draw"), \
                mock.patch("pase.tui.sync.run", return_value=report) as run:
            app.handle("S")
        run.assert_called_once()
        self.assertFalse(run.call_args.kwargs.get("analyze"))
        self.assertIn("sync:", app.state.message)
        self.assertIn("1 live", app.state.message)

    def test_sync_lock_is_reported_not_raised(self):
        conn = self.connect()
        app = tui.PaseTui(conn, self.cfg)
        with mock.patch.object(app, "draw"), \
                mock.patch("pase.tui.sync.run",
                           side_effect=tui.sync.LockHeld("already running")):
            app.handle("S")
        self.assertIn("sync skipped", app.state.message)
        self.assertIn("already running", app.state.message)

    def test_all_toggle_shows_legacy_items(self):
        conn = self.connect()
        checkpoint_id = self._checkpoint(conn)
        legacy_id = self._legacy_item(conn)
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        self.assertEqual([v["item"]["id"] for v in state.views], [checkpoint_id])
        state.toggle_all()
        state.refresh(conn, self.cfg)
        ids = [v["item"]["id"] for v in state.views]
        self.assertIn(checkpoint_id, ids)
        self.assertIn(legacy_id, ids)

    def test_default_view_is_capped_at_five(self):
        conn = self.connect()
        for i in range(7):
            path = self.tmp / f"proj{i}"
            path.mkdir()
            self._checkpoint(
                conn, next_action=f"step {i}", now_ts=1000 + i,
                project_path=str(path),
            )
        state = tui.TuiState()
        state.refresh(conn, self.cfg)
        self.assertEqual(len(state.views), 5)


class CliTest(PaseTest):
    def test_tui_is_in_the_parser(self):
        args = cli.build_parser().parse_args(["tui"])
        self.assertEqual(args.command, "tui")
        self.assertIn("tui", cli.build_parser().format_help())

    def test_tui_help_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "pase", "tui", "--help"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("Interactive", proc.stdout)

    def test_non_tty_exits_two_with_a_clear_message(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.tui.is_interactive", return_value=False):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["tui"])
        self.assertEqual(code, 2)
        self.assertIn("interactive terminal", err.getvalue())
        self.assertIn("pase: ", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_tui_skips_the_opportunistic_sync(self):
        with mock.patch("pase.cli._auto_sync",
                        side_effect=AssertionError("sync ran")), \
                mock.patch("pase.tui.is_interactive", return_value=True), \
                mock.patch("pase.tui.run", return_value=0) as run:
            code = cli.main(["tui"])
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertIsNotNone(run.call_args.args[1])  # a live connection

    def test_run_directly_without_a_tty_returns_two(self):
        err = io.StringIO()
        with mock.patch("pase.tui.is_interactive", return_value=False):
            with redirect_stderr(err):
                code = tui.run(self.cfg)
        self.assertEqual(code, 2)
        self.assertIn("interactive terminal", err.getvalue())


@unittest.skipUnless(pty is not None, "pty is unavailable on this platform")
class PtySmokeTest(PaseTest):
    """End-to-end smoke: alt screen in, list + preview, keys, alt screen out."""

    def _read_until(self, master, proc, marker: bytes, deadline: float) -> bytes:
        data = b""
        while marker not in data and time.time() < deadline:
            try:
                ready, _, _ = select.select([master], [], [], 0.1)
            except OSError:
                break
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        return data

    def _seed(self, path: Path) -> None:
        cfg = pase_config.load_config()
        conn = db.open_db(path)
        try:
            item = checkpoint.record(
                conn, cfg, "arreglar el mock de auth",
                why="correr los tests del front",
                done="vitest instalado", remaining="mock roto",
                project_path=str(self.tmp), now_ts=1_700_000_000,
            )["id"]
            now = int(time.time())
            conn.execute(
                "INSERT INTO sessions (key, kind, session_id, work_item_id, "
                "name, cwd, project, tmux_target, tmux_pane, status, confirmed, "
                "transcript_kind, transcript_path, last_activity, last_seen, "
                "detached, analyzed_upto, created_at, updated_at) "
                "VALUES ('claude:pty-live', 'claude', 'pty-live', ?, "
                "'pty live', ?, 'pty', 'dev:1.0', '%1', 'awaiting', 1, "
                "'jsonl', ?, ?, ?, 0, 0, ?, ?)",
                (item, str(self.tmp), str(self.tmp / "pty.jsonl"),
                 now, now, now, now),
            )
            events = [
                ("u1", "user", "correr los tests del front"),
                ("a1", "assistant", "Mock de auth arreglado y tests verdes."),
                ("t1", "tool", "Bash: pytest -q"),
            ]
            for event_id, kind, text in events:
                conn.execute(
                    "INSERT INTO events (session_key, event_id, ts, kind, role, "
                    "text, tool, created_at) VALUES "
                    "('claude:pty-live', ?, ?, ?, ?, ?, NULL, ?)",
                    (event_id, now, kind, kind, text, now),
                )
            conn.commit()
        finally:
            conn.close()

    def _spawn(self):
        try:
            master, slave = pty.openpty()
        except (OSError, AttributeError):
            self.skipTest("could not allocate a pty")
        try:
            fcntl.ioctl(
                slave, _termios.TIOCSWINSZ,
                struct.pack("HHHH", 24, 100, 0, 0),
            )
        except (OSError, AttributeError):
            os.close(master)
            os.close(slave)
            self.skipTest("could not set the pty window size")
        fake_ls = self.tmp / "pty-sessions-ls"
        payload = [{
            "kind": "claude",
            "session_id": "pty-live",
            "status": "awaiting",
            "name": "pty live",
            "cwd": str(self.tmp),
            "last_activity": int(time.time()),
            "tmux": {"pane": "%1", "target": "dev:1.0"},
            "transcript": {"kind": "jsonl",
                           "path": str(self.tmp / "pty.jsonl")},
        }]
        fake_ls.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps(%r))\n"
            % payload
        )
        fake_ls.chmod(0o755)
        env = dict(os.environ)
        env.update({
            "PASE_DB": str(self.tmp / "pty-state.db"),
            "PASE_CONFIG": str(self.tmp / "missing.toml"),
            "PASE_SESSIONS_LS": str(fake_ls),
            "PASE_NO_LLM": "1",
            "NO_COLOR": "1",
            "TERM": "xterm-256color",
        })
        # Seed the same DB the child will open.
        self._seed(self.tmp / "pty-state.db")
        proc = subprocess.Popen(
            [sys.executable, "-m", "pase", "tui"],
            cwd=REPO, stdin=slave, stdout=slave, stderr=slave,
            env=env, start_new_session=True,
        )
        os.close(slave)
        return master, proc

    def _run_and_read(self, keys: bytes,
                      ready_marker: bytes = b"pase resume") -> tuple[int, str]:
        master, proc = self._spawn()
        output = b""
        try:
            output += self._read_until(
                master, proc, b"\x1b[?1049h", time.time() + 10
            )
            output += self._read_until(
                master, proc, ready_marker, time.time() + 10
            )
            os.write(master, keys)
            output += self._read_until(
                master, proc, b"\x1b[?1049l", time.time() + 10
            )
            code = proc.wait(timeout=5)
            output += self._read_until(
                master, proc, b"__never__", time.time() + 0.3
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            os.close(master)
        return code, output.decode("utf-8", "replace")

    def _run_live_then_returns(self) -> tuple[int, str]:
        """Read the live tab, Tab to returns (wait for the redraw), then quit."""
        master, proc = self._spawn()
        output = b""
        try:
            output += self._read_until(
                master, proc, b"\x1b[?1049h", time.time() + 10
            )
            output += self._read_until(master, proc, b"why", time.time() + 10)
            os.write(master, b"\t")
            output += self._read_until(
                master, proc, b"pase resume", time.time() + 10
            )
            os.write(master, b"q")
            output += self._read_until(
                master, proc, b"\x1b[?1049l", time.time() + 10
            )
            code = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            os.close(master)
        return code, output.decode("utf-8", "replace")

    def test_pty_live_preview_toggles_to_returns_and_quits(self):
        code, text = self._run_live_then_returns()
        self.assertEqual(code, 0, text)
        self.assertIn("\x1b[?1049h", text)
        self.assertIn("\x1b[?1049l", text)
        # Live tab first: session row + expansion preview.
        self.assertIn("claude:pty-live", text)
        self.assertIn("correr los tests del front", text)
        self.assertIn("arreglar el mock de auth", text)
        # Tab switches to the checkpoint return view.
        self.assertIn("pase resume", text)
        self.assertNotIn("Traceback", text)

    def test_pty_ctrl_c_restores_the_alt_screen(self):
        code, text = self._run_and_read(b"\x03", ready_marker=b"live")
        self.assertEqual(code, 0, text)
        self.assertIn("\x1b[?1049l", text)
        self.assertNotIn("Traceback", text)


@unittest.skipUnless(pty is not None, "pty is unavailable on this platform")
class PtySummarySmokeTest(PaseTest):
    """PTY smoke: auto summaries, human titles, blocked pin, detail, r, quit."""

    def _read_until(self, master, proc, marker: bytes, deadline: float) -> bytes:
        data = b""
        while marker not in data and time.time() < deadline:
            try:
                ready, _, _ = select.select([master], [], [], 0.1)
            except OSError:
                break
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 8192)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        return data

    def _seed(self, path: Path) -> list[dict]:
        conn = db.open_db(path)
        now = int(time.time())
        sessions = []
        try:
            rows = []
            for index in range(6):
                rows.append((f"claude:s{index}", "awaiting",
                             f"agent {index}", now - index * 10))
            rows.append(("claude:blocked", "approval", "Blocked UI", now))
            for key, status, name, activity in rows:
                kind, sid = key.split(":", 1)
                conn.execute(
                    "INSERT INTO sessions (key, kind, session_id, name, cwd, "
                    "project, tmux_target, tmux_pane, status, confirmed, "
                    "transcript_kind, transcript_path, last_activity, "
                    "last_seen, detached, analyzed_upto, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, 'proj', 'dev:1.0', "
                    "'%1', ?, 1, 'jsonl', ?, ?, ?, 0, 0, ?, ?)",
                    (key, kind, sid, name, str(self.tmp), status,
                     str(self.tmp / f"{sid}.jsonl"), activity, now, now, now),
                )
                marker = "Q" if key == "claude:blocked" else key[-1]
                events = [
                    ("u1", "user", f"SESSION-{marker} build the thing"),
                    ("a1", "assistant",
                     f"SESSION-{marker} is done. All checks pass."),
                    ("t1", "tool", "Bash: pytest -q secret-tool-output"),
                ]
                for event_id, kind2, text in events:
                    conn.execute(
                        "INSERT INTO events (session_key, event_id, ts, kind, "
                        "role, text, tool, created_at) VALUES (?, ?, ?, ?, ?, "
                        "?, NULL, ?)",
                        (key, event_id, now, kind2, kind2, text, now),
                    )
                sessions.append({
                    "kind": kind,
                    "session_id": sid,
                    "status": status,
                    "name": name,
                    "cwd": str(self.tmp),
                    "last_activity": activity,
                    "tmux": {"pane": "%1", "target": "dev:1.0"},
                    "transcript": {
                        "kind": "jsonl",
                        "path": str(self.tmp / f"{sid}.jsonl"),
                    },
                })
            conn.commit()
        finally:
            conn.close()
        return sessions

    def _spawn(self, sessions: list[dict]):
        try:
            master, slave = pty.openpty()
        except (OSError, AttributeError):
            self.skipTest("could not allocate a pty")
        try:
            fcntl.ioctl(
                slave, _termios.TIOCSWINSZ,
                struct.pack("HHHH", 30, 110, 0, 0),
            )
        except (OSError, AttributeError):
            os.close(master)
            os.close(slave)
            self.skipTest("could not set the pty window size")

        log = self.tmp / "backend.log"
        backend = self.tmp / "fake-opencode"
        backend.write_text(
            "#!/usr/bin/env python3\n"
            "import json, re, sys, time\n"
            "prompt = sys.argv[-1]\n"
            "match = re.search(r'SESSION-([A-Za-z0-9]+)', prompt)\n"
            "marker = match.group(1) if match else '?'\n"
            f"open({str(log)!r}, 'a').write(marker + '\\n')\n"
            "time.sleep(0.2)\n"
            "data = {\n"
            "  'title': 'Handoff ' + marker,\n"
            "  'what': 'What ' + marker + '.',\n"
            "  'story': 'Story ' + marker + '. You fixed it. Checks pass.',\n"
            "  'close_verdict': 'keep_open',\n"
            "  'close_reason': 'The final check has not run.',\n"
            "  'next_action': 'Run the final check.',\n"
            "}\n"
            "print(json.dumps({'type': 'text', 'part': "
            "{'type': 'text', 'text': json.dumps(data)}}))\n"
        )
        backend.chmod(0o755)
        config = self.tmp / "config.toml"
        config.write_text(
            "[llm]\n"
            'backend = "opencode"\n'
            f'opencode_bin = "{backend}"\n'
            "prefer_pi = false\n"
            'model = "fake-model"\n'
            "timeout = 10\n"
            "[live]\n"
            "auto_analyze = true\n"
            "summary_batch = 5\n"
        )
        fake_ls = self.tmp / "pty-sessions-ls"
        fake_ls.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps(%r))\n"
            % sessions
        )
        fake_ls.chmod(0o755)
        env = dict(os.environ)
        env.update({
            "PASE_DB": str(self.tmp / "pty-state.db"),
            "PASE_CONFIG": str(config),
            "PASE_SESSIONS_LS": str(fake_ls),
            "NO_COLOR": "1",
            "TERM": "xterm-256color",
        })
        env.pop("PASE_NO_LLM", None)
        self._seed(self.tmp / "pty-state.db")
        proc = subprocess.Popen(
            [sys.executable, "-m", "pase", "tui"],
            cwd=REPO, stdin=slave, stdout=slave, stderr=slave,
            env=env, start_new_session=True,
        )
        os.close(slave)
        return master, proc, log

    def test_auto_summaries_blocked_pin_detail_refresh_and_quit(self):
        master, proc, log = self._spawn(self._payload())
        output = b""
        try:
            output += self._read_until(
                master, proc, b"\x1b[?1049h", time.time() + 10
            )
            output += self._read_until(
                master, proc, b"analyzing", time.time() + 10
            )
            # The five oldest summaries land; human titles replace agent names.
            output += self._read_until(
                master, proc, b"Handoff 1", time.time() + 15
            )
            output += self._read_until(
                master, proc, b"summarized 5/5", time.time() + 15
            )
            text = output.decode("utf-8", "replace")
            self.assertIn("\x1b[?1049h", text)
            self.assertIn("analyzing", text)
            self.assertIn("tok", text)
            self.assertIn("[needs you]", text)
            self.assertIn("Blocked UI", text)
            self.assertIn("Handoff 5", text)
            self.assertIn("[keep]", text)
            # The blocked session was pinned first and never summarized.
            self.assertEqual(
                (self.tmp / "backend.log").read_text().split().count("Q"), 0
            )

            # Open the detail of the unsummarized s0: no tool dump, no git.
            os.write(master, b"j")
            os.write(master, b"\x1b[C")
            output += self._read_until(
                master, proc, b"key: claude:s0", time.time() + 10
            )
            detail = output.decode("utf-8", "replace")
            self.assertIn("What", detail)
            self.assertIn("Close", detail)
            self.assertIn("Next", detail)
            self.assertNotIn("Last events", detail)
            self.assertNotIn("Git", detail)
            self.assertNotIn("secret-tool-output", detail)

            # `r` re-summarizes the selected session (s0 is the sixth).
            before = len((self.tmp / "backend.log").read_text().split())
            os.write(master, b"r")
            output += self._read_until(master, proc, b"Handoff 0", time.time() + 15)
            after = len((self.tmp / "backend.log").read_text().split())
            self.assertGreater(after, before)
            self.assertIn("Handoff 0", output.decode("utf-8", "replace"))

            os.write(master, b"q")
            output += self._read_until(
                master, proc, b"\x1b[?1049l", time.time() + 10
            )
            code = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            os.close(master)
        text = output.decode("utf-8", "replace")
        self.assertEqual(code, 0, text)
        self.assertIn("\x1b[?1049l", text)
        self.assertNotIn("Traceback", text)
        markers = (self.tmp / "backend.log").read_text().split()
        for expected in ("1", "2", "3", "4", "5"):
            self.assertIn(expected, markers)
        self.assertNotIn("Q", markers)

    def _payload(self) -> list[dict]:
        now = int(time.time())
        sessions = []
        for index in range(6):
            sessions.append({
                "kind": "claude", "session_id": f"s{index}",
                "status": "awaiting", "name": f"agent {index}",
                "cwd": str(self.tmp), "last_activity": now - index * 10,
                "tmux": {"pane": "%1", "target": "dev:1.0"},
                "transcript": {"kind": "jsonl",
                               "path": str(self.tmp / f"s{index}.jsonl")},
            })
        sessions.append({
            "kind": "claude", "session_id": "blocked", "status": "approval",
            "name": "Blocked UI", "cwd": str(self.tmp),
            "last_activity": now,
            "tmux": {"pane": "%1", "target": "dev:1.0"},
            "transcript": {"kind": "jsonl",
                           "path": str(self.tmp / "blocked.jsonl")},
        })
        return sessions



class ColourTest(unittest.TestCase):
    def live_view(self, kind="claude", source=None, pane="%1"):
        return {
            "key": f"{kind}:abc", "kind": kind, "session_id": "abc",
            "status": "awaiting", "project": "izar", "title": "Ship it",
            "name": "Ship it", "age": "2m",
            "badges": ["[checkpoint]", "[unanalyzed]"],
            "item": {"id": f"{kind}:abc"},
            "tmux_pane": pane, "tmux_target": "dev:1.0",
            "why": "ship the landing pages", "next_action": "curl sw.ar",
            "source": source,
        }

    def test_live_row_title_uses_the_kind_colour(self):
        opencode = tui.render_live_row(
            self.live_view("opencode"), 100, color=True
        )
        claude = tui.render_live_row(self.live_view("claude"), 100, color=True)
        self.assertIn("\x1b[1;36m", opencode)
        self.assertIn("\x1b[2mizar", opencode)         # project dim
        self.assertIn(tui.STATUS_COLORS["awaiting"], opencode)
        self.assertIn("\x1b[1;35m", claude)
        for line in (opencode, claude):
            self.assertIn("Ship it", tui.strip_ansi(line))
            self.assertLessEqual(
                tui.cell_width(tui.strip_ansi(line)), 99
            )

    def test_live_preview_title_is_coloured_and_width_safe(self):
        view = self.live_view("opencode")
        line = tui.render_live_preview(view, 100, color=True)[0]
        self.assertIn("\x1b[1;36mopencode:abc", line)   # key, kind colour
        self.assertIn("\x1b[2mizar", line)              # project dim
        self.assertIn(tui.STATUS_COLORS["awaiting"], line)
        self.assertIn("\x1b[2m2m", line)                # age dim
        self.assertIn(tui.BADGE_COLORS["[checkpoint]"], line)
        self.assertLessEqual(tui.cell_width(tui.strip_ansi(line)), 99)

        claude = tui.render_live_preview(
            self.live_view("claude"), 100, color=True
        )[0]
        self.assertIn("\x1b[1;35mclaude:abc", claude)

    def test_live_preview_without_colour_has_no_ansi(self):
        lines = tui.render_live_preview(self.live_view(), 100, color=False)
        self.assertNotIn("\x1b", "\n".join(lines))
        self.assertIn("claude:abc", lines[0])
        self.assertIn("izar", lines[0])
        self.assertIn("awaiting", lines[0])
        for line in lines:
            self.assertLessEqual(tui.cell_width(line), 99)

    def test_returns_preview_title_and_checkpoint_next(self):
        checkpoint = make_view(next_action="from the checkpoint")
        checkpoint["source"] = "user"
        lines = tui.render_preview(checkpoint, 100, color=True)
        self.assertIn(tui.TITLE_COLOR, lines[0])
        next_line = next(line for line in lines if "from the checkpoint" in line)
        self.assertIn(tui.STATUS_COLORS["working"], next_line)
        self.assertIn(tui.DIM, next_line)  # label is dim

        brief = make_view(next_action="from the brief")
        brief["source"] = "llm"
        lines = tui.render_preview(brief, 100, color=True)
        next_line = next(line for line in lines if "from the brief" in line)
        self.assertNotIn(tui.STATUS_COLORS["working"], next_line)

    def test_returns_detail_titles_labels_and_next(self):
        lines = [
            "w_ab12cd  active", "", "Why & Goal", "  ship it", "",
            "Next action", "  run the tests",
        ]
        coloured = tui.colour_return_document(
            lines, True, next_is_checkpoint=True
        )
        self.assertIn(tui.TITLE_COLOR, coloured[0])
        self.assertIn(tui.DIM + "Why & Goal", coloured[2])
        self.assertIn(
            tui.STATUS_COLORS["working"] + "  run the tests", coloured[-1]
        )
        plain = tui.colour_return_document(
            lines, False, next_is_checkpoint=True
        )
        self.assertEqual(plain, lines)
        normal = tui.colour_return_document(
            lines, True, next_is_checkpoint=False
        )
        self.assertNotIn(tui.STATUS_COLORS["working"], normal[-1])


class LiveTickTest(unittest.TestCase):
    def app(self):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False)
        app.conn = mock.Mock()
        return app

    def test_ticks_at_the_interval(self):
        app = self.app()
        calls = []

        def refresh(conn, cfg, now=None):
            calls.append(now)
            return True

        app.live.refresh = refresh
        with mock.patch.object(tui.time, "monotonic",
                               side_effect=[100.0, 100.5, 101.2]):
            self.assertTrue(app.tick_live())    # first read
            self.assertFalse(app.tick_live())   # inside the one-second window
            self.assertTrue(app.tick_live())    # next tick redraws
        self.assertEqual(len(calls), 2)

    def test_failed_refresh_redraws_the_error(self):
        app = self.app()
        app.live.refresh = mock.Mock(return_value=False)
        with mock.patch.object(tui.time, "monotonic", return_value=1000.0):
            self.assertTrue(app.tick_live())


class JumpTest(unittest.TestCase):
    def view(self, pane="%3", target="dev:2.1"):
        return {
            "key": "claude:abc", "item": {"id": "claude:abc"},
            "tmux_pane": pane, "tmux_target": target,
        }

    def test_inside_tmux_switches_client_window_and_pane(self):
        commands = tui.jump_commands(self.view(), env={"TMUX": "/tmp/tmux"})
        self.assertEqual(commands, [
            ["tmux", "switch-client", "-t", "%3"],
            ["tmux", "select-window", "-t", "dev:2"],
            ["tmux", "select-pane", "-t", "%3"],
        ])

    def test_outside_tmux_attaches_the_session(self):
        commands = tui.jump_commands(self.view(), env={})
        self.assertEqual(
            commands, [["tmux", "attach-session", "-t", "dev"]]
        )

    def test_no_pane_means_no_jump(self):
        self.assertEqual(tui.jump_commands(self.view(pane=""), env={}), [])

    def test_nested_sessions_ls_tmux_shape_is_accepted(self):
        view = {"tmux": {"pane": "%4", "target": "dev:3.0"}}
        self.assertEqual(tui.jump_commands(view, env={"TMUX": "/tmp/t"}), [
            ["tmux", "switch-client", "-t", "%4"],
            ["tmux", "select-window", "-t", "dev:3"],
            ["tmux", "select-pane", "-t", "%4"],
        ])

    def test_perform_jump_runs_the_commands_and_reports_failure(self):
        calls = []

        def fake_run(command):
            calls.append(command)

        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux"}):
            self.assertTrue(tui.perform_jump(self.view(), run=fake_run))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1], "switch-client")

        def broken(command):
            raise OSError("tmux missing")

        self.assertFalse(tui.perform_jump(self.view(), run=broken))


class CloseTest(unittest.TestCase):
    def view(self, pane="%3"):
        return {"key": "claude:abc", "tmux_pane": pane}

    def test_close_kills_the_pane(self):
        self.assertEqual(
            tui.close_commands(self.view(), env={}),
            [["tmux", "kill-pane", "-t", "%3"]],
        )

    def test_no_pane_means_no_close(self):
        self.assertEqual(tui.close_commands(self.view(pane=""), env={}), [])

    def test_never_closes_the_pase_pane(self):
        self.assertEqual(
            tui.close_commands(self.view(), env={"TMUX_PANE": "%3"}), []
        )

    def test_perform_close_runs_the_command_and_reports_failure(self):
        calls = []
        with mock.patch.object(tui, "own_pane", return_value=""):
            self.assertTrue(tui.perform_close(self.view(), run=calls.append))
            self.assertEqual(calls, [["tmux", "kill-pane", "-t", "%3"]])

            def broken(command):
                raise OSError("tmux missing")

            self.assertFalse(tui.perform_close(self.view(), run=broken))


class CloseFlowTest(unittest.TestCase):
    def view(self):
        return {
            "key": "claude:close", "kind": "claude", "status": "awaiting",
            "project": "pase", "title": "Close", "name": "Close", "age": "1m",
            "badges": [], "item": {"id": "claude:close"},
            "tmux_pane": "%7", "tmux_target": "dev:7.0",
        }

    def app(self):
        self.closed = []

        def close(view):
            self.closed.append(view["key"])
            return True

        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False,
                          jump_fn=lambda view: True, close_fn=close)
        app.live.set_views([self.view()])
        return app

    def test_d_asks_and_the_second_d_closes_without_quitting(self):
        app = self.app()
        app.handle("D")
        self.assertEqual(self.closed, [])
        self.assertIn("press D again", app.state.message)
        self.assertTrue(app.running)

        app.handle("D")
        self.assertEqual(self.closed, ["claude:close"])
        self.assertIn("closed claude:close", app.state.message)
        self.assertTrue(app.running)

    def test_confirmation_expires_after_five_seconds(self):
        app = self.app()
        with mock.patch.object(tui.time, "monotonic",
                               side_effect=[100.0, 106.0]):
            app.handle("D")
            app.handle("D")
        self.assertEqual(self.closed, [])
        self.assertIn("press D again", app.state.message)

    def test_refuses_to_close_the_pase_pane(self):
        app = self.app()
        with mock.patch.object(tui, "own_pane", return_value="%7"):
            app.handle("D")
            app.handle("D")
        self.assertEqual(self.closed, [])
        self.assertIn("refusing", app.state.message)

    def test_close_is_only_available_on_the_live_tab(self):
        app = self.app()
        app.tab = "returns"
        app.state.set_views([make_view()])
        app.handle("D")
        self.assertEqual(self.closed, [])
        self.assertIn("live tab", app.state.message)

    def test_detail_d_closes_the_selected_session(self):
        app = self.app()
        with mock.patch.object(app.live, "document", return_value="D"):
            app.handle("right")
            self.assertEqual(app.live.mode, "detail")
            app.handle("D")
            app.handle("D")
        self.assertEqual(self.closed, ["claude:close"])


class NavigationTest(unittest.TestCase):
    def view(self, pane="%1"):
        return {
            "key": "claude:nav", "kind": "claude", "status": "awaiting",
            "project": "pase", "title": "Nav", "name": "Nav", "age": "1m",
            "badges": [], "item": {"id": "claude:nav"},
            "tmux_pane": pane, "tmux_target": "dev:1.0",
        }

    def app(self, pane="%1"):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False,
                          jump_fn=self.jump)
        app.live.set_views([self.view(pane)])
        return app

    def jump(self, view):
        self.jumps.append(view)
        return True

    def setUp(self):
        self.jumps = []

    def test_live_enter_jumps_and_keeps_the_tui_open(self):
        with mock.patch.object(tui, "inside_tmux", return_value=True):
            app = self.app()
            app.handle("enter")
        self.assertTrue(app.running)
        self.assertEqual([view["tmux_pane"] for view in self.jumps], ["%1"])

        app = self.app()
        with mock.patch.object(app.live, "document", return_value="D"):
            app.handle("right")
            self.assertEqual(app.live.mode, "detail")
            app.handle("left")
            self.assertEqual(app.live.mode, "list")
            app.handle("l")
            self.assertEqual(app.live.mode, "detail")
            app.handle("h")
            self.assertEqual(app.live.mode, "list")
            app.handle("left")  # no-op on the live list
            self.assertEqual(app.live.mode, "list")
            self.assertTrue(app.running)

    def test_enter_without_a_pane_shows_a_message_and_stays(self):
        app = self.app(pane="")
        app.handle("enter")
        self.assertTrue(app.running)
        self.assertEqual(self.jumps, [])
        self.assertIn("no tmux pane", app.state.message)

    def test_detail_enter_jumps_and_esc_goes_back(self):
        with mock.patch.object(tui, "inside_tmux", return_value=True):
            app = self.app()
            with mock.patch.object(app.live, "document", return_value="D"):
                app.handle("right")
                self.assertEqual(app.live.mode, "detail")
                app.handle("esc")
                self.assertEqual(app.live.mode, "list")
                app.handle("right")
                app.handle("enter")
        self.assertTrue(app.running)
        self.assertEqual([view["tmux_pane"] for view in self.jumps], ["%1"])

    def test_returns_keeps_enter_as_resume_and_arrows_navigate(self):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False)
        app.tab = "returns"
        app.state.set_views([make_view(
            sessions=[{"key": "claude:nav", "status": "awaiting",
                       "tmux_pane": "%1", "tmux_target": "dev:1.0",
                       "detached": 0}],
        )])
        with mock.patch.object(app.state, "document", return_value="R"):
            app.handle("enter")
            self.assertEqual(app.state.mode, "resume")
            app.handle("left")
            self.assertEqual(app.state.mode, "list")
            app.handle("right")
            self.assertEqual(app.state.mode, "detail")
            app.handle("left")
            self.assertEqual(app.state.mode, "list")
            app.handle("left")  # returns list left switches to live
        self.assertEqual(app.tab, "live")

    def test_returns_detail_enter_jumps_to_the_attached_session(self):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False,
                          jump_fn=self.jump)
        app.tab = "returns"
        app.state.set_views([make_view(
            sessions=[{"key": "claude:nav", "status": "awaiting",
                       "tmux_pane": "%1", "tmux_target": "dev:1.0",
                       "detached": 0}],
        )])
        with mock.patch.object(tui, "inside_tmux", return_value=True), \
                mock.patch.object(app.state, "document", return_value="D"):
            app.handle("right")
            app.handle("enter")
        self.assertTrue(app.running)
        self.assertEqual(self.jumps[0]["tmux_pane"], "%1")

    def test_run_keeps_the_alt_screen_inside_tmux(self):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False)
        app.live.set_views([self.view()])
        app.terminal = mock.Mock()
        order = []
        app.terminal.leave.side_effect = lambda: order.append("leave")
        app.terminal.enter.side_effect = lambda: order.append("enter")

        def jump(view):
            order.append("jump")
            return True

        app.jump_fn = jump
        started = []

        def keys(_fd, _tick):
            if not started:
                started.append(True)
                order.clear()  # ignore the TUI's own enter()/leave()
                return ["enter"]
            return ["q"]

        with mock.patch.object(tui, "inside_tmux", return_value=True), \
                mock.patch.object(app, "refresh_all"), \
                mock.patch.object(app, "draw"), \
                mock.patch("pase.tui.read_keys", side_effect=keys):
            self.assertEqual(app.run(), 0)
        self.assertEqual(order[:1], ["jump"])  # then only run()'s final leave

    def test_run_restores_the_screen_around_an_outside_attach(self):
        app = tui.PaseTui(None, mock.Mock(color=False), auto_analyze=False)
        app.live.set_views([self.view()])
        app.terminal = mock.Mock()
        order = []
        app.terminal.leave.side_effect = lambda: order.append("leave")
        app.terminal.enter.side_effect = lambda: order.append("enter")

        def jump(view):
            order.append("jump")
            return True

        app.jump_fn = jump
        started = []

        def keys(_fd, _tick):
            if not started:
                started.append(True)
                order.clear()  # ignore the TUI's own enter()/leave()
                return ["enter"]
            return ["q"]

        with mock.patch.object(tui, "inside_tmux", return_value=False), \
                mock.patch.object(app, "refresh_all"), \
                mock.patch.object(app, "draw"), \
                mock.patch("pase.tui.read_keys", side_effect=keys):
            self.assertEqual(app.run(), 0)
        self.assertEqual(order[:3], ["leave", "jump", "enter"])  # then final leave




class PastSessionOpenTest(unittest.TestCase):
    def cfg(self):
        return mock.Mock(opencode_bin="oc", pi_bin="pi", color=False)

    def view(self, kind="opencode", inactive=True):
        return {
            "key": f"{kind}:s1", "kind": kind, "session_id": "s1",
            "status": "inactive" if inactive else "awaiting",
            "inactive": inactive, "active": not inactive,
            "project": "pase", "title": "Old work", "name": "Old work",
            "age": "2d", "badges": ["[inactive]"] if inactive else [],
            "cwd": "/tmp/proj", "transcript_path": "/tmp/proj/t.jsonl",
            "item": {"id": f"{kind}:s1"},
            "tmux_pane": "%9", "tmux_target": "dev:9.0",
        }

    def test_open_commands_per_agent(self):
        cfg = self.cfg()
        self.assertEqual(
            tui.session_open_command(self.view("opencode"), cfg),
            ["oc", "--session", "s1"],
        )
        self.assertEqual(
            tui.session_open_command(self.view("claude"), cfg),
            ["claude", "--resume", "s1"],
        )
        self.assertEqual(
            tui.session_open_command(self.view("pi"), cfg),
            ["pi", "--session", "/tmp/proj/t.jsonl"],
        )
        unknown = self.view("other")
        self.assertEqual(tui.session_open_command(unknown, cfg), [])

    def test_perform_open_chdirs_and_execs(self):
        calls = []
        view = self.view("opencode")
        view["cwd"] = os.getcwd()
        self.assertTrue(tui.perform_open(
            view, self.cfg(),
            exec_fn=lambda binary, argv: calls.append((binary, argv)),
            chdir_fn=lambda path: calls.append(("chdir", path)),
        ))
        self.assertEqual(calls, [
            ("chdir", os.getcwd()),
            ("oc", ["oc", "--session", "s1"]),
        ])

    def test_perform_open_failure_returns_false(self):
        def broken(binary, argv):
            raise OSError("missing")

        self.assertFalse(tui.perform_open(
            self.view("opencode"), self.cfg(), exec_fn=broken,
            chdir_fn=lambda path: None,
        ))

    def app(self):
        opened = []
        jumps = []

        def open_view(view):
            opened.append(view["key"])
            return True

        app = tui.PaseTui(
            None, self.cfg(), auto_analyze=False,
            jump_fn=lambda view: jumps.append(view["key"]) or True,
            open_fn=open_view,
        )
        app.live.set_views([self.view("claude", inactive=True),
                            self.view("opencode", inactive=False)])
        return app, opened, jumps

    def test_enter_on_a_past_row_reopens_it_and_quits(self):
        app, opened, jumps = self.app()
        with mock.patch.object(app, "draw"):
            app.handle("enter")
        self.assertEqual(opened, ["claude:s1"])
        self.assertEqual(jumps, [])
        self.assertFalse(app.running)

    def test_enter_on_an_active_row_still_jumps(self):
        app, opened, jumps = self.app()
        app.live.cursor = 1
        with mock.patch.object(tui, "inside_tmux", return_value=True):
            app.handle("enter")
        self.assertEqual(opened, [])
        self.assertEqual(jumps, ["opencode:s1"])
        self.assertTrue(app.running)

    def test_missing_reopen_command_keeps_the_tui_open(self):
        app, opened, _ = self.app()
        app.live.set_views([self.view("other")])
        app.handle("enter")
        self.assertEqual(opened, [])
        self.assertTrue(app.running)
        self.assertIn("no reopen command", app.state.message)

    def test_r_on_a_past_row_ingests_and_summarizes_it(self):
        app, _opened, _jumps = self.app()
        app.conn = mock.Mock()
        session = {"key": "claude:s1"}
        summary = mock.Mock()
        with mock.patch(
            "pase.tui.live.ensure_past_session", return_value=session
        ) as ensure, mock.patch("pase.tui.analysis.preflight"), \
                mock.patch(
                    "pase.tui.summaries.summarize_session",
                    return_value=summary,
                ) as summarize, \
                mock.patch("pase.tui.live.cache_summary") as cache, \
                mock.patch.object(app.live, "refresh", return_value=True), \
                mock.patch.object(app, "draw"):
            self.assertTrue(app.summarize_selected())
        ensure.assert_called_once_with(app.conn, app.cfg,
                                       app.live.selected_view())
        summarize.assert_called_once_with(app.conn, app.cfg, session)
        cache.assert_called_once_with(app.conn, session, summary)
        self.assertIn("summarized claude:s1", app.state.message)


class HistoryPaginationTest(unittest.TestCase):
    def test_ctrl_b_and_ctrl_f_are_page_keys(self):
        self.assertEqual(tui.parse_keys("\x02"), ["pgup"])
        self.assertEqual(tui.parse_keys("\x06"), ["pgdown"])

    def test_pages_move_without_wrapping(self):
        state = tui.LiveState()
        state.history_has_older = True
        state.history_page = 0
        self.assertTrue(state.older_page())
        self.assertEqual(state.history_page, 1)
        self.assertFalse(state.newer_page())
        state.history_has_newer = True
        self.assertTrue(state.newer_page())
        self.assertEqual(state.history_page, 0)
        self.assertFalse(state.newer_page())

    def test_pgup_and_pgdown_change_the_history_page(self):
        app = tui.PaseTui(None, mock.Mock(color=False),
                          auto_analyze=False)
        app.live.history_has_older = True
        app.live.history_page = 0
        app.live.refresh = mock.Mock(return_value=True)
        app.handle("pgdown")
        self.assertEqual(app.live.history_page, 1)
        app.live.history_has_newer = True
        app.handle("pgup")
        self.assertEqual(app.live.history_page, 0)

    def test_page_keys_are_a_noop_at_the_edges(self):
        app = tui.PaseTui(None, mock.Mock(color=False),
                          auto_analyze=False)
        app.live.refresh = mock.Mock(return_value=True)
        app.handle("pgdown")
        self.assertEqual(app.live.history_page, 0)
        self.assertIn("no older", app.state.message)
        app.handle("pgup")
        self.assertIn("newest", app.state.message)


if __name__ == "__main__":
    unittest.main()
