import json
import stat
from pathlib import Path
from unittest import mock

from pase import sessions_ls
from pase.models import DiscoveredSession

from helpers import PaseTest


class DiscoveryTest(PaseTest):
    def test_new_contract(self):
        payload = [{
            "kind": "claude",
            "status": "awaiting",
            "name": "Fix it",
            "path": "/tmp/proj",
            "cwd": "/tmp/proj",
            "tmux": {"pane": "%4", "target": "dev:1.0"},
            "session_id": "abc",
            "last_activity": 1700000000,
            "confirmed": True,
            "transcript": {"kind": "jsonl", "path": "/tmp/x.jsonl",
                           "session_id": "abc"},
        }]
        parsed = sessions_ls.parse(json.dumps(payload), self.cfg)
        self.assertEqual(len(parsed), 1)
        ds = parsed[0]
        self.assertIsInstance(ds, DiscoveredSession)
        self.assertEqual(ds.key, "claude:abc")
        self.assertEqual(ds.cwd, "/tmp/proj")
        self.assertEqual(ds.project, "proj")
        self.assertEqual(ds.tmux_target, "dev:1.0")
        self.assertEqual(ds.transcript_kind, "jsonl")
        self.assertEqual(ds.transcript_path, "/tmp/x.jsonl")
        self.assertEqual(ds.last_activity, 1700000000)
        self.assertTrue(ds.confirmed)

    def test_legacy_contract_resolves_claude_transcript(self):
        cwd = "/tmp/pase-legacy/proj"
        munged = "-tmp-pase-legacy-proj"
        directory = self.claude_dir / munged
        directory.mkdir()
        transcript = directory / "sid-1.jsonl"
        transcript.write_text("{}\n")

        payload = [{
            "kind": "claude",
            "status": "awaiting",
            "name": "legacy",
            "path": cwd,
            "session_id": "sid-1",
            "active_seconds": 120,
        }]
        parsed = sessions_ls.parse(json.dumps(payload), self.cfg)
        self.assertEqual(parsed[0].cwd, cwd)
        self.assertEqual(parsed[0].transcript_kind, "jsonl")
        self.assertEqual(Path(parsed[0].transcript_path), transcript)
        self.assertIsNotNone(parsed[0].last_activity)

    def test_legacy_opencode_uses_default_db(self):
        payload = [{
            "kind": "opencode",
            "status": "awaiting",
            "path": "/tmp/proj",
            "session_id": "ses_1",
        }]
        parsed = sessions_ls.parse(json.dumps(payload), self.cfg)
        self.assertEqual(parsed[0].transcript_kind, "sqlite")
        self.assertEqual(parsed[0].transcript_path, str(self.opencode_path))

    def test_skips_rows_without_ids(self):
        payload = [{"kind": "claude", "status": "awaiting"},
                   {"kind": "opencode", "session_id": "x"},
                   {"kind": "claude", "session_id": "y"}]
        parsed = sessions_ls.parse(json.dumps(payload), self.cfg)
        self.assertEqual([p.key for p in parsed], ["opencode:x", "claude:y"])

    def test_skips_pase_summarizer_rows(self):
        payload = [{
            "kind": "pi", "session_id": "summary", "status": "working",
            "name": "PASE summary",
        }, {
            "kind": "pi", "session_id": "real", "status": "awaiting",
            "name": "Real work",
        }]
        parsed = sessions_ls.parse(json.dumps(payload), self.cfg)
        self.assertEqual([p.key for p in parsed], ["pi:real"])

    def test_invalid_json_raises(self):
        with self.assertRaises(sessions_ls.DiscoveryError):
            sessions_ls.parse("{not json", self.cfg)

    def test_empty_and_dict_payloads(self):
        self.assertEqual(sessions_ls.parse("[]", self.cfg), [])
        parsed = sessions_ls.parse(json.dumps({"sessions": [{
            "kind": "claude", "session_id": "s", "status": "working",
        }]}), self.cfg)
        self.assertEqual(parsed[0].status, "working")

    def test_discover_runs_subprocess(self):
        script = self.tmp / "fake-sessions-ls"
        payload = [{"kind": "claude", "session_id": "x", "status": "working"}]
        script.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps(%r))\n"
            % payload
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        with mock.patch("pase.sessions_ls.find_sessions_ls",
                        return_value=str(script)):
            parsed = sessions_ls.discover(self.cfg)
        self.assertEqual(parsed[0].key, "claude:x")

    def test_discover_nonzero_exit(self):
        script = self.tmp / "bad-sessions-ls"
        script.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        with mock.patch("pase.sessions_ls.find_sessions_ls",
                        return_value=str(script)):
            with self.assertRaises(sessions_ls.DiscoveryError):
                sessions_ls.discover(self.cfg)
