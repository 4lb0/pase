import os
from unittest import mock

from pase import config

from helpers import PaseTest


class ConfigTest(PaseTest):
    def test_defaults_match_ollama_setup(self):
        with mock.patch.dict(os.environ, {
            "PASE_LLM_MODEL": "",
            "PASE_LLM_BASE_URL": "",
            "PASE_LLM_API_KEY": "",
            "PASE_MAX_DIGEST_CHARS": "",
            "PASE_NO_LLM": "",
        }):
            cfg = config.load_config(self.tmp / "none.toml")
        self.assertEqual(cfg.llm_base_url, "http://127.0.0.1:11434/v1")
        self.assertEqual(cfg.llm_model, "gemma3:1b")
        self.assertEqual(cfg.llm_api_key, "ollama")
        self.assertEqual(cfg.llm_timeout, 60)
        self.assertEqual(cfg.max_digest_chars, 6000)
        self.assertFalse(cfg.no_llm)
        self.assertEqual(cfg.watch_interval, 120)
        self.assertTrue(cfg.only_checkpointed)
        self.assertEqual(cfg.max_rows, 5)
        self.assertFalse(cfg.sync_auto_items)
        self.assertFalse(cfg.sync_auto_analyze)
        self.assertTrue(cfg.live_auto_analyze)
        self.assertTrue(cfg.live_auto_analyze_working)
        self.assertEqual(cfg.live_summary_batch, 5)

    def test_live_summary_batch_config_and_env(self):
        path = self.tmp / "live.toml"
        path.write_text("[live]\nsummary_batch = 3\n")
        cfg = config.load_config(path)
        self.assertEqual(cfg.live_summary_batch, 3)

        with mock.patch.dict(os.environ, {"PASE_LIVE_SUMMARY_BATCH": "7"}):
            cfg = config.load_config(path)
        self.assertEqual(cfg.live_summary_batch, 7)

        path.write_text("[live]\nsummary_batch = 0\n")
        cfg = config.load_config(path)
        self.assertEqual(cfg.live_summary_batch, 1)

    def test_live_auto_analyze_config_and_env(self):
        path = self.tmp / "live.toml"
        path.write_text(
            "[live]\nauto_analyze = false\nauto_analyze_working = false\n"
        )
        cfg = config.load_config(path)
        self.assertFalse(cfg.live_auto_analyze)
        self.assertFalse(cfg.live_auto_analyze_working)

        with mock.patch.dict(os.environ, {
            "PASE_LIVE_AUTO_ANALYZE": "1",
            "PASE_LIVE_AUTO_ANALYZE_WORKING": "0",
        }):
            cfg = config.load_config(path)
        self.assertTrue(cfg.live_auto_analyze)
        self.assertFalse(cfg.live_auto_analyze_working)

    def test_toml_shape_and_env_override(self):
        path = self.tmp / "config.toml"
        path.write_text(
            "[llm]\n"
            'base_url = "http://example:1234/v1"\n'
            'model = "file-model"\n'
            'api_key = "file-key"\n'
            "timeout = 7\n"
            "max_digest_chars = 1234\n"
            "enabled = false\n"
            "[sync]\n"
            "watch_interval = 9\n"
            "auto_items = true\n"
            "auto_analyze = true\n"
            "[inbox]\n"
            "hide_working = false\n"
            "only_checkpointed = false\n"
            "max_rows = 3\n"
        )
        with mock.patch.dict(os.environ, {
            "PASE_LLM_MODEL": "",
            "PASE_LLM_BASE_URL": "",
            "PASE_LLM_API_KEY": "",
            "PASE_LLM_TIMEOUT": "",
            "PASE_MAX_DIGEST_CHARS": "",
            "PASE_NO_LLM": "",
        }):
            cfg = config.load_config(path)
        self.assertEqual(cfg.llm_model, "file-model")
        self.assertEqual(cfg.llm_base_url, "http://example:1234/v1")
        self.assertEqual(cfg.llm_timeout, 7.0)
        self.assertEqual(cfg.max_digest_chars, 1234)
        self.assertTrue(cfg.no_llm)
        self.assertEqual(cfg.watch_interval, 9)
        self.assertFalse(cfg.hide_working)
        self.assertTrue(cfg.sync_auto_items)
        self.assertTrue(cfg.sync_auto_analyze)
        self.assertFalse(cfg.only_checkpointed)
        self.assertEqual(cfg.max_rows, 3)

        with mock.patch.dict(os.environ, {
            "PASE_LLM_MODEL": "env-model",
            "PASE_MAX_DIGEST_CHARS": "4321",
            "PASE_NO_LLM": "0",
        }):
            cfg = config.load_config(path)
        self.assertEqual(cfg.llm_model, "env-model")
        self.assertEqual(cfg.max_digest_chars, 4321)
        self.assertFalse(cfg.no_llm)

    def test_missing_and_broken_config_is_ignored(self):
        broken = self.tmp / "broken.toml"
        broken.write_text("this is not toml ===")
        cfg = config.load_config(broken)
        self.assertEqual(cfg.llm_model, "test-model")  # env from the test harness

    def test_db_env_override(self):
        cfg = config.load_config(self.tmp / "none.toml")
        self.assertEqual(str(cfg.db_path), os.environ["PASE_DB"])

    def test_v2_env_overrides(self):
        with mock.patch.dict(os.environ, {
            "PASE_ONLY_CHECKPOINTED": "0",
            "PASE_MAX_ROWS": "2",
            "PASE_SYNC_AUTO_ITEMS": "1",
            "PASE_SYNC_AUTO_ANALYZE": "1",
        }):
            cfg = config.load_config(self.tmp / "none.toml")
        self.assertFalse(cfg.only_checkpointed)
        self.assertEqual(cfg.max_rows, 2)
        self.assertTrue(cfg.sync_auto_items)
        self.assertTrue(cfg.sync_auto_analyze)

    def test_wrong_typed_values_raise_config_error(self):
        cases = [
            '[llm]\ntimeout = "abc"\n',
            '[sync]\nwatch_interval = "soon"\n',
            '[llm]\nmax_digest_chars = "lots"\n',
            '[llm]\nmax_attempts = "many"\n',
            'llm = "not-a-table"\n',
        ]
        for index, text in enumerate(cases):
            path = self.tmp / f"bad-{index}.toml"
            path.write_text(text)
            with self.assertRaises(config.ConfigError):
                config.load_config(path)
