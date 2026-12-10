import json

from pase.readers.claude import ClaudeReader

from helpers import PaseTest, basic_claude_entries


class ClaudeReaderTest(PaseTest):
    def read(self, session, cursor=None):
        return ClaudeReader().iter_new_events(session, cursor or {})

    def test_extracts_text_tools_and_skips_malformed(self):
        session = self.claude_session()
        path = session.transcript_path
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("this is not json\n")
        reader = ClaudeReader()
        events, cursor = reader.iter_new_events(session, {})

        kinds = [event.kind for event in events]
        self.assertEqual(kinds.count("user"), 1)  # tool_result user row dropped
        self.assertEqual(kinds.count("assistant"), 2)
        self.assertEqual(kinds.count("tool"), 3)
        self.assertEqual(kinds.count("compact"), 1)
        self.assertIn("Read: src/auth.py", [e.text for e in events])
        self.assertIn("Edit: src/auth.py", [e.text for e in events])
        self.assertIn("Bash: pytest -q tests/test_auth.py",
                      [e.text for e in events])
        # No file contents or payloads leaked.
        self.assertNotIn("x" * 100, " ".join(e.text for e in events))
        with open(path, "rb") as fh:
            self.assertEqual(cursor["offset"], len(fh.read()))
        self.assertTrue(any("malformed" in w for w in reader.warnings))

    def test_incremental_offset(self):
        session = self.claude_session()
        events1, cursor1 = self.read(session)
        self.assertGreater(len(events1), 0)

        entry = {
            "type": "assistant",
            "uuid": "later-1",
            "timestamp": "2026-11-30T02:00:00.000Z",
            "message": {"id": "msg_later", "role": "assistant",
                        "content": [{"type": "text", "text": "A new reply."}]},
        }
        with open(session.transcript_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

        events2, cursor2 = self.read(session, cursor1)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0].text, "A new reply.")
        self.assertGreater(cursor2["offset"], cursor1["offset"])

    def test_partial_trailing_line_is_not_consumed(self):
        session = self.claude_session()
        _, cursor = self.read(session)
        path = session.transcript_path
        fragment = json.dumps({
            "type": "assistant", "uuid": "partial",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": "half"}]},
        })
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(fragment)

        events, cursor2 = self.read(session, cursor)
        self.assertEqual(events, [])
        self.assertEqual(cursor2["offset"], cursor["offset"])

        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n")
        events, _ = self.read(session, cursor2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "half")

    def test_truncation_resets_offset(self):
        session = self.claude_session()
        path = session.transcript_path
        _, cursor = self.read(session)
        self.assertGreater(cursor["offset"], 0)

        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(basic_claude_entries()[1]) + "\n")
        events, cursor2 = self.read(session, cursor)
        self.assertLess(cursor2["offset"], cursor["offset"])
        self.assertEqual(events[0].event_id, "u1:user")

    def test_bookkeeping_is_ignored(self):
        entries = [
            {"type": "mode", "mode": "normal"},
            {"type": "permission-mode", "permissionMode": "auto"},
            {"type": "api-request", "uuid": "x"},
            {"type": "file-history-snapshot", "uuid": "y"},
            {"type": "tools-used", "uuid": "z"},
        ]
        session = self.claude_session(entries=entries)
        events, _ = self.read(session)
        self.assertEqual(events, [])

    def test_missing_file_is_graceful(self):
        session = self.claude_session()
        session.transcript_path = str(self.tmp / "nope.jsonl")
        reader = ClaudeReader()
        events, cursor = reader.iter_new_events(session, {})
        self.assertEqual(events, [])
        self.assertEqual(cursor, {})
        self.assertTrue(reader.warnings)

    def test_harness_meta_and_sidechain_entries_are_skipped(self):
        entries = [
            {
                "type": "user", "uuid": "meta1", "isMeta": True,
                "timestamp": "2026-11-30T01:00:00.000Z",
                "message": {"role": "user",
                            "content": "<agent-message>Another Claude session "
                                       "sent a message about the docs."},
            },
            {
                "type": "user", "uuid": "side1", "isSidechain": True,
                "timestamp": "2026-11-30T01:01:00.000Z",
                "message": {"role": "user",
                            "content": "Subagent-only instruction."},
            },
            {
                "type": "user", "uuid": "notify1",
                "origin": {"kind": "task-notification",
                           "producer": "session-task"},
                "timestamp": "2026-11-30T01:02:00.000Z",
                "message": {"role": "user",
                            "content": "<task-notification>\n"
                                       "<summary>Agent finished</summary>\n"
                                       "</task-notification>"},
            },
            {
                "type": "user", "uuid": "real1",
                "origin": {"kind": "human"},
                "timestamp": "2026-11-30T01:03:00.000Z",
                "message": {"role": "user", "content": "Fix the login bug."},
            },
        ]
        session = self.claude_session(entries=entries)
        events, _ = self.read(session)
        self.assertEqual([e.text for e in events], ["Fix the login bug."])
        self.assertEqual([e.event_id for e in events], ["real1:user"])

    def test_slash_command_wrapper_extracts_arguments(self):
        entries = [{
            "type": "user", "uuid": "cmd1",
            "timestamp": "2026-11-30T01:00:00.000Z",
            "message": {
                "role": "user",
                "content": (
                    "<command-message>commit</command-message>\n"
                    "<command-name>/commit</command-name>\n"
                    "<command-args>fix the login bug</command-args>"
                ),
            },
        }]
        session = self.claude_session(entries=entries)
        events, _ = self.read(session)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "fix the login bug")
        self.assertNotIn("<command", events[0].text)

    def test_fallback_event_id_includes_file_offset(self):
        duplicate = {
            "type": "user",
            "message": {"role": "user", "content": "same text, no id"},
        }
        session = self.claude_session(sid="noid")
        path = self.claude_file([duplicate, duplicate], sid="noid")
        session.transcript_path = str(path)
        events, _ = self.read(session)
        self.assertEqual(len(events), 2)
        ids = [e.event_id for e in events]
        self.assertNotEqual(ids[0], ids[1])
        self.assertTrue(all(i.startswith("line") for i in ids))
        self.assertTrue(ids[0].startswith("line0-"))
        first_line_bytes = len(json.dumps(duplicate).encode("utf-8")) + 1
        self.assertTrue(ids[1].startswith(f"line{first_line_bytes}-"))

    def test_invalid_utf8_line_is_skipped_with_warning(self):
        session = self.claude_session()
        with open(session.transcript_path, "ab") as fh:
            fh.write(b"\xff\xfe not utf-8\n")
            fh.write(json.dumps({
                "type": "user", "uuid": "after-binary",
                "message": {"role": "user", "content": "still readable"},
            }).encode("utf-8") + b"\n")
        reader = ClaudeReader()
        events, _ = reader.iter_new_events(session, {})
        self.assertIn("still readable", [e.text for e in events])
        self.assertTrue(any("invalid UTF-8" in w for w in reader.warnings))
        self.assertFalse(any("\ufffd" in e.text for e in events))
