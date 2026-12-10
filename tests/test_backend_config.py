"""Backend selection in config: defaults, env precedence and --backend."""

import os
from unittest import mock

from pase import config

from helpers import PaseTest

CLEAR_LLM_ENV = {
    "PASE_LLM_BACKEND": "",
    "PASE_LLM_MODEL": "",
    "PASE_LLM_BASE_URL": "",
    "PASE_LLM_API_KEY": "",
    "PASE_NO_LLM": "",
    "DEEPSEEK_API_KEY": "",
}


class BackendConfigTest(PaseTest):
    def load(self, text: str = ""):
        path = self.tmp / "backend.toml"
        path.write_text(text)
        return config.load_config(path)

    def test_default_backend_is_ollama(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load()
        self.assertEqual(cfg.llm_backend, "ollama")
        self.assertEqual(cfg.llm_base_url, "http://127.0.0.1:11434/v1")
        self.assertEqual(cfg.llm_model, "gemma3:1b")
        self.assertEqual(cfg.llm_api_key, "ollama")
        self.assertEqual(cfg.opencode_bin, "opencode")
        self.assertEqual(cfg.pi_bin, "pi")
        self.assertTrue(cfg.prefer_pi)

    def test_deepseek_block_supplies_defaults_and_env_key(self):
        with mock.patch.dict(
            os.environ, {**CLEAR_LLM_ENV, "DEEPSEEK_API_KEY": "sk-file"}
        ):
            cfg = self.load('[llm]\nbackend = "deepseek"\n')
        self.assertEqual(cfg.llm_backend, "deepseek")
        self.assertEqual(cfg.llm_base_url, "https://api.deepseek.com")
        self.assertEqual(cfg.llm_model, "deepseek-flash")
        self.assertEqual(cfg.llm_api_key_env, "DEEPSEEK_API_KEY")
        self.assertEqual(cfg.llm_api_key, "sk-file")

    def test_explicit_model_and_key_win(self):
        with mock.patch.dict(
            os.environ, {**CLEAR_LLM_ENV, "DEEPSEEK_API_KEY": "sk-env"}
        ):
            cfg = self.load(
                '[llm]\nbackend = "deepseek"\n'
                'model = "deepseek-v4-pro"\n'
                'api_key = "sk-file"\n'
            )
        self.assertEqual(cfg.llm_model, "deepseek-v4-pro")
        self.assertEqual(cfg.llm_api_key, "sk-file")

    def test_env_backend_switches_model_and_base_url(self):
        with mock.patch.dict(os.environ, {
            **CLEAR_LLM_ENV,
            "PASE_LLM_BACKEND": "deepseek",
            "DEEPSEEK_API_KEY": "sk-env",
        }):
            cfg = self.load(
                '[llm]\nbackend = "ollama"\nmodel = "gemma3:1b"\n'
                'base_url = "http://127.0.0.1:11434/v1"\n'
            )
        self.assertEqual(cfg.llm_backend, "deepseek")
        self.assertEqual(cfg.llm_base_url, "https://api.deepseek.com")
        self.assertEqual(cfg.llm_model, "deepseek-flash")
        self.assertEqual(cfg.llm_api_key, "sk-env")

    def test_env_model_and_key_win_over_the_file(self):
        with mock.patch.dict(os.environ, {
            **CLEAR_LLM_ENV,
            "PASE_LLM_MODEL": "env-model",
            "PASE_LLM_BASE_URL": "http://env:1/v1",
            "PASE_LLM_API_KEY": "env-key",
        }):
            cfg = self.load(
                '[llm]\nbase_url = "http://file:1/v1"\n'
                'model = "file-model"\napi_key = "file-key"\n'
            )
        self.assertEqual(cfg.llm_model, "env-model")
        self.assertEqual(cfg.llm_base_url, "http://env:1/v1")
        self.assertEqual(cfg.llm_api_key, "env-key")

    def test_opencode_defaults_and_binary(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load(
                '[llm]\nbackend = "opencode"\n'
                'opencode_bin = "/opt/bin/opencode"\n'
            )
        self.assertEqual(cfg.llm_model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(cfg.opencode_bin, "/opt/bin/opencode")
        self.assertEqual(cfg.llm_api_key, "")

    def test_pi_defaults_and_binary(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load(
                '[llm]\nbackend = "pi"\n'
                'pi_bin = "/opt/bin/pi"\n'
                'prefer_pi = false\n'
            )
        self.assertEqual(cfg.llm_model, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(cfg.pi_bin, "/opt/bin/pi")
        self.assertFalse(cfg.prefer_pi)
        self.assertEqual(cfg.llm_api_key, "")

    def test_unknown_backend_is_a_config_error(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            with self.assertRaises(config.ConfigError):
                self.load('[llm]\nbackend = "mystery"\n')

    def test_override_backend_switches_its_defaults(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load()
        config.override_backend(cfg, "deepseek")
        self.assertEqual(cfg.llm_backend, "deepseek")
        self.assertEqual(cfg.llm_base_url, "https://api.deepseek.com")
        self.assertEqual(cfg.llm_model, "deepseek-flash")
        self.assertEqual(cfg.llm_api_key, "")
        self.assertEqual(cfg.llm_api_key_env, "DEEPSEEK_API_KEY")

        config.override_backend(cfg, "opencode", "deepseek/deepseek-v4-pro")
        self.assertEqual(cfg.llm_backend, "opencode")
        self.assertEqual(cfg.llm_model, "deepseek/deepseek-v4-pro")

    def test_override_model_only_keeps_the_backend(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load()
        config.override_backend(cfg, None, "gemma3-8k")
        self.assertEqual(cfg.llm_backend, "ollama")
        self.assertEqual(cfg.llm_model, "gemma3-8k")
        self.assertEqual(cfg.llm_api_key, "ollama")

    def test_disabled_llm_still_loads(self):
        with mock.patch.dict(os.environ, CLEAR_LLM_ENV):
            cfg = self.load('[llm]\nenabled = false\n')
        self.assertTrue(cfg.no_llm)
