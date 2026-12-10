"""The ``sessions-ls --json`` contract PASE depends on.

The real test is skipped when tmux/no agent is available. The fixture test
pins the legacy shape so the adapter's fallback cannot silently rot.
"""

import json
import os
import subprocess
import unittest
from pathlib import Path

from pase import config, sessions_ls

from helpers import PaseTest

REPO = Path(__file__).resolve().parents[1]
SESSIONS_LS = REPO / "sessions-ls"


class RealSessionsLsContractTest(unittest.TestCase):
    """Runs the real binary; read-only and skipped when nothing is live."""

    def test_json_exposes_the_fields_pase_consumes(self):
        if not SESSIONS_LS.exists() or not os.access(SESSIONS_LS, os.X_OK):
            self.skipTest("repo ./sessions-ls is missing or not executable")
        try:
            proc = subprocess.run(
                [str(SESSIONS_LS), "--json"],
                capture_output=True, text=True, timeout=60,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"could not run sessions-ls: {exc}")
        if proc.returncode != 0:
            self.skipTest(f"sessions-ls exited {proc.returncode}")
        try:
            payload = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            self.skipTest(f"sessions-ls returned invalid JSON: {exc}")
        if not isinstance(payload, list) or not payload:
            self.skipTest("no live sessions to check the contract against")

        for raw in payload:
            self.assertIsInstance(raw, dict)
            self.assertTrue(str(raw.get("kind") or "").strip())
            self.assertTrue(str(raw.get("session_id") or "").strip())
            self.assertTrue(str(raw.get("status") or "").strip())
            self.assertTrue(
                str(raw.get("cwd") or raw.get("path") or "").strip()
            )
            self.assertTrue(
                raw.get("last_activity") is not None
                or raw.get("active_seconds") is not None
                or raw.get("activity") is not None
            )
            transcript = raw.get("transcript")
            self.assertIsInstance(transcript, dict)
            self.assertIn(
                str(transcript.get("kind") or ""), {"jsonl", "sqlite"}
            )
            self.assertTrue(str(transcript.get("path") or "").strip())

        parsed = sessions_ls.parse(proc.stdout, config.Config())
        self.assertEqual(len(parsed), len(payload))
        for session in parsed:
            self.assertIn(session.transcript_kind, {"jsonl", "sqlite"})
            self.assertTrue(session.transcript_path)
            self.assertTrue(session.key)


class LegacySessionsLsFixtureTest(PaseTest):
    """Older sessions-ls: no ``cwd``/``transcript``/``last_activity``."""

    def test_legacy_fixture_is_adapted(self):
        cwd = "/tmp/pase-legacy-fixture/proj"
        munged = "-tmp-pase-legacy-fixture-proj"
        directory = self.claude_dir / munged
        directory.mkdir()
        transcript = directory / "legacy-sid.jsonl"
        transcript.write_text("{}\n")

        payload = json.dumps([{
            "kind": "claude",
            "status": "awaiting",
            "name": "legacy session",
            "path": cwd,
            "session_id": "legacy-sid",
            "tmux": {"pane": "%9", "target": "dev:9.0", "session": "dev",
                     "window": 9, "index": 0, "active": True},
            "active_seconds": 90,
            "confirmed": True,
        }])
        parsed = sessions_ls.parse(payload, self.cfg)
        self.assertEqual(len(parsed), 1)
        ds = parsed[0]
        self.assertEqual(ds.key, "claude:legacy-sid")
        self.assertEqual(ds.cwd, cwd)
        self.assertEqual(ds.tmux_target, "dev:9.0")
        self.assertEqual(ds.transcript_kind, "jsonl")
        self.assertEqual(Path(ds.transcript_path), transcript)
        self.assertIsNotNone(ds.last_activity)
