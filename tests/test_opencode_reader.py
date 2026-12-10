import sqlite3

from pase.readers.base import UnsupportedTranscript
from pase.readers.opencode import OpenCodeReader

from helpers import (
    PaseTest,
    add_opencode_assistant_message,
    add_opencode_message,
    add_opencode_part,
    make_opencode_db,
    update_opencode_part,
)


class OpenCodeReaderTest(PaseTest):
    def test_reads_parts_and_embedded_content(self):
        session = self.opencode_session()
        reader = OpenCodeReader()
        events, cursor = reader.iter_new_events(session, {})

        texts = [e.text for e in events]
        self.assertIn("Add a --json flag to the CLI and test it", texts)
        self.assertIn("I will add the flag and a test.", texts)
        self.assertIn("shell: pytest -q", texts)
        self.assertIn("Embedded old format text.", texts)
        self.assertIn("read: pkg/cli.py", texts)
        # reasoning stays internal, idle rows produce nothing
        self.assertNotIn("internal chain of thought", " ".join(texts))
        self.assertEqual(sum(1 for t in texts if "internal" in t), 0)
        self.assertEqual(cursor["seq"], 4)

    def test_incremental_watermark(self):
        session = self.opencode_session()
        reader = OpenCodeReader()
        _, cursor = reader.iter_new_events(session, {})

        events, cursor2 = reader.iter_new_events(session, cursor)
        self.assertEqual(events, [])
        self.assertEqual(cursor2["seq"], cursor["seq"])

        add_opencode_message(self.opencode_path, session.session_id,
                             "m5", 5, "Now update the docs.")
        events, cursor3 = reader.iter_new_events(session, cursor2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "Now update the docs.")
        self.assertEqual(events[0].kind, "user")
        self.assertGreater(cursor3["seq"], cursor2["seq"])

    def test_read_is_read_only(self):
        session = self.opencode_session()
        before = self.opencode_path.read_bytes()
        OpenCodeReader().iter_new_events(session, {})
        after = self.opencode_path.read_bytes()
        self.assertEqual(before, after)

    def test_legacy_schema_raises_unsupported(self):
        path = self.tmp / "legacy.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, "
            "time_created INTEGER, data TEXT);"
            "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT);"
        )
        conn.execute("INSERT INTO message VALUES ('m1','ses_legacy',1,'{}')")
        conn.commit()
        conn.close()

        session = self.opencode_session()
        session.transcript_path = str(path)
        session.session_id = "ses_legacy"
        with self.assertRaises(UnsupportedTranscript):
            OpenCodeReader().iter_new_events(session, {})

    def test_missing_db_is_graceful(self):
        session = self.opencode_session()
        session.transcript_path = str(self.tmp / "missing.db")
        reader = OpenCodeReader()
        events, cursor = reader.iter_new_events(session, {"seq": 3})
        self.assertEqual(events, [])
        self.assertEqual(cursor, {"seq": 3})
        self.assertTrue(any("not found" in w for w in reader.warnings))

    def test_part_inserted_after_first_read_is_picked_up(self):
        session = self.opencode_session()
        add_opencode_assistant_message(
            self.opencode_path, session.session_id, "m5", 5
        )
        reader = OpenCodeReader()
        events, cursor = reader.iter_new_events(session, {})
        self.assertNotIn("m5", {e.event_id.split(":")[0] for e in events})
        first_cursor = dict(cursor)

        add_opencode_part(self.opencode_path, session.session_id, "m5", 0,
                          "Streamed answer arrives late.")
        events2, cursor2 = reader.iter_new_events(session, cursor)
        self.assertEqual([e.text for e in events2], ["Streamed answer arrives late."])
        self.assertEqual(events2[0].event_id, "m5:p0")
        self.assertGreater(cursor2["updated"], first_cursor["updated"])

        # Reading again with the new cursor yields nothing (no duplicates).
        events3, cursor3 = reader.iter_new_events(session, cursor2)
        self.assertEqual(events3, [])
        self.assertEqual(cursor3["updated"], cursor2["updated"])

    def test_part_text_update_is_reread(self):
        session = self.opencode_session()
        reader = OpenCodeReader()
        events, cursor = reader.iter_new_events(session, {})
        original = next(e for e in events if e.event_id == "m2:p1")
        self.assertEqual(original.text, "I will add the flag and a test.")

        update_opencode_part(self.opencode_path, "m2", 1,
                             "I will add the flag, a test and docs.")
        events2, cursor2 = reader.iter_new_events(session, cursor)
        updated = [e for e in events2 if e.event_id == "m2:p1"]
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].text, "I will add the flag, a test and docs.")
        self.assertGreater(cursor2["updated"], cursor["updated"])
