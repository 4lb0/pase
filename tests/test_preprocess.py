from pase import preprocess

from helpers import PaseTest


class PreprocessTest(PaseTest):
    def events(self):
        return [
            {"kind": "user", "text": "Please fix the login bug \x1b[31mnow\x1b[0m"},
            {"kind": "assistant", "text": "I inspected the module."},
            {"kind": "tool", "text": "Edit: src/auth.py"},
            {"kind": "tool", "text": "Bash: pytest -q"},
        ]

    def test_digest_contains_useful_context_and_strips_ansi(self):
        digest = preprocess.build_digest(self.events())
        self.assertIn("[user] Please fix the login bug now", digest)
        self.assertIn("[assistant] I inspected the module.", digest)
        self.assertIn("[tool] Edit: src/auth.py", digest)
        self.assertNotIn("\x1b", digest)

    def test_digest_is_bounded(self):
        events = [
            {"kind": "user", "text": "first " + "a" * 5000},
            {"kind": "assistant", "text": "b" * 5000},
            {"kind": "tool", "text": "Read: x"},
        ]
        for limit in (300, 1000, 6000):
            digest = preprocess.build_digest(events, max_chars=limit)
            self.assertLessEqual(len(digest), limit)
        self.assertIn("first", preprocess.build_digest(events, max_chars=1000))

    def test_repeated_text_is_dropped(self):
        repeated = "The same long assistant boilerplate sentence repeated here."
        events = [
            {"kind": "assistant", "text": repeated},
            {"kind": "assistant", "text": repeated},
        ]
        digest = preprocess.build_digest(events)
        self.assertEqual(digest.count("The same long assistant"), 1)

    def test_first_and_latest_prompt(self):
        events = [
            {"kind": "assistant", "text": "hello"},
            {"kind": "user", "text": "first request"},
            {"kind": "user", "text": "latest request"},
        ]
        self.assertEqual(preprocess.first_user_prompt(events), "first request")
        self.assertEqual(preprocess.latest_user_prompt(events), "latest request")
        self.assertEqual(preprocess.latest_assistant_text(events), "hello")

    def test_empty_digest(self):
        self.assertIn("no transcript", preprocess.build_digest([]))

    def test_conversation_digest_is_user_and_assistant_only(self):
        events = self.events() + [
            {"kind": "tool", "text": "Bash: rm -rf /tmp/x"},
            {"kind": "user", "text": "<tool_result>secret file contents</tool_result>"},
            {"kind": "assistant", "text": "Here is the plan. " + "word " * 10},
        ]
        text = preprocess.build_conversation_text(events)
        self.assertIn("[user] Please fix the login bug now", text)
        self.assertIn("[assistant] I inspected the module.", text)
        self.assertIn("Here is the plan.", text)
        self.assertNotIn("Bash:", text)
        self.assertNotIn("tool", text)
        self.assertNotIn("secret file contents", text)

    def test_conversation_digest_drops_payloads_ansi_and_boilerplate(self):
        blob = "data:image/png;base64," + "A" * 400
        events = [
            {"kind": "user", "text": "Fix the bug \x1b[31mnow\x1b[0m"},
            {"kind": "assistant", "text": blob},
            {"kind": "assistant", "text": "```\n" + "file content\n" * 60 + "```"},
            {"kind": "assistant", "text": "Caveat: The messages below were generated ok"},
            {"kind": "user", "text": "<command-name>/compact</command-name>"},
            {"kind": "assistant", "text": "Fixed it."},
        ]
        text = preprocess.build_conversation_text(events)
        self.assertIn("Fix the bug now", text)
        self.assertIn("Fixed it.", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("AAAAAAAA", text)
        self.assertNotIn("file content", text)
        self.assertNotIn("Caveat:", text)
        self.assertNotIn("<command-name>", text)

    def test_conversation_chunks_are_bounded_and_note_truncation(self):
        events = [{"kind": "user", "text": "start " + "hello world " * 300}]
        for index in range(30):
            events.append({
                "kind": "assistant",
                "text": f"step {index} " + "some prose here " * 300,
            })
        text = preprocess.build_conversation_text(events)
        self.assertGreater(len(text), preprocess.SUMMARY_MAX_CHARS)
        chunks, truncated = preprocess.chunk_conversation(
            text, chunk_chars=2000, max_chunks=3
        )
        self.assertEqual(len(chunks), 3)
        self.assertTrue(truncated)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 2000)

        chunks, truncated = preprocess.chunk_conversation(
            text, chunk_chars=6000, max_chunks=100
        )
        self.assertGreater(len(chunks), 1)
        self.assertFalse(truncated)

    def test_wrapped_pasted_content_is_replaced_with_a_marker(self):
        text = (
            "Revisá esto: <pasted_content id=\"x\">"
            + "file body " * 100
            + "</pasted_content> gracias"
        )
        digest = preprocess.build_conversation_text([
            {"kind": "user", "text": text},
        ])
        self.assertIn("Revisá esto:", digest)
        self.assertIn("[omitted payload]", digest)
        self.assertNotIn("file body file body", digest)

    def test_long_unspaced_non_ascii_prose_is_not_treated_as_a_blob(self):
        text = "这" * 500  # long CJK prose has no spaces
        digest = preprocess.build_conversation_text([
            {"kind": "user", "text": text},
            {"kind": "assistant", "text": "好的，已完成。"},
        ])
        self.assertIn("这这这", digest)
        self.assertIn("好的", digest)

    def test_latest_conversation_text_keeps_the_tail(self):
        events = [
            {"kind": "user", "text": "first request"},
            {"kind": "tool", "text": "Edit: x"},
            {"kind": "assistant", "text": "latest answer"},
        ]
        text = preprocess.latest_conversation_text(events, count=2)
        self.assertIn("latest answer", text)
        self.assertNotIn("Edit: x", text)

    def test_osc_and_control_characters_are_stripped(self):
        from pase.readers.base import clean_text

        raw = "\x1b]0;window title\x07Fix the \x00bug\x07\x1b[31m now\x1b[0m!"
        self.assertEqual(clean_text(raw, 100), "Fix the bug now!")
        # ST-terminated OSC is also removed.
        self.assertEqual(clean_text("a\x1b]8;;http://x\x1b\\b", 100), "ab")
