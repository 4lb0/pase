"""Configuration loading.

Precedence: environment variables > ``~/.config/pase/config.toml`` > defaults.
No config file is required: PASE works out of the box without an LLM.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DB = "~/.local/share/pase/state.db"
DEFAULT_CONFIG = "~/.config/pase/config.toml"

_TRUTHY = {"1", "true", "yes", "on"}

# Every backend is reachable through the same ``analysis._chat`` entry point.
# ``ollama`` is the default and also covers any generic OpenAI-compatible
# endpoint; ``deepseek`` is the hosted OpenAI-compatible API; ``opencode``
# shells out to the OpenCode CLI; ``pi`` shells out to the pi CLI.
BACKEND_DEFAULTS = {
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "gemma3:1b",
        "api_key": "ollama",
        "api_key_env": "",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        # ``deepseek-v4-pro`` is also valid.
        "model": "deepseek-flash",
        "api_key": "",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "opencode": {
        "base_url": "",
        "model": "opencode-go/deepseek-v4.1-flash",
        "api_key": "",
        "api_key_env": "",
    },
    "pi": {
        "base_url": "",
        "model": "opencode-go/deepseek-v4.1-flash",
        "api_key": "",
        "api_key_env": "",
    },
}
BACKENDS = tuple(BACKEND_DEFAULTS)


class ConfigError(ValueError):
    """The config file exists but a value has the wrong type/shape."""


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in _TRUTHY


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@dataclass
class Config:
    db_path: Path = Path(DEFAULT_DB).expanduser()
    config_path: Path = Path(DEFAULT_CONFIG).expanduser()

    # LLM
    llm_backend: str = "ollama"
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_model: str = "gemma3:1b"
    llm_api_key: str = "ollama"
    llm_api_key_env: str = ""
    opencode_bin: str = "opencode"
    pi_bin: str = "pi"
    # ``pi -p --no-session`` never records a session, unlike OpenCode's
    # ``--archived`` runs, which still sync to the mobile app. When both CLIs
    # are installed, prefer pi for the ``opencode`` backend.
    prefer_pi: bool = True
    llm_timeout: float = 60.0
    no_llm: bool = False
    llm_retry_seconds: int = 300
    llm_max_attempts: int = 5

    # Discovery
    sessions_ls: str | None = None
    claude_dir: str = "~/.claude/projects"
    opencode_db: str = "~/.local/share/opencode/opencode.db"
    pi_dir: str = "~/.pi/agent/sessions"

    # Behaviour
    watch_interval: int = 120
    max_digest_chars: int = 6000
    hide_working: bool = True
    only_checkpointed: bool = True
    max_rows: int = 5
    sync_auto_items: bool = False
    sync_auto_analyze: bool = False
    sync_analyze_on_invocation: bool = False
    # Live-tab background analysis: fill missing/stale session briefs while the
    # TUI is open. ``auto_analyze_working`` also includes a working session that
    # has never been analyzed (once; a stale working brief waits until it stops).
    live_auto_analyze: bool = True
    live_auto_analyze_working: bool = True
    # How many of the oldest pending sessions one TUI/CLI open summarizes.
    live_summary_batch: int = 5
    color: bool = True

    planner_prompt: str = ""
    extra: dict = field(default_factory=dict)


def config_path() -> Path:
    raw = os.environ.get("PASE_CONFIG")
    return Path(raw).expanduser() if raw else Path(DEFAULT_CONFIG).expanduser()


def normalize_backend(value: str | None) -> str:
    """Return a known backend name or raise ``ConfigError``."""
    backend = (value or "ollama").strip().lower()
    if backend not in BACKEND_DEFAULTS:
        raise ConfigError(
            f"unknown llm backend {value!r} "
            "(use ollama, deepseek, opencode or pi)"
        )
    return backend


def backend_defaults(backend: str | None) -> dict:
    return dict(BACKEND_DEFAULTS[normalize_backend(backend)])


def resolve_api_key(backend: str, explicit: str = "",
                    api_key_env: str = "") -> str:
    """Explicit key > named env var > backend fallback.

    ``PASE_LLM_API_KEY`` and ``[llm] api_key`` are already folded into
    ``explicit`` by ``load_config``. The env var is consulted at call time too,
    so a key exported after config load still works.
    """
    backend = normalize_backend(backend)
    if (explicit or "").strip():
        return explicit.strip()
    env_name = (api_key_env
                or BACKEND_DEFAULTS[backend]["api_key_env"]).strip()
    if env_name:
        value = os.environ.get(env_name, "")
        if value.strip():
            return value.strip()
    return BACKEND_DEFAULTS[backend]["api_key"]


def override_backend(cfg: Config, backend: str | None = None,
                     model: str | None = None) -> Config:
    """Apply a per-run ``--backend`` / ``--model`` override in place.

    Switching backend also switches its base URL, model and key source unless
    ``model`` is given explicitly. This keeps ``pase analyze --backend deepseek``
    from sending Ollama's ``gemma3:1b`` model name to the hosted API.
    """
    if not backend and not model:
        return cfg
    current = normalize_backend(getattr(cfg, "llm_backend", "ollama"))
    target = normalize_backend(backend) if backend else current
    if target != current:
        defaults = BACKEND_DEFAULTS[target]
        cfg.llm_backend = target
        cfg.llm_base_url = defaults["base_url"]
        cfg.llm_model = model or defaults["model"]
        env_key = (os.environ.get("PASE_LLM_API_KEY") or "").strip()
        cfg.llm_api_key = resolve_api_key(
            target, env_key, defaults["api_key_env"]
        )
        cfg.llm_api_key_env = defaults["api_key_env"]
    elif model:
        cfg.llm_model = model
    return cfg


def _load_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config(path: str | Path | None = None) -> Config:
    path = Path(path).expanduser() if path else config_path()
    data = _load_toml(path)

    try:
        llm = data.get("llm") or {}
        discovery = data.get("discovery") or {}
        sync = data.get("sync") or {}
        digest = data.get("digest") or {}
        inbox = data.get("inbox") or {}
        ui = data.get("ui") or {}
        live_cfg = data.get("live") or {}

        # Backend selection. An environment override means the file's model /
        # base_url / key belong to the old backend, so the new backend's
        # defaults win unless PASE_LLM_MODEL / PASE_LLM_BASE_URL are also set.
        env_backend = (os.environ.get("PASE_LLM_BACKEND") or "").strip()
        file_backend = str(llm.get("backend") or "").strip()
        backend = normalize_backend(env_backend or file_backend or "ollama")
        switched = bool(env_backend) and (
            normalize_backend(env_backend)
            != normalize_backend(file_backend or "ollama")
        )
        defaults = BACKEND_DEFAULTS[backend]

        env_model = os.environ.get("PASE_LLM_MODEL") or ""
        env_base = os.environ.get("PASE_LLM_BASE_URL") or ""
        env_key = os.environ.get("PASE_LLM_API_KEY") or ""
        file_model = str(llm.get("model") or "").strip()
        file_base = str(llm.get("base_url") or "").strip()
        file_key = str(llm.get("api_key") or "")
        api_key_env = (
            str(llm.get("api_key_env") or "").strip()
            or defaults["api_key_env"]
        )
        explicit_key = env_key or ("" if switched else file_key)
        api_key = (
            explicit_key
            or (os.environ.get(api_key_env, "") if api_key_env else "")
            or defaults["api_key"]
        )

        cfg = Config(
            db_path=Path(data.get("db") or DEFAULT_DB).expanduser(),
            config_path=path,
            llm_backend=backend,
            llm_base_url=(
                env_base
                or ("" if switched else file_base)
                or defaults["base_url"]
            ),
            llm_model=(
                env_model
                or ("" if switched else file_model)
                or defaults["model"]
            ),
            llm_api_key=api_key,
            llm_api_key_env=api_key_env,
            opencode_bin=str(llm.get("opencode_bin") or Config.opencode_bin),
            pi_bin=str(llm.get("pi_bin", Config.pi_bin)),
            prefer_pi=bool(llm.get("prefer_pi", Config.prefer_pi)),
            llm_timeout=float(llm.get("timeout", Config.llm_timeout)),
            no_llm=llm.get("enabled", True) is False,
            llm_retry_seconds=int(
                llm.get("retry_seconds", Config.llm_retry_seconds)
            ),
            llm_max_attempts=int(
                llm.get("max_attempts", Config.llm_max_attempts)
            ),
            sessions_ls=(str(discovery["sessions_ls"])
                         if discovery.get("sessions_ls") else None),
            claude_dir=str(discovery.get("claude_dir", Config.claude_dir)),
            opencode_db=str(discovery.get("opencode_db", Config.opencode_db)),
            pi_dir=str(discovery.get("pi_dir", Config.pi_dir)),
            watch_interval=int(sync.get("watch_interval", Config.watch_interval)),
            sync_analyze_on_invocation=bool(
                sync.get("analyze_on_invocation", Config.sync_analyze_on_invocation)
            ),
            sync_auto_items=bool(
                sync.get("auto_items", Config.sync_auto_items)
            ),
            sync_auto_analyze=bool(
                sync.get("auto_analyze", Config.sync_auto_analyze)
            ),
            max_digest_chars=int(
                llm.get("max_digest_chars",
                        digest.get("max_chars", Config.max_digest_chars))
            ),
            hide_working=bool(inbox.get("hide_working", Config.hide_working)),
            only_checkpointed=bool(
                inbox.get("only_checkpointed", Config.only_checkpointed)
            ),
            max_rows=int(inbox.get("max_rows", Config.max_rows)),
            live_auto_analyze=bool(
                live_cfg.get("auto_analyze", Config.live_auto_analyze)
            ),
            live_auto_analyze_working=bool(
                live_cfg.get(
                    "auto_analyze_working", Config.live_auto_analyze_working
                )
            ),
            live_summary_batch=int(
                live_cfg.get("summary_batch", Config.live_summary_batch)
            ),
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: invalid configuration ({exc})") from None
    if ui.get("color") is False:
        cfg.color = False

    # --- environment overrides -------------------------------------------
    if os.environ.get("PASE_DB"):
        cfg.db_path = Path(os.environ["PASE_DB"]).expanduser()
    if os.environ.get("PASE_SESSIONS_LS"):
        cfg.sessions_ls = os.environ["PASE_SESSIONS_LS"]
    if os.environ.get("PASE_LLM_TIMEOUT"):
        value = _env_float("PASE_LLM_TIMEOUT")
        if value is not None:
            cfg.llm_timeout = value
    if os.environ.get("PASE_LLM_RETRY_SECONDS"):
        value = _env_int("PASE_LLM_RETRY_SECONDS")
        if value is not None:
            cfg.llm_retry_seconds = value
    if os.environ.get("PASE_LLM_MAX_ATTEMPTS"):
        value = _env_int("PASE_LLM_MAX_ATTEMPTS")
        if value is not None:
            cfg.llm_max_attempts = value
    if _env_bool("PASE_NO_LLM") is not None:
        cfg.no_llm = _env_bool("PASE_NO_LLM")  # type: ignore[assignment]
    if os.environ.get("PASE_CLAUDE_DIR"):
        cfg.claude_dir = os.environ["PASE_CLAUDE_DIR"]
    if os.environ.get("PASE_OPENCODE_DB"):
        cfg.opencode_db = os.environ["PASE_OPENCODE_DB"]
    if os.environ.get("PASE_PI_DIR"):
        cfg.pi_dir = os.environ["PASE_PI_DIR"]
    if os.environ.get("PASE_WATCH_INTERVAL"):
        value = _env_int("PASE_WATCH_INTERVAL")
        if value is not None:
            cfg.watch_interval = value
    if os.environ.get("PASE_MAX_DIGEST_CHARS"):
        value = _env_int("PASE_MAX_DIGEST_CHARS")
        if value is not None:
            cfg.max_digest_chars = value
    if _env_bool("PASE_HIDE_WORKING") is not None:
        cfg.hide_working = _env_bool("PASE_HIDE_WORKING")  # type: ignore[assignment]
    if _env_bool("PASE_ONLY_CHECKPOINTED") is not None:
        cfg.only_checkpointed = _env_bool("PASE_ONLY_CHECKPOINTED")  # type: ignore[assignment]
    if os.environ.get("PASE_MAX_ROWS"):
        value = _env_int("PASE_MAX_ROWS")
        if value is not None:
            cfg.max_rows = value
    if _env_bool("PASE_SYNC_AUTO_ITEMS") is not None:
        cfg.sync_auto_items = _env_bool("PASE_SYNC_AUTO_ITEMS")  # type: ignore[assignment]
    if _env_bool("PASE_SYNC_AUTO_ANALYZE") is not None:
        cfg.sync_auto_analyze = _env_bool("PASE_SYNC_AUTO_ANALYZE")  # type: ignore[assignment]
    if _env_bool("PASE_SYNC_ANALYZE") is not None:
        cfg.sync_analyze_on_invocation = _env_bool("PASE_SYNC_ANALYZE")  # type: ignore[assignment]
    if _env_bool("PASE_LIVE_AUTO_ANALYZE") is not None:
        cfg.live_auto_analyze = _env_bool("PASE_LIVE_AUTO_ANALYZE")  # type: ignore[assignment]
    if _env_bool("PASE_LIVE_AUTO_ANALYZE_WORKING") is not None:
        cfg.live_auto_analyze_working = _env_bool("PASE_LIVE_AUTO_ANALYZE_WORKING")  # type: ignore[assignment]
    if os.environ.get("PASE_LIVE_SUMMARY_BATCH"):
        value = _env_int("PASE_LIVE_SUMMARY_BATCH")
        if value is not None:
            cfg.live_summary_batch = value
    if os.environ.get("NO_COLOR") is not None or _env_bool("PASE_COLOR") is False:
        cfg.color = False

    cfg.max_digest_chars = max(200, cfg.max_digest_chars)
    cfg.max_rows = max(1, cfg.max_rows)
    cfg.llm_timeout = max(1.0, cfg.llm_timeout)
    cfg.llm_retry_seconds = max(0, cfg.llm_retry_seconds)
    cfg.llm_max_attempts = max(1, cfg.llm_max_attempts)
    cfg.live_summary_batch = max(1, cfg.live_summary_batch)
    return cfg
