"""Read-only discovery of past agent sessions.

``sessions-ls`` only reports agents that are still running in a tmux pane. The
TUI also wants the conversations that are already over, so this module reads
the agents' own stores directly:

* OpenCode's SQLite database (``session_v2``), skipping archived rows, subagent
  children and the throwaway sessions PASE itself creates to write summaries.
* Claude Code's ``~/.claude/projects/<munged-cwd>/*.jsonl`` transcripts.
* pi's ``~/.pi/agent/sessions/--<munged-cwd>--/*.jsonl`` transcripts.

Only metadata is collected here: id, title, cwd, last activity and the
transcript handle. Transcripts are never ingested and no model is called; an
old session is opened in its own agent when the user asks for it.

Nothing in this module writes to disk. Failures are isolated per source: a
missing or locked database simply contributes no rows.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .models import PASE_SESSION_TITLE

DEFAULT_PI_DIR = "~/.pi/agent/sessions"

# How long one discovery result is reused by the TUI. The live list refreshes
# every second; the past list changes slowly.
CACHE_TTL = 60.0

CLAUDE_HEAD_BYTES = 64 * 1024
CLAUDE_TAIL_BYTES = 64 * 1024
PI_HEAD_BYTES = 64 * 1024
PI_TAIL_BYTES = 64 * 1024

# PASE runs its summarizer through the OpenCode/pi CLIs. Those runs used to
# land in the same stores as real sessions, so both the first prompt and the
# title PASE now sets are recognized and skipped.
PASE_TITLE = PASE_SESSION_TITLE
PASE_MARKERS = (
    "do not use tools. return only the requested",
    "you write terse, conservative session handoff notes",
    "you compress coding-session conversations",
    "you are a terse work-continuity analyst",
    "you write a handoff note for an engineer",
)


@dataclass(frozen=True)
class PastSession:
    """Metadata for one conversation that is no longer open in a pane."""

    kind: str
    session_id: str
    title: str = ""
    cwd: str = ""
    last_activity: float | None = None
    transcript_kind: str | None = None
    transcript_path: str | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.session_id}"

    @property
    def project(self) -> str:
        path = (self.cwd or "").rstrip("/")
        return path.rsplit("/", 1)[-1] if path else ""


class HistoryIndex:
    """A short-lived cache around :func:`discover`."""

    def __init__(self, ttl: float = CACHE_TTL) -> None:
        self.ttl = ttl
        self._sessions: list[PastSession] = []
        self._loaded_at = 0.0

    def sessions(self, cfg, now: float | None = None) -> list[PastSession]:
        now = time.time() if now is None else now
        if not self._sessions or now - self._loaded_at >= self.ttl:
            self._sessions = discover(cfg, now=now)
            self._loaded_at = now
        return list(self._sessions)

    def clear(self) -> None:
        self._sessions = []
        self._loaded_at = 0.0


def discover(cfg, now: float | None = None) -> list[PastSession]:
    """Every past session found in the configured agent stores, newest first."""
    rows: list[PastSession] = []
    for source in (_opencode, _claude, _pi):
        try:
            rows.extend(source(cfg))
        except Exception:
            # One unreadable store must never hide the other agents' history.
            continue

    by_key: dict[str, PastSession] = {}
    for row in rows:
        if is_pase_session(row.title):
            continue
        previous = by_key.get(row.key)
        if previous is None or _activity(row) > _activity(previous):
            by_key[row.key] = row
    return sorted(by_key.values(), key=lambda row: (
        -_activity(row), row.key
    ))


def is_pase_session(title: str = "", first_user: str = "",
                    name: str = "") -> bool:
    """Whether *title*/*first_user* belongs to one of PASE's summary runs."""
    for value in (title, name):
        text = " ".join(str(value or "").casefold().split())
        if text == PASE_TITLE or text.startswith(PASE_TITLE + " "):
            return True
    first = " ".join(str(first_user or "").casefold().split())
    if not first:
        return False
    return any(marker in first[:600] for marker in PASE_MARKERS)


# ---------------------------------------------------------------------------
# OpenCode
# ---------------------------------------------------------------------------

def _opencode(cfg) -> list[PastSession]:
    raw_path = _cfg_str(cfg, "opencode_db", "")
    if not raw_path:
        return []
    path = Path(os.path.expanduser(raw_path))
    if not path.is_file():
        return []
    uri = "file:%s?mode=ro" % urllib.parse.quote(str(path.resolve()))
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return []
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=1")
        tables = {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "session_v2" in tables:
            rows = conn.execute(
                "SELECT s.id, s.directory, s.title, s.slug, "
                "s.time_created, s.time_updated, "
                "(SELECT substr(m.data, 1, 240) FROM session_message m "
                " WHERE m.session_id=s.id AND m.type='user' "
                " ORDER BY m.seq LIMIT 1) AS first_user "
                "FROM session_v2 s "
                "WHERE s.parent_id IS NULL AND s.time_archived IS NULL "
                "ORDER BY s.time_updated DESC"
            ).fetchall()
        elif "session" in tables:
            rows = conn.execute(
                "SELECT s.id, s.directory, s.title, s.slug, "
                "s.time_created, s.time_updated, NULL AS first_user "
                "FROM session s "
                "WHERE s.parent_id IS NULL AND s.time_archived IS NULL "
                "ORDER BY s.time_updated DESC"
            ).fetchall()
        else:
            return []
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    out: list[PastSession] = []
    for row in rows:
        first_user = _message_text(row["first_user"])
        title = (
            _clean_title(row["title"])
            or _clean_title(row["slug"])
            or _first_line(first_user)
        )
        if is_pase_session(title, first_user):
            continue
        out.append(PastSession(
            kind="opencode",
            session_id=str(row["id"]),
            title=title,
            cwd=str(row["directory"] or ""),
            last_activity=_epoch(row["time_updated"]),
            transcript_kind="sqlite",
            transcript_path=str(path),
        ))
    return out


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def _claude(cfg) -> list[PastSession]:
    root = Path(os.path.expanduser(
        _cfg_str(cfg, "claude_dir", "~/.claude/projects")
    ))
    if not root.is_dir():
        return []
    out: list[PastSession] = []
    for project in root.iterdir():
        if not project.is_dir():
            continue
        for path in project.glob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            title, first_user, cwd, last_ts = _claude_info(path)
            if is_pase_session(title, first_user):
                continue
            title = title or _first_line(first_user)
            out.append(PastSession(
                kind="claude",
                session_id=path.stem,
                title=title,
                cwd=cwd or _cwd_from_project(project.name),
                last_activity=last_ts or st.st_mtime,
                transcript_kind="jsonl",
                transcript_path=str(path),
            ))
    return out


def _claude_info(path: Path) -> tuple[str, str, str, float]:
    """(ai-title, first user text, cwd, last timestamp) from one transcript."""
    title = ""
    first_user = ""
    cwd = ""
    last_ts = 0.0

    for line in _read_lines(path, CLAUDE_TAIL_BYTES, from_end=True):
        entry = _json(line)
        if not entry:
            continue
        if not last_ts:
            last_ts = _timestamp(entry.get("timestamp"))
        if not cwd and isinstance(entry.get("cwd"), str):
            cwd = entry["cwd"]
        if not title and entry.get("type") == "ai-title":
            title = _clean_title(entry.get("aiTitle"))
        if title and cwd and last_ts:
            break

    if not title or not first_user:
        for line in _read_lines(path, CLAUDE_HEAD_BYTES, from_end=False):
            entry = _json(line)
            if not entry:
                continue
            if isinstance(entry.get("cwd"), str) and entry["cwd"]:
                # The first cwd is where the session started: that directory
                # owns the transcript, so it is the right place to resume.
                cwd = entry["cwd"]
            if not title and entry.get("type") == "ai-title":
                title = _clean_title(entry.get("aiTitle"))
            if not first_user:
                first_user = _claude_user_text(entry)
            if title and first_user and cwd:
                break
    return title, first_user, cwd, last_ts


def _claude_user_text(entry: dict) -> str:
    if entry.get("isMeta") or entry.get("isSidechain"):
        return ""
    if entry.get("type") != "user":
        return ""
    origin = entry.get("origin")
    if isinstance(origin, dict):
        kind = str(origin.get("kind") or "").strip()
        if kind and kind != "human":
            return ""
    message = entry.get("message")
    if not isinstance(message, dict):
        return ""
    return _content_text(message.get("content"))


# ---------------------------------------------------------------------------
# pi
# ---------------------------------------------------------------------------

def _pi(cfg) -> list[PastSession]:
    raw = (
        os.environ.get("PASE_PI_DIR")
        or _cfg_str(cfg, "pi_dir", DEFAULT_PI_DIR)
    )
    root = Path(os.path.expanduser(raw))
    if not root.is_dir():
        return []
    out: list[PastSession] = []
    for project in root.iterdir():
        if not project.is_dir():
            continue
        for path in project.glob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            sid, title, first_user, cwd, last_ts = _pi_info(path, st)
            if is_pase_session(title, first_user):
                continue
            out.append(PastSession(
                kind="pi",
                session_id=sid,
                title=title or _first_line(first_user),
                cwd=cwd or _cwd_from_pi_project(project.name),
                last_activity=last_ts or st.st_mtime,
                transcript_kind="jsonl",
                transcript_path=str(path),
            ))
    return out


def _pi_info(path: Path, st: os.stat_result) -> tuple[str, str, str, str, float]:
    """(id, name, first user text, cwd, last timestamp) from a pi transcript."""
    sid = ""
    name = ""
    first_user = ""
    cwd = ""
    last_ts = 0.0

    for line in _read_lines(path, PI_HEAD_BYTES, from_end=False):
        entry = _json(line)
        if not entry:
            continue
        etype = entry.get("type")
        if etype == "session" and not sid:
            sid = str(entry.get("id") or "")
            cwd = str(entry.get("cwd") or "")
        elif etype == "session_info" and not name:
            name = _clean_title(entry.get("name"))
        elif etype == "message" and not first_user:
            message = entry.get("message")
            if isinstance(message, dict) and message.get("role") == "user":
                first_user = _content_text(message.get("content"))
        if sid and name and first_user:
            break

    for line in _read_lines(path, PI_TAIL_BYTES, from_end=True):
        entry = _json(line)
        if not entry:
            continue
        if not last_ts:
            last_ts = _timestamp(entry.get("timestamp"))
        if entry.get("type") == "session_info" and not name:
            name = _clean_title(entry.get("name"))
        if last_ts and name:
            break

    if not sid:
        stem = path.stem
        sid = stem.split("_", 1)[-1] if "_" in stem else stem
    return sid, name, first_user, cwd, last_ts


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _activity(row: PastSession) -> float:
    try:
        return float(row.last_activity or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _cfg_str(cfg, attr: str, default: str) -> str:
    value = getattr(cfg, attr, default)
    return value.strip() if isinstance(value, str) and value.strip() else default


def _epoch(value) -> float | None:
    """OpenCode stores milliseconds."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    number /= 1000.0
    return number or None


def _timestamp(value) -> float:
    if not isinstance(value, str) or not value:
        return 0.0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _json(line: str) -> dict:
    try:
        data = json.loads(line)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_lines(path: Path, limit: int, from_end: bool) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if from_end and size > limit:
                fh.seek(size - limit)
                text = fh.read().decode("utf-8", "replace")
                return text.splitlines()[1:]  # first line may be partial
            text = fh.read(limit).decode("utf-8", "replace")
            lines = text.splitlines()
            if size > limit:
                lines = lines[:-1]  # last line may be partial
            return lines
    except OSError:
        return []


def _message_text(raw) -> str:
    """Best-effort text of an OpenCode user message payload."""
    if isinstance(raw, dict):
        value = raw.get("text")
        if isinstance(value, str) and value.strip():
            return value
        return _content_text(raw.get("content"))
    text = str(raw or "")
    if not text:
        return ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text
    return _message_text(data) if isinstance(data, dict) else text


def _content_text(content) -> str:
    if isinstance(content, str):
        return " ".join(content.split())
    if isinstance(content, list):
        parts = [
            block.get("text") for block in content
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return " ".join(" ".join(part.split()) for part in parts if part)
    return ""


def _clean_title(value) -> str:
    return " ".join(str(value or "").split())


def _first_line(text: str, limit: int = 100) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _cwd_from_project(name: str) -> str:
    """Decode ``-Users-albo-work-pausa`` when a transcript has no cwd."""
    value = name
    if value.startswith("-"):
        value = "/" + value[1:]
    return value.replace("-", "/")


def _cwd_from_pi_project(name: str) -> str:
    """Decode ``--Users-albo-work-pausa--`` when the header has no cwd."""
    value = name
    if value.startswith("--"):
        value = value[2:]
    if value.endswith("--"):
        value = value[:-2]
    return "/" + value.replace("-", "/")
