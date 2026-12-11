"""Backend dispatch: Ollama/DeepSeek HTTP, the OpenCode CLI and the pi CLI."""

import json
import os
import urllib.error
from unittest import mock

from pase import analysis

from helpers import FakeResponse, PaseTest

VALID = json.dumps({
    "why_goal": "Fix the login bug",
    "done": "Added a regression test",
    "decisions": "",
    "remaining": "Run the full suite",
    "next_action": "Run pytest",
    "classification": "awaiting_validation",
    "unclear": False,
})


class HttpBackendTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False

    def captured_chat(self, **cfg_values):
        for key, value in cfg_values.items():
            setattr(self.cfg, key, value)
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["auth"] = request.headers.get("Authorization")
            captured["timeout"] = timeout
            return FakeResponse(VALID)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            content = analysis._chat(
                self.cfg, [{"role": "user", "content": "hi"}]
            )
        return content, captured

    def test_ollama_request_is_the_openai_compatible_shape(self):
        content, captured = self.captured_chat(
            llm_backend="ollama",
            llm_base_url="http://127.0.0.1:11434/v1",
            llm_model="gemma3:1b",
            llm_api_key="ollama",
        )
        self.assertEqual(
            captured["url"], "http://127.0.0.1:11434/v1/chat/completions"
        )
        self.assertEqual(captured["body"]["model"], "gemma3:1b")
        self.assertFalse(captured["body"]["stream"])
        self.assertEqual(captured["body"]["temperature"], 0)
        self.assertEqual(captured["auth"], "Bearer ollama")
        self.assertEqual(captured["body"]["response_format"]["type"],
                         "json_schema")
        self.assertEqual(analysis.parse_snapshot(content).why_goal,
                         "Fix the login bug")

    def test_reported_usage_is_counted(self):
        analysis.USAGE.reset()
        self.cfg.llm_backend = "ollama"
        self.cfg.llm_base_url = "http://127.0.0.1:11434/v1"
        self.cfg.llm_model = "gemma3:1b"
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(
                            VALID,
                            usage={"prompt_tokens": 1200,
                                   "completion_tokens": 300},
                        )):
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        usage = analysis.USAGE.snapshot()
        self.assertEqual(usage["input"], 1200)
        self.assertEqual(usage["output"], 300)
        self.assertEqual(usage["total"], 1500)
        self.assertFalse(usage["estimated"])

    def test_deepseek_request_uses_its_own_url_model_and_key(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"},
                             clear=False):
            _content, captured = self.captured_chat(
                llm_backend="deepseek",
                llm_base_url="https://api.deepseek.com",
                llm_model="deepseek-flash",
                llm_api_key="",
                llm_api_key_env="DEEPSEEK_API_KEY",
            )
        self.assertEqual(
            captured["url"], "https://api.deepseek.com/chat/completions"
        )
        self.assertEqual(captured["body"]["model"], "deepseek-flash")
        self.assertEqual(captured["auth"], "Bearer sk-test")

    def test_explicit_key_wins_over_the_named_env(self):
        _content, captured = self.captured_chat(
            llm_backend="deepseek",
            llm_base_url="https://api.deepseek.com",
            llm_model="deepseek-v4-pro",
            llm_api_key="explicit",
            llm_api_key_env="DEEPSEEK_API_KEY",
        )
        self.assertEqual(captured["auth"], "Bearer explicit")

    def test_deepseek_without_a_key_fails_before_the_request(self):
        self.cfg.llm_backend = "deepseek"
        self.cfg.llm_base_url = "https://api.deepseek.com"
        self.cfg.llm_api_key = ""
        self.cfg.llm_api_key_env = "DEEPSEEK_API_KEY"
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            with mock.patch("urllib.request.urlopen") as urlopen:
                with self.assertRaises(analysis.LLMUnavailable) as caught:
                    analysis._chat(
                        self.cfg, [{"role": "user", "content": "hi"}]
                    )
        self.assertIn("DEEPSEEK_API_KEY is not set", str(caught.exception))
        urlopen.assert_not_called()

    def test_deepseek_rejecting_schema_gets_the_relaxed_retry(self):
        bodies = []

        def fake_urlopen(request, timeout=None):
            bodies.append(json.loads(request.data.decode("utf-8")))
            if len(bodies) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 400, "bad request", {}, None
                )
            return FakeResponse(VALID)

        self.cfg.llm_backend = "deepseek"
        self.cfg.llm_base_url = "https://api.deepseek.com"
        self.cfg.llm_model = "deepseek-flash"
        self.cfg.llm_api_key = "sk-test"
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            content = analysis._chat(
                self.cfg, [{"role": "user", "content": "hi"}]
            )
        self.assertEqual(len(bodies), 2)
        self.assertIn("response_format", bodies[0])
        self.assertNotIn("response_format", bodies[1])
        self.assertIn("Fix the login bug", content)


class OpenCodeBackendTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "opencode"
        self.cfg.llm_model = "opencode-go/deepseek-v4.1-flash"

    def fake_binary(self, stdout="", stderr="", code=0, sleep=0.0,
                    args_file=None):
        path = self.tmp / "fake-opencode"
        lines = ["#!/usr/bin/env python3", "import json, sys, time"]
        if args_file is not None:
            lines.append(
                f"open({str(args_file)!r}, 'w').write(json.dumps(sys.argv[1:]))"
            )
        if sleep:
            lines.append(f"time.sleep({sleep})")
        if stdout:
            lines.append(f"sys.stdout.write({stdout!r})")
        if stderr:
            lines.append(f"sys.stderr.write({stderr!r})")
        lines.append(f"sys.exit({code})")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o755)
        self.cfg.opencode_bin = str(path)
        return path

    def jsonl(self, text: str) -> str:
        return "\n".join([
            json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
            json.dumps({"type": "text",
                        "part": {"type": "text", "text": text[:5]}}),
            json.dumps({"type": "text",
                        "part": {"type": "text", "text": text[5:]}}),
            json.dumps({"type": "step_finish",
                        "part": {"type": "step-finish"}}),
        ]) + "\n"

    def test_jsonl_text_parts_are_concatenated(self):
        self.fake_binary(stdout=self.jsonl('{"why_goal":"x"}'))
        content = analysis._chat(
            self.cfg, [{"role": "user", "content": "hi"}]
        )
        self.assertEqual(content, '{"why_goal":"x"}')

    def test_command_is_archived_and_tagged_for_session_lists(self):
        args_file = self.tmp / "args.json"
        self.fake_binary(stdout=self.jsonl('{"why_goal":"x"}'),
                         args_file=args_file)
        analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        args = json.loads(args_file.read_text())
        self.assertEqual(args[0], "run")
        self.assertIn("--archived", args)
        self.assertEqual(args[args.index("--title") + 1], "pase summary")

    def test_step_finish_tokens_are_counted(self):
        analysis.USAGE.reset()
        lines = [
            json.dumps({"type": "text",
                        "part": {"type": "text", "text": VALID}}),
            json.dumps({"type": "step_finish",
                        "part": {"type": "step-finish",
                                 "tokens": {"input": 1234, "output": 321}}}),
        ]
        self.fake_binary(stdout="\n".join(lines) + "\n")
        analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        usage = analysis.USAGE.snapshot()
        self.assertEqual((usage["input"], usage["output"]), (1234, 321))
        self.assertFalse(usage["estimated"])

    def test_missing_usage_falls_back_to_an_estimate(self):
        analysis.USAGE.reset()
        self.fake_binary(stdout=self.jsonl(VALID))
        analysis._chat(self.cfg, [{"role": "user", "content": "x" * 400}])
        usage = analysis.USAGE.snapshot()
        self.assertGreater(usage["total"], 0)
        self.assertTrue(usage["estimated"])

    def test_command_shape_uses_archived_and_no_shell(self):
        args_file = self.tmp / "args.json"
        marker = self.tmp / "injected"
        payload = f'; touch {marker}; echo "$(touch {marker})"'
        self.fake_binary(stdout=self.jsonl(VALID), args_file=args_file)

        content = analysis._chat(self.cfg, [
            {"role": "system", "content": "system instructions"},
            {"role": "user", "content": "digest " + payload},
        ])
        self.assertIn("Fix the login bug", content)
        args = json.loads(args_file.read_text())
        self.assertEqual(args[0], "run")
        self.assertIn("--format", args)
        self.assertEqual(args[args.index("--format") + 1], "json")
        self.assertIn("--archived", args)
        self.assertEqual(args[args.index("--model") + 1],
                         self.cfg.llm_model)
        prompt = args[-1]
        self.assertTrue(prompt.startswith(
            "Do not use tools. Return only the requested JSON."
        ))
        self.assertIn("system instructions", prompt)
        self.assertIn(payload, prompt)  # one argv element, never a shell
        self.assertFalse(marker.exists())

    def test_non_zero_exit_includes_the_stderr_tail(self):
        self.fake_binary(
            stderr="provider exploded\nsecond line\n",
            code=3,
        )
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        message = str(caught.exception)
        self.assertIn("3", message)
        self.assertIn("provider exploded", message)

    def test_empty_text_is_invalid(self):
        self.fake_binary(stdout=json.dumps({
            "type": "step_start", "part": {"type": "step-start"},
        }) + "\n")
        with self.assertRaises(analysis.LLMInvalid):
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])

    def test_timeout_is_reported(self):
        self.cfg.llm_timeout = 0.2
        self.fake_binary(sleep=5, stdout=self.jsonl(VALID))
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("timed out", str(caught.exception))

    def test_missing_binary_is_reported(self):
        self.cfg.opencode_bin = str(self.tmp / "does-not-exist")
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("not found", str(caught.exception))

    def test_unknown_backend_is_a_clear_error(self):
        self.cfg.llm_backend = "mystery"
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("unknown llm backend", str(caught.exception))


def pi_jsonl(text: str, usage: dict | None = None,
             thinking: str = "") -> str:
    """A minimal pi ``--mode json`` stream ending with one assistant message."""
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
    }
    if usage is not None:
        message["usage"] = usage
    lines = [
        {"type": "session", "id": "sess-1"},
        {"type": "agent_start"},
        {"type": "turn_start"},
    ]
    if thinking:
        lines.append({"type": "message_end", "message": {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": thinking}],
        }})
    lines.extend([
        {"type": "message_end", "message": message},
        {"type": "turn_end", "message": message},
        {"type": "agent_end", "messages": [message]},
    ])
    return "\n".join(json.dumps(event) for event in lines) + "\n"


class PiBackendTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "pi"
        self.cfg.llm_model = "opencode-go/deepseek-v4.1-flash"

    def fake_binary(self, stdout="", stderr="", code=0, sleep=0.0,
                    args_file=None):
        path = self.tmp / "fake-pi"
        lines = ["#!/usr/bin/env python3", "import json, sys, time"]
        if args_file is not None:
            lines.append(
                f"open({str(args_file)!r}, 'w').write(json.dumps(sys.argv[1:]))"
            )
        if sleep:
            lines.append(f"time.sleep({sleep})")
        if stdout:
            lines.append(f"sys.stdout.write({stdout!r})")
        if stderr:
            lines.append(f"sys.stderr.write({stderr!r})")
        lines.append(f"sys.exit({code})")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o755)
        self.cfg.pi_bin = str(path)
        return path

    def test_text_is_read_from_the_assistant_message(self):
        self.fake_binary(stdout=pi_jsonl('{"why_goal":"x"}', thinking="hmm"))
        content = analysis._chat(
            self.cfg, [{"role": "user", "content": "hi"}]
        )
        self.assertEqual(content, '{"why_goal":"x"}')

    def test_usage_is_counted(self):
        analysis.USAGE.reset()
        self.fake_binary(stdout=pi_jsonl(
            VALID, usage={"input": 1234, "output": 321}
        ))
        analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        usage = analysis.USAGE.snapshot()
        self.assertEqual((usage["input"], usage["output"]), (1234, 321))
        self.assertFalse(usage["estimated"])

    def test_missing_usage_falls_back_to_an_estimate(self):
        analysis.USAGE.reset()
        self.fake_binary(stdout=pi_jsonl(VALID))
        analysis._chat(self.cfg, [{"role": "user", "content": "x" * 400}])
        usage = analysis.USAGE.snapshot()
        self.assertGreater(usage["total"], 0)
        self.assertTrue(usage["estimated"])

    def test_command_is_ephemeral_and_tool_free(self):
        args_file = self.tmp / "args.json"
        marker = self.tmp / "injected"
        payload = f'; touch {marker}; echo "$(touch {marker})"'
        self.fake_binary(stdout=pi_jsonl(VALID), args_file=args_file)

        content = analysis._chat(self.cfg, [
            {"role": "system", "content": "system instructions"},
            {"role": "user", "content": "digest " + payload},
        ])
        self.assertIn("Fix the login bug", content)
        args = json.loads(args_file.read_text())
        self.assertEqual(args[0], "-p")
        self.assertEqual(args[args.index("--mode") + 1], "json")
        self.assertIn("--no-session", args)
        self.assertIn("--no-tools", args)
        self.assertIn("--no-mcp", args)
        self.assertIn("--no-context-files", args)
        self.assertEqual(args[args.index("--name") + 1], "pase summary")
        self.assertEqual(args[args.index("--model") + 1],
                         self.cfg.llm_model)
        prompt = args[-1]
        self.assertTrue(prompt.startswith(
            "Do not use tools. Return only the requested JSON."
        ))
        self.assertIn("system instructions", prompt)
        self.assertIn(payload, prompt)  # one argv element, never a shell
        self.assertFalse(marker.exists())

    def test_non_zero_exit_includes_the_stderr_tail(self):
        self.fake_binary(stderr="provider exploded\nsecond line\n", code=3)
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        message = str(caught.exception)
        self.assertIn("3", message)
        self.assertIn("provider exploded", message)

    def test_empty_text_is_invalid(self):
        self.fake_binary(stdout=pi_jsonl(""))
        with self.assertRaises(analysis.LLMInvalid):
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])

    def test_timeout_is_reported(self):
        self.cfg.llm_timeout = 0.2
        self.fake_binary(sleep=5, stdout=pi_jsonl(VALID))
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("timed out", str(caught.exception))

    def test_missing_binary_is_reported(self):
        self.cfg.pi_bin = str(self.tmp / "does-not-exist")
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("not found", str(caught.exception))

    def test_empty_pi_bin_is_a_clear_error(self):
        self.cfg.pi_bin = ""
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("pi_bin is empty", str(caught.exception))


class PiPreferenceTest(PaseTest):
    def setUp(self):
        super().setUp()
        self.cfg.no_llm = False
        self.cfg.llm_backend = "opencode"
        self.cfg.llm_model = "opencode-go/deepseek-v4.1-flash"
        self.cfg.prefer_pi = True

    def fake_pi(self, text: str = VALID):
        path = self.tmp / "fake-pi"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"print(json.dumps({{'type': 'message_end', 'message': "
            f"{{'role': 'assistant', 'content': [{{'type': 'text', "
            f"'text': {text!r}}}]}}}}))\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        self.cfg.pi_bin = str(path)
        return path

    def test_installed_pi_stands_in_for_opencode(self):
        self.fake_pi()
        self.cfg.opencode_bin = str(self.tmp / "does-not-exist")
        self.assertEqual(analysis.effective_backend(self.cfg), "pi")
        analysis.preflight(self.cfg)  # must not demand the opencode binary
        content = analysis._chat(
            self.cfg, [{"role": "user", "content": "hi"}]
        )
        self.assertIn("Fix the login bug", content)

    def test_prefer_pi_false_keeps_opencode(self):
        self.fake_pi()
        self.cfg.prefer_pi = False
        self.cfg.opencode_bin = str(self.tmp / "does-not-exist")
        self.assertEqual(analysis.effective_backend(self.cfg), "opencode")
        with self.assertRaises(analysis.LLMUnavailable) as caught:
            analysis._chat(self.cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("opencode", str(caught.exception))

    def test_missing_pi_binary_keeps_opencode(self):
        self.cfg.pi_bin = str(self.tmp / "does-not-exist")
        self.assertEqual(analysis.effective_backend(self.cfg), "opencode")

