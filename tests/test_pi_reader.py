"""pi JSONL reader: user/assistant prose, tools, and incremental reads."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pase.readers.pi import PiReader


def entry_line(entry: dict) -> str:
    return json.dumps(entry) + "\n"


class PiReaderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "session.jsonl"
        self.path.write_text(
            entry_line({
                "type": "session", "version": 3, "id": "pi-1",
                "timestamp": "2026-12-09T10:00:00Z", "cwd": "/tmp/proj",
            })
            + entry_line({
                "type": "message", "id": "m1",
                "timestamp": 1_796_824_032_325,
                "message": {"role": "user", "content": [
                    {"type": "text", "text": "Fix the login bug"}
                ]},
            })
            + entry_line({
                "type": "message", "id": "m2",
                "timestamp": 1_796_824_032_351,
                "message": {"role": "assistant", "content": [
                    {"type": "thinking", "text": "internal"},
                    {"type": "text", "text": "Found the inverted check."},
                    {"type": "toolCall", "id": "c1", "name": "bash",
                     "arguments": {"command": "pytest -q tests/test_auth.py"}},
                ]},
            })
            + entry_line({
                "type": "message", "id": "m3",
                "message": {"role": "toolResult", "content": [
                    {"type": "text", "text": "x" * 5000}
                ]},
            }),
            encoding="utf-8",
        )
        self.session = SimpleNamespace(transcript_path=str(self.path))

    def test_extracts_conversation_and_tool_summary(self):
        events, cursor = PiReader().iter_new_events(self.session, {})
        kinds = [event.kind for event in events]
        self.assertEqual(kinds, ["user", "assistant", "tool"])
        self.assertEqual(events[0].text, "Fix the login bug")
        self.assertIn("inverted check", events[1].text)
        self.assertEqual(events[2].tool, "bash")
        self.assertIn("pytest -q", events[2].text)
        self.assertNotIn("internal", " ".join(event.text for event in events))
        self.assertGreater(cursor["offset"], 0)

    def test_incremental_read_stops_at_the_last_complete_line(self):
        reader = PiReader()
        _first, cursor = reader.iter_new_events(self.session, {})
        again, same = reader.iter_new_events(self.session, cursor)
        self.assertEqual(again, [])
        self.assertEqual(same["offset"], cursor["offset"])

        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(entry_line({
                "type": "message", "id": "m4",
                "message": {"role": "user", "content": "next step"},
            }))
        more, _cursor = reader.iter_new_events(self.session, same)
        self.assertEqual([event.text for event in more], ["next step"])


if __name__ == "__main__":
    unittest.main()
