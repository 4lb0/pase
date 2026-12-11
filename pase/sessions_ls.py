"""Discovery adapter around ``sessions-ls --json``.

This module is the only place that knows the sessions-ls wire format. PASE
consumes the extended contract (``cwd``, ``last_activity``, ``transcript``) but
falls back to the legacy shape when those fields are absent. The fallback is
deliberately local: the rest of PASE always receives ``DiscoveredSession``.

Discovery is a subprocess call. Resolution order:

1. ``$PASE_SESSIONS_LS``
2. ``sessions-ls`` on ``PATH``
3. ``./sessions-ls`` at the repository root (``pase/..``)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .config import Config
from .models import DiscoveredSession

DISCOVERY_TIMEOUT = 20


class DiscoveryError(RuntimeError):
    """sessions-ls could not be found or its output was unusable."""


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def find_sessions_ls(cfg: Config) -> str:
    candidates: list[str] = []
    if cfg.sessions_ls:
        candidates.append(cfg.sessions_ls)
    found = shutil.which("sessions-ls")
    if found:
        candidates.append(found)
    candidates.append(str(repo_root() / "sessions-ls"))
    candidates.append("sessions-ls")

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        if not path.is_file():
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
    raise DiscoveryError(
        "sessions-ls not found (set PASE_SESSIONS_LS or put it on PATH)"
    )


def discover(cfg: Config) -> list[DiscoveredSession]:
    binary = find_sessions_ls(cfg)
    try:
        proc = subprocess.run(
            [binary, "--json"],
            capture_output=True,
            text=True,
            timeout=DISCOVERY_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiscoveryError(f"could not run sessions-ls: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise DiscoveryError(
            "sessions-ls exited with %d%s"
            % (proc.returncode, f": {detail[-1]}" if detail else "")
        )
    return parse(proc.stdout, cfg)


def parse(text: str, cfg: Config) -> list[DiscoveredSession]:
    try:
        payload = json.loads(text or "[]")
    except json.JSONDecodeError as exc:
        raise DiscoveryError(f"invalid sessions-ls JSON: {exc}") from exc

    if isinstance(payload, dict):
        payload = payload.get("sessions") or payload.get("agents") or []
    if not isinstance(payload, list):
        raise DiscoveryError("sessions-ls JSON is not a list")

    out: list[DiscoveredSession] = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        parsed = _parse_one(raw, cfg)
        if parsed is not None:
            out.append(parsed)
    return out


def _parse_one(raw: dict, cfg: Config) -> DiscoveredSession | None:
    kind = str(raw.get("kind") or "").strip()
    session_id = str(raw.get("session_id") or "").strip()
    if not kind or not session_id:
        return None

    cwd = str(raw.get("cwd") or raw.get("path") or "").strip()
    status = str(raw.get("status") or "unknown").strip() or "unknown"
    name = str(raw.get("name") or "").strip()
    # PASE's own summarizer runs are tagged; never surface them as live work.
    normalized = " ".join(name.casefold().split())
    if normalized == "pase summary" or normalized.startswith("pase summary "):
        return None

    tmux = raw.get("tmux") if isinstance(raw.get("tmux"), dict) else {}
    target = str(tmux.get("target") or "").strip()
    pane = str(tmux.get("pane") or "").strip()

    last_activity = _number(raw.get("last_activity"))
    if last_activity is None:
        last_activity = _number(raw.get("activity"))
    if last_activity is None:
        active_seconds = _number(raw.get("active_seconds"))
        if active_seconds is not None:
            last_activity = max(0.0, _now() - active_seconds)

    kind_out, path_out = _transcript(raw, kind, session_id, cwd, cfg)

    return DiscoveredSession(
        kind=kind,
        session_id=session_id,
        status=status,
        name=name,
        cwd=cwd,
        last_activity=last_activity,
        confirmed=bool(raw.get("confirmed", True)),
        tmux_target=target,
        tmux_pane=pane,
        transcript_kind=kind_out,
        transcript_path=path_out,
    )


def _transcript(
    raw: dict, kind: str, session_id: str, cwd: str, cfg: Config
) -> tuple[str | None, str | None]:
    ref = raw.get("transcript")
    if isinstance(ref, dict):
        ref_kind = str(ref.get("kind") or "").strip() or None
        ref_path = str(ref.get("path") or "").strip() or None
        if ref_path:
            return ref_kind, os.path.expanduser(ref_path)
    # Legacy sessions-ls: rebuild a handle without touching the rest of PASE.
    if kind == "claude":
        return "jsonl", _claude_transcript(cwd, session_id, cfg)
    if kind == "opencode":
        return "sqlite", os.path.expanduser(cfg.opencode_db)
    return None, None


def _claude_transcript(cwd: str, session_id: str, cfg: Config) -> str | None:
    if not cwd or not session_id:
        return None
    projects = Path(
        os.environ.get("SESSION_LS_CLAUDE_DIR")
        or os.environ.get("PASE_CLAUDE_DIR")
        or cfg.claude_dir
    ).expanduser()

    def munge(path: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "-", path)

    current = os.path.normpath(cwd)
    while True:
        candidate = projects / munge(current) / f"{session_id}.jsonl"
        if candidate.is_file():
            return str(candidate)
        parent = os.path.dirname(current)
        if parent == current or not parent:
            return None
        current = parent


def _number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _now() -> float:
    return time.time()
