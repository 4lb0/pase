"""Shared reader types and payload-free tool summaries."""

from __future__ import annotations

import re

from ..models import TranscriptEvent

# CSI sequences (colors, cursor movement) and OSC sequences (titles, hyperlinks
# terminated by BEL or ST). Both are invisible and must never reach the digest.
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
OSC_RE = re.compile(r"\x1b\].*?(?:\x07|\x1b\\)", re.DOTALL)
# C0 (minus \t\n\r) and C1 control characters, DEL included.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
WHITESPACE_RE = re.compile(r"\s+")


class UnsupportedTranscript(RuntimeError):
    """The transcript exists but uses a format outside the MVP."""


class Reader:
    """Interface implemented by both transcript readers."""

    def iter_new_events(
        self, session, cursor: dict
    ) -> tuple[list[TranscriptEvent], dict]:
        raise NotImplementedError


def strip_ansi(text: str) -> str:
    """Remove OSC and CSI escapes plus C0/C1 control characters."""
    if not text:
        return ""
    text = str(text)
    text = OSC_RE.sub("", text)
    text = ANSI_RE.sub("", text)
    return CONTROL_RE.sub("", text)


def clean_text(text: str, limit: int) -> str:
    if not text:
        return ""
    text = strip_ansi(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = WHITESPACE_RE.sub(" ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _first_string(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("file_path", "path", "pattern", "command", "description",
                    "query", "url", "prompt"):
            if isinstance(value.get(key), str):
                return value[key]
        for item in value.values():
            found = _first_string(item)
            if found:
                return found
    return ""


def tool_summary(name: str, payload) -> str:
    """One line like ``Edit: src/auth.py`` — never a full payload."""
    name = (name or "tool").strip()
    payload = payload if isinstance(payload, dict) else {}
    lower = name.lower()

    if lower in ("bash", "shell", "sh", "terminal", "exec", "command"):
        detail = str(payload.get("command") or payload.get("cmd") or "")
        detail = detail.splitlines()[0] if detail else ""
    elif lower in ("read", "read_file", "view", "open"):
        detail = _first_string(payload.get("file_path") or payload.get("path")
                               or payload.get("filePath"))
    elif lower in ("edit", "write", "multiedit", "multi_edit", "apply_patch",
                   "patch", "create_file", "notebookedit"):
        detail = _first_string(payload.get("file_path") or payload.get("path")
                               or payload.get("filePath") or payload.get("notebook_path"))
    elif lower in ("grep", "search", "ripgrep", "glob", "find"):
        detail = _first_string(payload.get("pattern") or payload.get("query")
                               or payload.get("glob"))
    elif lower in ("task", "agent", "subagent"):
        detail = _first_string(payload.get("description") or payload.get("prompt"))
    elif lower in ("todowrite", "todo_write", "todoupdate", "update_plan"):
        detail = "update plan"
    elif lower in ("webfetch", "fetch", "web_fetch"):
        detail = _first_string(payload.get("url"))
    elif lower in ("websearch", "web_search"):
        detail = _first_string(payload.get("query"))
    elif lower in ("list", "ls"):
        detail = _first_string(payload.get("path")) or "."
    else:
        detail = _first_string(payload)

    detail = clean_text(detail, 140)
    return f"{name}: {detail}" if detail else name
