"""Claude Code JSONL reader (read-only, incremental by byte offset)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime

from ..models import TranscriptEvent
from .base import Reader, clean_text, tool_summary

# Bookkeeping entries that carry no work context.
SKIP_TYPES = {
    "mode",
    "permission-mode",
    "session-owner",
    "file-history-snapshot",
    "queue-operation",
    "atis-latch",
    "attachment",
    "api-request",
    "api-request-blob",
    "api-request-shape",
    "api-response",
    "last-prompt",
    "tools-used",
    "cost-state",
    "ai-title",
    "progress",
    "tool_result",
    "tool-use-result",
    "plugin",
    "ledger",
}

USER_LIMIT = 4000
ASSISTANT_LIMIT = 2500
COMPACT_LIMIT = 1200


class ClaudeReader(Reader):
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
            offset = 0  # file replaced (compaction / rotation)
        if stat.st_size < offset:
            offset = 0  # truncated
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
        new_offset = offset + consumed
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
            "offset": new_offset,
            "inode": stat.st_ino,
            "size": stat.st_size,
        }
        if not payload and consumed == 0 and offset == stat.st_size:
            # Nothing new; keep the previous cursor shape.
            new_cursor = dict(cursor)
            new_cursor.update({"inode": stat.st_ino, "size": stat.st_size,
                               "offset": offset})
        return events, new_cursor


def _complete_lines(chunk: bytes) -> tuple[int, bytes]:
    """Return (bytes consumed, complete lines as raw bytes).

    A trailing fragment without ``\\n`` is left for the next run: Claude writes
    one JSON object per line, so an unterminated line may still be growing.
    Decoding is done per line so one invalid UTF-8 line cannot poison the rest.
    """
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
    # ``isMeta`` entries are harness traffic (e.g. <agent-message> injected by
    # another Claude session) and ``isSidechain`` entries belong to subagents,
    # whose transcripts are out of MVP scope. Neither is a user prompt.
    if entry.get("isMeta") or entry.get("isSidechain"):
        return []
    ts = parse_timestamp(entry.get("timestamp")) or _numeric(entry.get("timestamp"))

    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    base = str(entry.get("uuid") or message.get("id") or "")
    if not base:
        # No stable id: include the absolute byte offset (stable across
        # incremental reads and truncation rescans) plus a content hash so two
        # identical rows cannot silently collapse into one event.
        digest = hashlib.sha1(raw).hexdigest()[:12]
        base = f"line{line_offset}-{digest}"
    events: list[TranscriptEvent] = []

    if etype == "user":
        # Only human input is a user prompt. ``origin.kind`` marks harness
        # traffic (task notifications, peer messages, auto-continuations) that
        # must not become "the last thing the user asked".
        origin = entry.get("origin")
        if isinstance(origin, dict):
            kind = str(origin.get("kind") or "").strip()
            if kind and kind != "human":
                return []
        text = _user_text(message.get("content"))
        if text:
            events.append(TranscriptEvent(
                event_id=f"{base}:user",
                kind="user",
                text=clean_text(text, USER_LIMIT),
                ts=ts,
                role="user",
            ))
        return events

    if etype == "assistant":
        content = message.get("content")
        if not isinstance(content, list):
            if isinstance(content, str) and content.strip():
                events.append(TranscriptEvent(
                    event_id=f"{base}:0", kind="assistant",
                    text=clean_text(content, ASSISTANT_LIMIT), ts=ts,
                    role="assistant",
                ))
            return events
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = clean_text(block.get("text", ""), ASSISTANT_LIMIT)
                if text:
                    events.append(TranscriptEvent(
                        event_id=f"{base}:{index}",
                        kind="assistant",
                        text=text,
                        ts=ts,
                        role="assistant",
                    ))
            elif btype == "tool_use":
                summary = tool_summary(
                    str(block.get("name") or "tool"), block.get("input")
                )
                events.append(TranscriptEvent(
                    event_id=f"{base}:{index}",
                    kind="tool",
                    text=summary,
                    ts=ts,
                    role="assistant",
                    tool=str(block.get("name") or ""),
                ))
            # thinking blocks and tool_result payloads are dropped
        return events

    if etype == "system":
        subtype = entry.get("subtype")
        if subtype == "compact_boundary":
            text = clean_text(
                entry.get("content") or entry.get("compactMetadata")
                or "context compacted", COMPACT_LIMIT,
            )
            events.append(TranscriptEvent(
                event_id=f"{base}:compact", kind="compact", text=text, ts=ts,
                role="system",
            ))
        return events

    if etype == "summary":
        text = clean_text(entry.get("summary") or "", COMPACT_LIMIT)
        if text:
            events.append(TranscriptEvent(
                event_id=f"{base}:summary", kind="compact",
                text="session summary: " + text, ts=ts, role="system",
            ))
        return events

    if etype == "tool_use":
        summary = tool_summary(str(entry.get("name") or "tool"), entry.get("input"))
        return [TranscriptEvent(
            event_id=f"{base}:tool", kind="tool", text=summary, ts=ts,
            role="assistant", tool=str(entry.get("name") or ""),
        )]

    return []


COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
COMMAND_MESSAGE_RE = re.compile(
    r"<command-message>(.*?)</command-message>", re.DOTALL
)
COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)


def _unwrap_command(text: str) -> str:
    """Turn a slash-command wrapper into its arguments (or command name).

    Claude Code stores ``/commit fix bug`` as a user message containing
    ``<command-message>commit</command-message>`` and
    ``<command-args>fix bug</command-args>``. The wrapper tags are harness
    scaffolding; the arguments are the intent.
    """
    match = COMMAND_ARGS_RE.search(text)
    if match and match.group(1).strip():
        return match.group(1)
    match = COMMAND_MESSAGE_RE.search(text) or COMMAND_NAME_RE.search(text)
    if match and match.group(1).strip():
        return match.group(1)
    return text


def _user_text(content) -> str:
    if isinstance(content, str):
        return _unwrap_command(content)
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
        # tool_result blocks are payload-heavy; skip them.
    return _unwrap_command("\n".join(parts))


def parse_timestamp(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _numeric(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None
