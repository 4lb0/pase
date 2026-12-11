"""pi session JSONL reader (read-only, incremental by byte offset).

pi writes one JSON object per line: a ``session`` header, ``model_change`` and
``thinking_level_change`` bookkeeping, and ``message`` entries whose ``message``
carries a role (``user``, ``assistant``, ``toolResult``, ``system``) plus
``text`` / ``toolCall`` / ``thinking`` content blocks. Only user and assistant
prose and one-line tool summaries are kept; tool results and reasoning are
payload-heavy and never reach the digest.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime

from ..models import TranscriptEvent
from .base import Reader, clean_text, tool_summary

USER_LIMIT = 4000
ASSISTANT_LIMIT = 2500
COMPACT_LIMIT = 1200

SKIP_TYPES = {
    "session",
    "session_info",
    "model_change",
    "thinking_level_change",
}


class PiReader(Reader):
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def iter_new_events(self, session, cursor: dict) -> tuple[list[TranscriptEvent], dict]:
        self.warnings = []
        path = getattr(session, "transcript_path", None)
        if not path:
            return [], dict(cursor)
        try:
            stat = os.stat(path)
        except OSError:
            self.warnings.append(f"{path}: transcript not readable")
            return [], dict(cursor)

        try:
            offset = max(0, int(cursor.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        inode = cursor.get("inode")
        if inode is not None and inode != stat.st_ino:
            offset = 0
        if stat.st_size < offset:
            offset = 0
        if offset > stat.st_size:
            offset = stat.st_size

        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError as exc:
            self.warnings.append(f"{path}: {exc}")
            return [], dict(cursor)

        consumed, payload = _complete_lines(chunk)
        events: list[TranscriptEvent] = []
        position = offset
        for raw in payload.split(b"\n"):
            line_offset, position = position, position + len(raw) + 1
            if not raw.strip():
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.warnings.append(
                    f"{path}: skipped line at byte {line_offset} with invalid UTF-8"
                )
                continue
            try:
                entry = json.loads(text)
            except json.JSONDecodeError:
                self.warnings.append(
                    f"{path}: skipped malformed line at byte {line_offset}"
                )
                continue
            if not isinstance(entry, dict):
                continue
            events.extend(_extract(entry, raw, line_offset))

        new_cursor = {
            "offset": offset + consumed,
            "inode": stat.st_ino,
            "size": stat.st_size,
        }
        if not payload and consumed == 0 and offset == stat.st_size:
            new_cursor.update({"offset": offset})
        return events, new_cursor


def _complete_lines(chunk: bytes) -> tuple[int, bytes]:
    """Return (bytes consumed, complete lines as raw bytes)."""
    if not chunk:
        return 0, b""
    if chunk.endswith(b"\n"):
        return len(chunk), chunk
    index = chunk.rfind(b"\n")
    if index < 0:
        return 0, b""
    consumed = index + 1
    return consumed, chunk[:consumed]


def _extract(entry: dict, raw: bytes, line_offset: int = 0) -> list[TranscriptEvent]:
    etype = entry.get("type")
    if not etype or etype in SKIP_TYPES:
        return []
    base = str(entry.get("id") or entry.get("parentId") or "")
    if not base:
        digest = hashlib.sha1(raw).hexdigest()[:12]
        base = f"line{line_offset}-{digest}"

    if etype in ("compaction", "branch_summary"):
        text = entry.get("summary") or entry.get("content") or "context compacted"
        return [TranscriptEvent(
            event_id=f"{base}:compact", kind="compact",
            text=clean_text(text, COMPACT_LIMIT), ts=_timestamp(entry),
            role="system",
        )]
    if etype != "message":
        return []

    message = entry.get("message")
    if not isinstance(message, dict):
        return []
    role = str(message.get("role") or "")
    ts = _timestamp(entry) or _timestamp(message)
    if role == "user":
        text = _content_text(message.get("content"))
        if not text:
            return []
        return [TranscriptEvent(
            event_id=f"{base}:user", kind="user",
            text=clean_text(text, USER_LIMIT), ts=ts, role="user",
        )]
    if role != "assistant":
        # toolResult and system payloads are never digest input.
        return []

    events: list[TranscriptEvent] = []
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return [TranscriptEvent(
            event_id=f"{base}:p0", kind="assistant",
            text=clean_text(content, ASSISTANT_LIMIT), ts=ts, role="assistant",
        )]
    if not isinstance(content, list):
        return []
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = clean_text(block.get("text", ""), ASSISTANT_LIMIT)
            if text:
                events.append(TranscriptEvent(
                    event_id=f"{base}:p{index}", kind="assistant",
                    text=text, ts=ts, role="assistant",
                ))
        elif btype == "toolCall":
            name = str(block.get("name") or "tool")
            events.append(TranscriptEvent(
                event_id=f"{base}:p{index}", kind="tool",
                text=tool_summary(name, block.get("arguments")),
                ts=ts, role="assistant", tool=name,
            ))
        # thinking blocks are internal; never digest input
    return events


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        block.get("text") for block in content
        if isinstance(block, dict) and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(part for part in parts if part)


def _timestamp(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1e11:
            number /= 1000.0
        return number or None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None
