"""OpenCode SQLite reader (read-only, incremental by per-session watermark).

The current schema stores one row per message in ``session_message`` and the
newest format keeps text/tool blocks in ``session_part``. Older sessions in the
same schema embed assistant content in ``session_message.data.content``; both
are supported. Pre-v2 ``message``/``part`` tables are out of scope: the reader
raises ``UnsupportedTranscript`` and sync records the session as skipped.

The cursor tracks two watermarks per session: the message ``seq`` and the
highest ``time_updated`` seen across messages *and* parts. Parts are written
after their message (and streamed text is updated in place), so a seq-only
cursor loses assistant text. Any message whose own row or one of whose parts is
newer than the watermark is re-read and its events are rebuilt; sync upserts
them by ``(session_key, event_id)``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import urllib.parse

from ..models import TranscriptEvent
from .base import Reader, UnsupportedTranscript, clean_text, tool_summary

USER_LIMIT = 4000
ASSISTANT_LIMIT = 2500
COMPACT_LIMIT = 1200

BOOKKEEPING = {"idle", "system", "synthetic"}


class OpenCodeReader(Reader):
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def iter_new_events(self, session, cursor: dict) -> tuple[list[TranscriptEvent], dict]:
        self.warnings = []
        path = getattr(session, "transcript_path", None)
        if not path or not os.path.isfile(path):
            if path:
                self.warnings.append(f"{path}: OpenCode database not found")
            return [], dict(cursor)
        session_id = getattr(session, "session_id", "") or ""

        uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path))
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        except sqlite3.Error as exc:
            self.warnings.append(f"{path}: {exc}")
            return [], dict(cursor)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=1")
            tables = _tables(conn)
            if "session_message" not in tables:
                if "message" in tables:
                    raise UnsupportedTranscript(
                        "legacy OpenCode schema (message/part) is out of MVP scope"
                    )
                return [], dict(cursor)

            seq = _int(cursor.get("seq"), -1)
            updated = _int(cursor.get("updated"), 0)
            try:
                rows = conn.execute(
                    "SELECT id, type, seq, time_created, time_updated, data "
                    "FROM session_message WHERE session_id=? "
                    "AND (seq>? OR time_updated>?) ORDER BY seq",
                    (session_id, seq, updated),
                ).fetchall()
                if cursor:
                    # A part can be created or streamed-in after its message
                    # row was read. Include any message owning a newer part.
                    try:
                        touched = conn.execute(
                            "SELECT DISTINCT message_id FROM session_part "
                            "WHERE session_id=? AND time_updated>?",
                            (session_id, updated),
                        ).fetchall()
                    except sqlite3.Error:
                        touched = []  # older schema without session_part
                    known = {row["id"] for row in rows}
                    extra = [
                        str(item["message_id"]) for item in touched
                        if str(item["message_id"]) not in known
                    ]
                    if extra:
                        placeholders = ",".join("?" for _ in extra)
                        more = conn.execute(
                            "SELECT id, type, seq, time_created, time_updated, "
                            "data FROM session_message "
                            f"WHERE id IN ({placeholders}) ORDER BY seq",
                            extra,
                        ).fetchall()
                        rows = sorted([*rows, *more], key=lambda r: _int(r["seq"], 0))
            except sqlite3.Error as exc:
                self.warnings.append(f"{path}: {exc}")
                return [], dict(cursor)

            if not rows:
                if seq < 0 and _has_legacy_rows(conn, session_id):
                    raise UnsupportedTranscript(
                        "session only has legacy message/part rows"
                    )
                return [], dict(cursor)

            parts = _parts_for(conn, [row["id"] for row in rows])
            events: list[TranscriptEvent] = []
            max_seq = seq
            max_updated = updated
            last_id = str(cursor.get("id") or "")
            for row in rows:
                max_seq = max(max_seq, _int(row["seq"], 0))
                max_updated = max(max_updated, _int(row["time_updated"], 0))
                last_id = row["id"]
                row_parts = parts.get(row["id"], [])
                for part in row_parts:
                    max_updated = max(
                        max_updated, _int(part["time_updated"], 0)
                    )
                events.extend(_extract(row, row_parts, self.warnings))

            new_cursor = {
                "seq": max_seq,
                "updated": max_updated,
                "id": last_id,
            }
            return events, new_cursor
        finally:
            conn.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {row["name"] for row in rows}


def _has_legacy_rows(conn: sqlite3.Connection, session_id: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM message WHERE session_id=? LIMIT 1", (session_id,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _parts_for(
    conn: sqlite3.Connection, message_ids: list[str]
) -> dict[str, list[sqlite3.Row]]:
    if not message_ids:
        return {}
    placeholders = ",".join("?" for _ in message_ids)
    try:
        rows = conn.execute(
            "SELECT message_id, ordinal, type, data, time_created, time_updated "
            f"FROM session_part WHERE message_id IN ({placeholders}) "
            "ORDER BY message_id, ordinal",
            message_ids,
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        out.setdefault(row["message_id"], []).append(row)
    return out


def _extract(row: sqlite3.Row, parts: list[sqlite3.Row], warnings: list[str]) -> list[TranscriptEvent]:
    msg_id = str(row["id"])
    mtype = str(row["type"] or "")
    data = _json(row["data"])
    ts = _int(row["time_created"], 0) / 1000.0 or None
    role = "user" if mtype == "user" else "assistant"

    if mtype in BOOKKEEPING:
        return []

    if mtype == "compaction":
        text = data.get("summary") or data.get("text") or "context compacted"
        return [TranscriptEvent(
            event_id=f"{msg_id}:compact", kind="compact",
            text=clean_text(text, COMPACT_LIMIT), ts=ts, role="system",
        )]

    if mtype == "user":
        text = _user_text(data)
        if not text:
            return []
        return [TranscriptEvent(
            event_id=f"{msg_id}:user", kind="user",
            text=clean_text(text, USER_LIMIT), ts=ts, role="user",
        )]

    if mtype != "assistant":
        return []

    # Newest format: blocks live in session_part.
    events = _part_events(msg_id, parts, ts)
    if events:
        return events
    # Older current-schema format: content embedded in the message row.
    return _content_events(msg_id, data.get("content"), ts, warnings)


def _part_events(msg_id: str, parts: list[sqlite3.Row], ts) -> list[TranscriptEvent]:
    events: list[TranscriptEvent] = []
    for part in parts:
        ptype = str(part["type"] or "")
        data = _json(part["data"])
        when = _int(part["time_created"], 0) / 1000.0 or ts
        ordinal = _int(part["ordinal"], 0)
        if ptype == "text":
            text = data.get("text") if isinstance(data.get("text"), str) else ""
            text = clean_text(text, ASSISTANT_LIMIT)
            if text:
                events.append(TranscriptEvent(
                    event_id=f"{msg_id}:p{ordinal}", kind="assistant",
                    text=text, ts=when, role="assistant",
                ))
        elif ptype == "tool":
            name = str(data.get("name") or data.get("tool") or "tool")
            state = data.get("state") if isinstance(data.get("state"), dict) else {}
            summary = tool_summary(name, state.get("input") or data.get("input"))
            events.append(TranscriptEvent(
                event_id=f"{msg_id}:p{ordinal}", kind="tool", text=summary,
                ts=when, role="assistant", tool=name,
            ))
        # reasoning parts are internal; never sent to the analyst
    return events


def _content_events(msg_id: str, content, ts, warnings: list[str]) -> list[TranscriptEvent]:
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    events: list[TranscriptEvent] = []
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = clean_text(block.get("text", ""), ASSISTANT_LIMIT)
            if text:
                events.append(TranscriptEvent(
                    event_id=f"{msg_id}:c{index}", kind="assistant",
                    text=text, ts=ts, role="assistant",
                ))
        elif btype == "tool":
            name = str(block.get("name") or block.get("tool") or "tool")
            state = block.get("state") if isinstance(block.get("state"), dict) else {}
            summary = tool_summary(name, state.get("input") or block.get("input"))
            events.append(TranscriptEvent(
                event_id=f"{msg_id}:c{index}", kind="tool", text=summary,
                ts=ts, role="assistant", tool=name,
            ))
    return events


def _user_text(data: dict) -> str:
    if isinstance(data.get("text"), str):
        return data["text"]
    content = data.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if isinstance(p, str))
    return ""


def _json(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
