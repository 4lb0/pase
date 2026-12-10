import io
import os
import sqlite3
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pase import cli, sessions_ls

from helpers import PaseTest

REPO = Path(__file__).resolve().parents[1]


class CliTest(PaseTest):
    def test_help_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "pase", "--help"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("Pending Agent Session Evaluation", proc.stdout)
        self.assertIn("sync", proc.stdout)

    def test_executable_wrapper(self):
        proc = subprocess.run(
            [str(REPO / "bin" / "pase"), "--help"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("command", proc.stdout)

    def test_empty_inbox_subprocess(self):
        script = self.tmp / "empty-sessions-ls"
        script.write_text("#!/usr/bin/env python3\nprint('[]')\n")
        script.chmod(0o755)
        env = dict(os.environ)
        env.update({
            "PASE_DB": str(self.tmp / "cli-state.db"),
            "PASE_SESSIONS_LS": str(script),
            "PASE_NO_LLM": "1",
        })
        proc = subprocess.run(
            [sys.executable, "-m", "pase", "--no-sync"],
            cwd=REPO, capture_output=True, text=True, timeout=30, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("No live sessions", proc.stdout)

    def test_no_sync_never_runs_reconciliation(self):
        with mock.patch("pase.cli._auto_sync", side_effect=AssertionError("sync ran")):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--no-sync", "show", "w_missing"])
        self.assertEqual(code, 1)
        self.assertIn("no such live session or work item", err.getvalue())

    def test_default_command_runs_opportunistic_sync(self):
        calls = []
        with mock.patch("pase.cli._auto_sync", side_effect=lambda cfg: calls.append(cfg)):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main([])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("No live sessions", out.getvalue())

    def test_invalid_config_value_exits_two_without_traceback(self):
        bad = self.tmp / "bad.toml"
        bad.write_text('[llm]\ntimeout = "abc"\n')
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"PASE_CONFIG": str(bad)}):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--no-sync"])
        self.assertEqual(code, 2)
        self.assertIn("pase: error:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_newer_state_schema_exits_two_without_traceback(self):
        path = self.tmp / "future.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '999')")
        conn.commit()
        conn.close()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"PASE_DB": str(path)}):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--no-sync"])
        self.assertEqual(code, 2)
        self.assertIn("newer than this PASE", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_sync_fails_when_discovery_fails(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch(
            "pase.sync.sessions_ls.discover",
            side_effect=sessions_ls.DiscoveryError("sessions-ls exploded"),
        ):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["sync"])
        self.assertNotEqual(code, 0)
        self.assertIn("sessions-ls exploded", err.getvalue())

    def test_module_runs_from_another_directory(self):
        session_ls = REPO / "sessions-ls"
        if not session_ls.exists():
            self.skipTest("repo sessions-ls is missing")
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(REPO),
            "PASE_DB": str(self.tmp / "outside.db"),
            "PASE_CONFIG": str(self.tmp / "missing.toml"),
            "PATH": "/usr/bin:/bin",
            "PASE_SESSIONS_LS": "",
        })
        script = (
            "from pase import config, sessions_ls;"
            "cfg = config.load_config();"
            "print(sessions_ls.find_sessions_ls(cfg))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=self.tmp, env=env,
            capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.strip().endswith("/sessions-ls"))

    def test_watch_interval_is_clamped_to_half_a_second(self):
        report = {
            "discovered": 0, "new": 0, "events": 0, "queued": 0,
            "detached": 0, "analysis": {}, "errors": [],
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pase.sync.run", return_value=report), \
                mock.patch("pase.cli.time.sleep",
                           side_effect=KeyboardInterrupt) as sleep:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["sync", "--watch", "--interval", "0"])
        self.assertEqual(code, 0)
        sleep.assert_called_once_with(0.5)
        self.assertIn("0.5s", err.getvalue())

    def test_sync_command_reports(self):
        with mock.patch("pase.sync.run", return_value={
            "discovered": 2, "new": 1, "events": 3, "queued": 1,
            "detached": 0, "analysis": {"done": 1, "failed": 0, "skipped": 0},
            "errors": [],
        }):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["sync"])
        self.assertEqual(code, 0)
        self.assertIn("2 live", out.getvalue())
        self.assertIn("analysis:", out.getvalue())
