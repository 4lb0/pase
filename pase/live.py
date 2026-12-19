"""The live expanded view (``pase``) and explicit analysis of open sessions.

``sl`` (sessions-ls) remains the navigator: it owns discovery, order and status.
This module is the reading layer over *exactly* that list. The default ``pase``
view is built from a fresh ``sessions-ls --json`` call (falling back to the
DB's non-detached sessions when discovery fails) and adds the deterministic
why/last/next expansion plus cached briefs and checkpoints.

``pase analyze`` is deliberately separate from the checkpoint path: nothing here
runs automatically, nothing creates work items, and the model is only called once
a session has actually been selected.
"""

from __future__ import annotations

import os
import re
import sys
import textwrap
import threading
import time
from pathlib import Path

from . import analysis, db, gitinfo, preprocess, sessions_ls, summaries, sync
from .filtering import filter_views
from .models import (
    ATTENTION_STATUSES,
    BLOCKED_STATUSES,
    CLOSE_KEEP,
    CLOSE_LABELS,
    CLOSE_SAFE,
    SOURCE_LLM,
    DiscoveredSession,
)
from .readers.base import clean_text

CHECKPOINT_ORIGIN = "checkpoint"

RECENT_EVENTS = 8
WHY_LIMIT = 220
LAST_LIMIT = 220
HISTORY_PAGE_SIZE = 20

# ANSI used by the live detail view (``pase show`` and the TUI detail).
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"
TITLE_COLOR = "\x1b[1;36m"
KIND_COLORS = {
    "opencode": "\x1b[1;36m",
    "claude": "\x1b[1;35m",
}
STATUS_COLORS = {
    "working": "\x1b[32m",
    "awaiting": "\x1b[33m",
    "question": "\x1b[36m",
    "approval": "\x1b[1;31m",
    "unknown": DIM,
    "inactive": DIM,
}
EVENT_COLORS = {
    "assistant": "\x1b[32m",
    "tool": "\x1b[36m",
    "you": "\x1b[33m",
    "user": "\x1b[33m",
}
BADGE_COLORS = {
    "[close]": "\x1b[32m",
    "[keep]": "\x1b[33m",
    "[needs you]": "\x1b[1;31m",
    "[unsummarized]": "\x1b[33m",
    "[stale]": DIM,
    "[inactive]": DIM,
    # Legacy brief badges (older rows/tests).
    "[analyzed]": "\x1b[36m",
    "[unanalyzed]": "\x1b[33m",
    "[checkpoint]": "\x1b[32m",
    "[legacy]": DIM,
} 


def stdout_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _paint(text: str, code: str, color: bool = True) -> str:
    return f"{code}{text}{RESET}" if color else text


def _kind_color(kind: str) -> str:
    return KIND_COLORS.get((kind or "").lower(), TITLE_COLOR)


def _header_line(line: str, color: bool) -> str:
    parts = re.split(r"\s{2,}", line.strip())
    if len(parts) < 3:
        return _paint(line.strip(), TITLE_COLOR, color)
    key, kind, status = parts[0], parts[1], parts[2]
    out = _paint(key, _kind_color(kind), color)
    out += "  " + _paint(kind, DIM, color)
    out += "  " + _paint(status, STATUS_COLORS.get(status, ""), color)
    for part in parts[3:]:
        if part.startswith("["):
            out += "  " + _paint(part, BADGE_COLORS.get(part, DIM), color)
        else:
            out += "  " + _paint(part, DIM, color)
    return out


def colour_session_document(text: str, color: bool = True) -> str:
    """Colour the live detail document (``pase show <session>``).

    The title header, session name, section headings, snapshot labels and
    event kinds get colours; event text stays readable. Disabled under
    ``NO_COLOR`` or when stdout is not a TTY.
    """
    if not color:
        return text
    lines = text.splitlines()
    out: list[str] = []
    kind = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if index == 0:
            parts = re.split(r"\s{2,}", stripped)
            kind = parts[1] if len(parts) > 1 else ""
            out.append(_header_line(line, True))
            continue
        if index == 1 and line.startswith("  "):
            out.append(
                line[: len(line) - len(line.lstrip())]
                + _paint(stripped, _kind_color(kind), True)
            )
            continue
        base = stripped
        tail = ""
        if base.startswith("Brief  ["):
            base, tail = base[:5], base[5:]
        if base in {"What", "Story", "Close", "Next", "Why", "Last events",
                    "Checkpoint", "Brief", "Git", "Session"}:
            painted = _paint(base, BOLD + TITLE_COLOR, True)
            if tail:
                painted += "  " + _paint(
                    tail.strip(), BADGE_COLORS.get(tail.strip(), DIM), True
                )
            out.append(painted)
            continue
        match = re.match(
            r"^(\s*)(why|done|decisions|remaining|next|class|key|"
            r"transcript|tmux|pane):\s?(.*)$",
            line,
        )
        if match:
            indent, label, value = match.groups()
            out.append(
                indent + _paint(label + ":", DIM, True) + " " + value
            )
            continue
        match = re.match(
            r"^(\s*)(\d{2}:\d{2})\s+(you|assistant|tool):\s?(.*)$", line
        )
        if match:
            indent, stamp, label, value = match.groups()
            out.append(
                indent
                + _paint(stamp, DIM, True)
                + " "
                + _paint(label + ":", EVENT_COLORS.get(label, DIM), True)
                + " "
                + value
            )
            continue
        out.append(line)
    return "\n".join(out)


class SessionNotFound(LookupError):
    """``--session`` did not resolve to a tracked session."""


# --------------------------------------------------------------------------
# small formatting helpers
# --------------------------------------------------------------------------

def human_age(ts, now: float | None = None) -> str:
    """Match sessions-ls' age language (now / 12s / 3m / 2h / 4d)."""
    if not ts:
        return "?"
    now = now if now is not None else time.time()
    delta = max(0.0, float(now) - float(ts))
    if delta < 10:
        return "now"
    if delta < 60:
        return f"{int(delta)}s"
    if delta < 3600:
        return f"{int(delta / 60)}m"
    if delta < 86400:
        return f"{int(delta / 3600)}h"
    return f"{int(delta / 86400)}d"


def _truncate(text: str, width: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)].rstrip() + "…"


def _clean(text, limit: int = LAST_LIMIT) -> str:
    return clean_text(text or "", limit)


def _conversation_from(row, limit: int = LAST_LIMIT) -> str:
    """One event's conversation-only text (payloads/boilerplate removed)."""
    if row is None:
        return ""
    entries = preprocess.conversation_entries([row])
    if not entries:
        return ""
    return _truncate(entries[0][1], limit)


def _project(cwd: str, project: str | None = None) -> str:
    project = (project or "").strip()
    if project:
        return project
    cwd = (cwd or "").rstrip("/")
    return os.path.basename(cwd) if cwd else ""


def _basename(cwd: str) -> str:
    return os.path.basename((cwd or "").rstrip("/"))


def _row_value(row, key: str, default=""):
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


# --------------------------------------------------------------------------
# row assembly
# --------------------------------------------------------------------------

def _events(conn, key: str) -> dict:
    first = conn.execute(
        "SELECT * FROM events WHERE session_key=? AND kind='user' "
        "AND text<>'' ORDER BY id LIMIT 1",
        (key,),
    ).fetchone()
    last_assistant = conn.execute(
        "SELECT * FROM events WHERE session_key=? AND kind='assistant' "
        "AND text<>'' ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()
    last_tool = conn.execute(
        "SELECT * FROM events WHERE session_key=? AND kind='tool' "
        "AND text<>'' ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()
    recent = conn.execute(
        "SELECT * FROM events WHERE session_key=? "
        "AND kind IN ('user', 'assistant', 'tool') AND text<>'' "
        "ORDER BY id DESC LIMIT ?",
        (key, RECENT_EVENTS),
    ).fetchall()
    return {
        "first_user": first,
        "last_assistant": last_assistant,
        "last_tool": last_tool,
        "recent": list(reversed(recent)),
    }


def _event_age(event, fallback) -> str:
    ts = event["ts"] if event is not None else None
    return human_age(ts if ts else fallback)


def _checkpoint_snapshot(conn, work_item_id: str | None):
    if not work_item_id:
        return None
    item = conn.execute(
        "SELECT * FROM work_items WHERE id=?", (work_item_id,)
    ).fetchone()
    if item is None or (item["origin"] or "") != CHECKPOINT_ORIGIN:
        return None
    return db.latest_user_snapshot(conn, item["id"])


def _cached_git(git_cache: dict, cwd: str, now: float,
                ttl: float = 0.0) -> dict:
    """Git info for *cwd*, reusing an entry younger than *ttl* seconds.

    ``ttl=0`` always recollects, which keeps CLI output fresh. The TUI passes a
    TTL so its one-second list refresh does not shell out to git every tick.
    """
    key = cwd or ""
    entry = git_cache.get(key)
    if entry is None or ttl <= 0 or now - entry[0] >= ttl:
        entry = (now, gitinfo.collect(cwd or None))
        git_cache[key] = entry
    return entry[1]


def _session_view(
    conn,
    now: float,
    *,
    key: str,
    kind: str,
    session_id: str,
    status: str,
    name: str,
    cwd: str,
    project: str,
    last_activity,
    tmux_target: str,
    tmux_pane: str,
    transcript_kind: str | None,
    transcript_path: str | None,
    work_item_id: str | None,
    git_cache: dict,
    git_ttl: float = 0.0,
) -> dict:
    events = _events(conn, key)
    first_user = events["first_user"]
    last_assistant = events["last_assistant"]
    last_tool = events["last_tool"]

    checkpoint = _checkpoint_snapshot(conn, work_item_id)
    checkpoint_next = (checkpoint["next_action"] or "").strip() if checkpoint else ""
    summary = db.get_summary(conn, key)

    why = _conversation_from(first_user, WHY_LIMIT)
    if not why and checkpoint is not None:
        why = _clean(checkpoint["why_goal"], WHY_LIMIT)

    if status == "working":
        # During a turn, the most recent action is more useful than an older
        # assistant message: that is what is happening *now*.
        candidates = [e for e in (last_assistant, last_tool) if e is not None]
        last_event = max(
            candidates, key=lambda e: (e["id"], e["ts"] or 0)
        ) if candidates else None
    elif last_assistant is not None:
        # Awaiting/question/approval: the final assistant text is the summary.
        last_event = last_assistant
    else:
        last_event = last_tool
    if last_event is not None:
        last_label = (
            "assistant" if last_event["kind"] == "assistant" else "tool"
        )
        last_text = _clean(last_event["text"], LAST_LIMIT)
    else:
        last_label = ""
        last_text = ""
    last_age = _event_age(last_event, last_activity) if last_event else ""
    assistant_text = _conversation_from(last_assistant, LAST_LIMIT)

    original_title = (name or "").strip() or _basename(cwd) or key
    blocked = (status or "") in BLOCKED_STATUSES
    if summary is not None:
        title = (summary["title"] or "").strip() or original_title
        what = (summary["what"] or "").strip() or why or assistant_text
        story = (summary["story"] or "").strip() or assistant_text
        close_verdict = (summary["close_verdict"] or CLOSE_KEEP).strip()
        close_reason = (summary["close_reason"] or "").strip()
        next_action = (summary["next_action"] or "").strip()
        next_source = "summary"
        summarized = True
    else:
        title = original_title
        # While unsummarized, use the deterministic conversation-only why/last.
        what = why or assistant_text
        story = assistant_text
        close_verdict = ""
        close_reason = ""
        next_action, next_source = (
            (checkpoint_next, "checkpoint") if checkpoint_next else ("", None)
        )
        summarized = False

    latest_event = db.latest_event_id(conn, key)
    stale = bool(
        summary is not None
        and latest_event > int(summary["upto_event_id"] or 0)
    )
    badges: list[str] = []
    if blocked:
        badges.append("[needs you]")
    elif not summarized:
        badges.append("[unsummarized]")
    else:
        badges.append(CLOSE_LABELS.get(close_verdict, "[keep]"))
        if stale:
            badges.append("[stale]")

    git = _cached_git(git_cache, cwd, now, git_ttl)

    recent = []
    for event in events["recent"]:
        recent.append({
            "kind": event["kind"],
            "text": _clean(event["text"], 200),
            "age": _event_age(event, last_activity),
        })

    return {
        "key": key,
        "kind": kind,
        "session_id": session_id,
        "status": status or "unknown",
        "active": True,
        "inactive": False,
        "name": (name or "").strip(),
        "title": title,
        "original_title": original_title,
        "project": _project(cwd, project),
        "cwd": cwd or "",
        "age": human_age(last_activity, now),
        "last_activity": last_activity,
        "why": why,
        "what": what,
        "story": story,
        "close_verdict": close_verdict,
        "close_reason": close_reason,
        "close_label": CLOSE_LABELS.get(close_verdict, ""),
        "close_text": summaries.close_text(summary),
        "last": {
            "label": last_label,
            "text": last_text,
            "age": last_age,
        },
        "next_action": next_action,
        "next_source": next_source,
        "git": git,
        "git_label": gitinfo.summary_line(git),
        "badges": badges,
        "checkpoint": bool(checkpoint_next),
        "summarized": summarized,
        "analyzed": summarized,
        "stale": stale,
        "recent": recent,
        "summary": {
            "title": title,
            "what": what,
            "story": story,
            "close_verdict": close_verdict,
            "close_reason": close_reason,
            "next_action": next_action,
            "stale": stale,
            "updated_at": (
                int(summary["updated_at"] or 0) if summary is not None else 0
            ),
            "upto_event_id": (
                int(summary["upto_event_id"] or 0) if summary is not None else 0
            ),
        },
        "tmux_target": tmux_target or "",
        "tmux_pane": tmux_pane or "",
        "transcript_kind": transcript_kind,
        "transcript_path": transcript_path,
        # Reuse the TUI selection/filter machinery without a second id scheme.
        "item": {"id": key},
    }


def _view_from_discovered(conn, ds, row, now: float, git_cache: dict,
                          git_ttl: float = 0.0) -> dict:
    return _session_view(
        conn, now,
        key=ds.key,
        kind=ds.kind,
        session_id=ds.session_id,
        status=ds.status,
        name=ds.name,
        cwd=ds.cwd or (row["cwd"] if row is not None else ""),
        project=(row["project"] if row is not None else "") or ds.project,
        last_activity=(
            ds.last_activity
            if ds.last_activity is not None
            else (row["last_activity"] if row is not None else None)
        ),
        tmux_target=ds.tmux_target or (row["tmux_target"] if row is not None else ""),
        tmux_pane=ds.tmux_pane or (row["tmux_pane"] if row is not None else ""),
        transcript_kind=(
            ds.transcript_kind
            if ds.transcript_kind is not None
            else (row["transcript_kind"] if row is not None else None)
        ),
        transcript_path=(
            ds.transcript_path
            if ds.transcript_path is not None
            else (row["transcript_path"] if row is not None else None)
        ),
        work_item_id=row["work_item_id"] if row is not None else None,
        git_cache=git_cache,
        git_ttl=git_ttl,
    )


def _view_from_row(conn, row, now: float, git_cache: dict,
                   git_ttl: float = 0.0) -> dict:
    return _session_view(
        conn, now,
        key=row["key"],
        kind=row["kind"],
        session_id=row["session_id"],
        status=row["status"],
        name=row["name"],
        cwd=row["cwd"] or "",
        project=row["project"] or "",
        last_activity=(
            row["last_activity"] if row["last_activity"] is not None
            else row["last_seen"]
        ),
        tmux_target=row["tmux_target"],
        tmux_pane=row["tmux_pane"],
        transcript_kind=row["transcript_kind"],
        transcript_path=row["transcript_path"],
        work_item_id=row["work_item_id"],
        git_cache=git_cache,
        git_ttl=git_ttl,
    )


def _past_summaries(conn, keys: list[str]) -> dict:
    if not keys:
        return {}
    out: dict = {}
    # SQLite builds allow far fewer bound parameters than a big --history N.
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT * FROM session_summaries "
            f"WHERE session_key IN ({placeholders})",
            chunk,
        ).fetchall()
        out.update({row["session_key"]: row for row in rows})
    return out


def _past_view(past, summary, now: float) -> dict:
    """Lightweight view for a conversation that is no longer in a pane.

    Past rows may be hundreds; this stays at one summary lookup per page and
    never reads events or shells out to git.
    """
    summarized = summary is not None
    close_verdict = (
        (summary["close_verdict"] or CLOSE_KEEP).strip()
        if summarized else ""
    )
    title = (
        ((summary["title"] or "").strip() if summarized else "")
        or (past.title or "").strip()
        or _basename(past.cwd)
        or past.key
    )
    what = (
        (summary["what"] or "").strip() if summarized else ""
    ) or title
    story = (summary["story"] or "").strip() if summarized else ""
    next_action = (summary["next_action"] or "").strip() if summarized else ""
    badges = ["[inactive]"]
    if summarized:
        badges.append(CLOSE_LABELS.get(close_verdict, "[keep]"))
    return {
        "key": past.key,
        "kind": past.kind,
        "session_id": past.session_id,
        "status": "inactive",
        "active": False,
        "inactive": True,
        "name": (past.title or "").strip(),
        "title": title,
        "original_title": (past.title or "").strip() or title,
        "project": _project(past.cwd, past.project),
        "cwd": past.cwd or "",
        "age": human_age(past.last_activity, now),
        "last_activity": past.last_activity,
        "why": "",
        "what": what,
        "story": story,
        "close_verdict": close_verdict,
        "close_reason": (
            (summary["close_reason"] or "").strip() if summarized else ""
        ),
        "close_label": CLOSE_LABELS.get(close_verdict, ""),
        "close_text": summaries.close_text(summary),
        "last": {"label": "", "text": "", "age": ""},
        "next_action": next_action,
        "next_source": "summary" if next_action else None,
        "git": {},
        "git_label": "",
        "badges": badges,
        "checkpoint": False,
        "summarized": summarized,
        "analyzed": summarized,
        "stale": False,
        "recent": [],
        "summary": {
            "title": title,
            "what": what,
            "story": story,
            "close_verdict": close_verdict,
            "close_reason": (
                (summary["close_reason"] or "").strip() if summarized else ""
            ),
            "next_action": next_action,
            "stale": False,
            "updated_at": int(summary["updated_at"] or 0) if summarized else 0,
            "upto_event_id": (
                int(summary["upto_event_id"] or 0) if summarized else 0
            ),
        },
        "tmux_target": "",
        "tmux_pane": "",
        "transcript_kind": past.transcript_kind,
        "transcript_path": past.transcript_path,
        "item": {"id": past.key},
    }


def _stored_past(conn) -> list:
    """Detached sessions PASE already knows about, as a discovery fallback."""
    from .history import PastSession, is_pase_session

    rows = conn.execute(
        "SELECT * FROM sessions WHERE detached=1 "
        "ORDER BY COALESCE(last_activity, last_seen, 0) DESC, key ASC"
    ).fetchall()
    out = []
    for row in rows:
        if is_pase_session(row["name"] or ""):
            continue
        out.append(PastSession(
            kind=row["kind"],
            session_id=row["session_id"],
            title=row["name"] or "",
            cwd=row["cwd"] or "",
            last_activity=(
                row["last_activity"] if row["last_activity"] is not None
                else row["last_seen"]
            ),
            transcript_kind=row["transcript_kind"],
            transcript_path=row["transcript_path"],
        ))
    return out


def past_discovered(view: dict) -> DiscoveredSession | None:
    """Turn one TUI past row into the adapter type used by sync/readers."""
    kind = str(view.get("kind") or "").strip()
    session_id = str(view.get("session_id") or "").strip()
    if not kind or not session_id:
        return None
    return DiscoveredSession(
        kind=kind,
        session_id=session_id,
        status="awaiting",
        name=str(view.get("title") or view.get("name") or ""),
        cwd=str(view.get("cwd") or ""),
        last_activity=view.get("last_activity"),
        confirmed=True,
        transcript_kind=view.get("transcript_kind"),
        transcript_path=view.get("transcript_path"),
    )


def ensure_past_session(conn, cfg, view: dict):
    """Store and ingest a past conversation so it can be summarized.

    The TUI's history rows come from the agents' stores, not from PASE's DB.
    ``r`` on one of them first persists the row and reads its transcript with
    the normal reader, then the caller can summarize the stored events.
    """
    ds = past_discovered(view)
    if ds is None:
        return None
    return sync.ingest_one(conn, cfg, ds)


def _history_page(rows: list, active_count: int, page: int,
                  size: int, fill: bool = True) -> tuple[list, int, int, bool, bool]:
    """Slice the past list into pages of *size*, active rows included in page 0.

    With *fill* (the TUI default) page 0 completes ``size`` rows with live
    sessions; every later page is a full ``size`` of older conversations and
    does **not** repeat the live rows. With ``fill=False`` (``pase --history``)
    page 0 shows ``size`` past rows in addition to the live ones.
    """
    size = max(1, int(size or HISTORY_PAGE_SIZE))
    total = len(rows)
    if fill:
        first = max(0, size - max(0, active_count))
        pages = 1 + (max(0, total - first) + size - 1) // size
        page = max(0, min(int(page or 0), pages - 1))
        if page == 0:
            start, limit = 0, first
        else:
            start = first + (page - 1) * size
            limit = size
    else:
        pages = max(1, (total + size - 1) // size)
        page = max(0, min(int(page or 0), pages - 1))
        start, limit = page * size, size
    page_rows = rows[start:start + limit]
    return (
        page_rows,
        page,
        pages,
        start + limit < total,
        page > 0,
    )


def _collect_live(conn, cfg, now: float, git_cache: dict,
                  git_ttl: float) -> tuple[list[dict], str]:
    """Build the live rows from ``sessions-ls`` (or the DB fallback)."""
    source = "sessions-ls"
    try:
        discovered = sessions_ls.discover(cfg)
    except Exception:
        discovered = None

    views: list[dict] = []
    if discovered is not None:
        for ds in discovered:
            row = conn.execute(
                "SELECT * FROM sessions WHERE key=?", (ds.key,)
            ).fetchone()
            views.append(_view_from_discovered(
                conn, ds, row, now, git_cache, git_ttl
            ))
    else:
        source = "db"
        rows = conn.execute(
            "SELECT * FROM sessions WHERE detached=0 "
            "ORDER BY COALESCE(last_activity, last_seen, 0) DESC, key ASC"
        ).fetchall()
        for row in rows:
            views.append(_view_from_row(conn, row, now, git_cache, git_ttl))

    # A question/approval must never be hidden or delayed by generated notes.
    # Stable partition: blocked rows move first, everything else keeps the
    # sessions-ls order.
    if any(view["status"] in BLOCKED_STATUSES for view in views):
        views = (
            [v for v in views if v["status"] in BLOCKED_STATUSES]
            + [v for v in views if v["status"] not in BLOCKED_STATUSES]
        )
    return views, source


def _history_rows(conn, past: list, live_keys: set[str]) -> list:
    """Merge discovered and stored past sessions, newest first."""
    # Adding sessions PASE tracked while they were live keeps history useful
    # even when a transcript or an agent database was removed.
    merged: dict[str, object] = {row.key: row for row in past}
    try:
        stored = _stored_past(conn)
    except Exception:
        stored = []
    for row in stored:
        merged.setdefault(row.key, row)
    rows = [row for key, row in merged.items() if key not in live_keys]
    rows.sort(key=lambda row: (
        -(float(row.last_activity or 0.0)), row.key
    ))
    return rows


def _history_views(conn, rows: list, now: float) -> list[dict]:
    """Build views for every past row in *rows* (summaries in one query)."""
    try:
        summaries = _past_summaries(conn, [row.key for row in rows])
    except Exception:
        summaries = {}
    return [
        _past_view(row, summaries.get(row.key), now) for row in rows
    ]


def compose_history_doc(live_views: list[dict], past_views: list[dict],
                        now: float, *, source: str, page: int = 0,
                        page_size: int = HISTORY_PAGE_SIZE,
                        fill: bool = True, query: str = "") -> dict:
    """Filter and page an already-built live + past catalogue.

    The filter runs over **every** past conversation, not only the page that
    happened to be loaded, and pagination then slices the matching rows.
    """
    query = (query or "").strip()
    if query:
        matched_live = filter_views(live_views, query)
        matched_past = filter_views(past_views, query)
    else:
        matched_live = list(live_views)
        matched_past = list(past_views)
    page_views, page, pages, has_older, has_newer = _history_page(
        matched_past, len(matched_live), page, page_size, fill=fill
    )
    # Page 0 mixes live rows with the newest history. Older pages are history
    # only: paging back should not keep the same live rows pinned on screen.
    sessions = (
        matched_live + page_views
        if page == 0 or not fill
        else page_views
    )
    doc = {
        "generated_at": int(now),
        "source": source,
        "count": len(sessions),
        "sessions": sessions,
        "active_count": len(live_views),
        "history_page": page,
        "history_pages": pages,
        "history_total": len(past_views),
        "history_page_size": max(1, int(page_size or HISTORY_PAGE_SIZE)),
        "history_has_older": has_older,
        "history_has_newer": has_newer,
    }
    if query:
        doc.update({
            "active_matches": len(matched_live),
            "history_matches": len(matched_past),
        })
    return doc


def build(conn, cfg, now: float | None = None, git_cache: dict | None = None,
          git_ttl: float = 0.0, past: list | None = None,
          history_page: int = 0,
          history_page_size: int = HISTORY_PAGE_SIZE,
          history_fill: bool = True, query: str = "",
          catalog: dict | None = None) -> dict:
    """The live list exactly as ``sessions-ls`` reports it.

    Discovery is authoritative (order, status, name, age). On failure, the DB's
    non-detached sessions are used so the view degrades instead of disappearing.

    When *past* is given, a page of older conversations is appended after the
    live rows. Their views are read-only and never shell out to git. With a
    *query* (or a *catalog* dict, used by the TUI for instant in-memory
    filtering) every past conversation is checked, and pagination slices the
    matches. Filling *catalog* exposes the unfiltered catalogue for later
    keystrokes without another discovery.
    """
    now = time.time() if now is None else now
    if git_cache is None:
        git_cache = {}
    views, source = _collect_live(conn, cfg, now, git_cache, git_ttl)
    if catalog is not None:
        catalog["live_views"] = list(views)
        catalog["source"] = source
        catalog["now"] = now

    if past is None:
        return {
            "generated_at": int(now),
            "source": source,
            "count": len(views),
            "sessions": views,
            "active_count": len(views),
        }

    rows = _history_rows(conn, past, {view["key"] for view in views})
    query = (query or "").strip()
    if catalog is not None or query:
        past_views = _history_views(conn, rows, now)
        if catalog is not None:
            catalog["past_rows"] = list(rows)
            catalog["past_views"] = list(past_views)
        return compose_history_doc(
            views, past_views, now, source=source,
            page=history_page, page_size=history_page_size,
            fill=history_fill, query=query,
        )

    # CLI --history without a filter: only summarize the rows on this page.
    page_rows, page, pages, has_older, has_newer = _history_page(
        rows, len(views), history_page, history_page_size, fill=history_fill
    )
    history_views = _history_views(conn, page_rows, now)
    sessions = (
        views + history_views
        if page == 0 or not history_fill
        else history_views
    )
    return {
        "generated_at": int(now),
        "source": source,
        "count": len(sessions),
        "sessions": sessions,
        "active_count": len(views),
        "history_page": page,
        "history_pages": pages,
        "history_total": len(rows),
        "history_page_size": max(1, int(history_page_size or HISTORY_PAGE_SIZE)),
        "history_has_older": has_older,
        "history_has_newer": has_newer,
    }


def find(conn, cfg, ref: str, now: float | None = None) -> dict | None:
    """Return the live view for ``ref`` when it resolves to a session."""
    row = db.resolve_session(conn, ref)
    if row is None:
        return None
    now = time.time() if now is None else now
    return _view_from_row(conn, row, now, {})


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def render(views: dict) -> str:
    sessions = views.get("sessions") or []
    if not sessions:
        return (
            "No live sessions. Start an agent, then run `pase` again "
            "(or `pase sync`)."
        )

    kind_w = max(6, min(10, max(len(s["kind"]) for s in sessions)))
    project_w = max(
        6, min(16, max(len(s["project"] or "-") for s in sessions))
    )
    status_w = max(8, min(10, max(len(s["status"]) for s in sessions)))
    lines: list[str] = []
    for view in sessions:
        head = (
            f"{view['kind']:<{kind_w}}  "
            f"{(view['project'] or '-'):<{project_w}}  "
            f"{view['status']:<{status_w}}  "
            f"{view['age']:>4}  {view['title']}"
        )
        if view["badges"]:
            head += "  " + " ".join(view["badges"])
        lines.append(head.rstrip())
        # One line of human context; the full summary lives in `pase show`.
        what = view.get("what") or view.get("why") or view["last"]["text"]
        lines.append("  what: " + (_truncate(what, 130) or "-"))
    if any("[unsummarized]" in v["badges"] for v in sessions):
        lines.append("")
        lines.append(
            "  summaries: open `pase tui` (automatic), run "
            "`pase summarize --pending`, or `pase show <session>` for the "
            "stored conversation"
        )
    return "\n".join(lines)


def public_view(view: dict) -> dict:
    out = dict(view)
    out.pop("item", None)
    return out


def views_json(views: dict) -> dict:
    out = {
        "generated_at": views["generated_at"],
        "source": views["source"],
        "count": views["count"],
        "sessions": [public_view(view) for view in views["sessions"]],
    }
    for key in (
        "active_count", "history_page", "history_pages", "history_total",
        "history_page_size", "history_has_older", "history_has_newer",
    ):
        if key in views:
            out[key] = views[key]
    return out


def _paragraph(text: str, width: int = 96) -> list[str]:
    """Indented, wrapped prose for the detail view; never a tool dump."""
    text = _truncate(text, 4000)
    if not text:
        return ["  -"]
    return textwrap.wrap(
        text, width=max(20, width), initial_indent="  ",
        subsequent_indent="  ", break_long_words=False,
        break_on_hyphens=False,
    ) or ["  -"]


def render_session_show(
    conn, cfg, session, now: float | None = None, limit: int = 12
) -> str:
    """Full human summary for one tracked session (``pase show <session>``).

    The detail is conversation-only: no tool dumps, no recent-event tail and no
    git state. While a session is unsummarized the deterministic why/last
    fallback is shown with an explicit ``[unsummarized]`` marker.
    """
    now = time.time() if now is None else now
    row = session
    view = _view_from_row(conn, row, now, {})

    lines = [
        f"{view['key']}  {view['kind']}  {view['status']}  {view['age']}"
        f"  {view['project'] or '-'}"
    ]
    if view["badges"]:
        lines[0] += "  " + " ".join(view["badges"])
    lines.append(f"  {view['title']}")
    lines.append("")

    lines.append("What")
    lines.extend(_paragraph(view.get("what") or view.get("why")))
    lines.append("")
    lines.append("Story")
    blocked = view["status"] in BLOCKED_STATUSES
    if view["summarized"]:
        lines.extend(_paragraph(view.get("story")))
    elif view.get("story"):
        lines.extend(_paragraph(view.get("story")))
        if blocked:
            lines.append("  (deterministic fallback — this session is "
                         "waiting on you)")
        else:
            lines.append(
                "  (deterministic fallback — run `pase summarize --session "
                f"{view['key']}` for a summary)"
            )
    elif blocked:
        lines.append("  (unsummarized — this session is waiting on you)")
    else:
        lines.append("  (unsummarized — run `pase summarize --session "
                     f"{view['key']}`)")
    lines.append("")
    lines.append("Close")
    if view["summarized"]:
        lines.extend(_paragraph(view.get("close_text") or "unknown"))
    else:
        lines.append("  unknown")
    lines.append("")
    lines.append("Next")
    lines.extend(_paragraph(view.get("next_action") or "-"))
    if not view["summarized"]:
        if view["status"] in BLOCKED_STATUSES:
            lines.append("  hint: answer the pending question in the session")
        else:
            lines.append("  hint: `pase summarize --session "
                         f"{view['key']}`")

    lines.append("")
    lines.append("Session")
    lines.append(f"  key: {view['key']}")
    if view["transcript_path"]:
        lines.append(f"  transcript: {view['transcript_path']}")
    if view["tmux_target"]:
        lines.append(
            f"  tmux: tmux switch-client -t {view['tmux_target']}"
        )
    if view["tmux_pane"]:
        lines.append(f"  pane: {view['tmux_pane']}")
    return "\n".join(lines)


def render_past_session_show(view: dict) -> str:
    """Detail for a session that is no longer stored or running.

    The TUI can open the full detail of any past row, even one PASE never
    ingested. When there is no cached summary the title is the whole story;
    the useful action is to reopen the conversation in its agent.
    """
    lines = [
        f"{view.get('key', '?')}  {view.get('kind', '?')}  "
        f"{view.get('status', 'inactive')}  {view.get('age', '?')}"
        f"  {view.get('project') or '-'}"
    ]
    if view.get("badges"):
        lines[0] += "  " + " ".join(view["badges"])
    lines.append(f"  {view.get('title') or '(untitled)'}")
    lines.append("")
    lines.append("What")
    lines.extend(_paragraph(view.get("what") or view.get("title")))
    lines.append("")
    lines.append("Story")
    if view.get("summarized"):
        lines.extend(_paragraph(view.get("story")))
    else:
        lines.append("  (not summarized — this conversation was never ingested)")
    lines.append("")
    lines.append("Close")
    lines.extend(_paragraph(
        view.get("close_text") if view.get("summarized") else "unknown"
    ))
    lines.append("")
    lines.append("Next")
    lines.extend(_paragraph(
        "Enter reopens this session in its agent; PASE closes."
    ))
    lines.append("")
    lines.append("Session")
    lines.append(f"  key: {view.get('key', '')}")
    if view.get("cwd"):
        lines.append(f"  cwd: {view['cwd']}")
    if view.get("transcript_path"):
        lines.append(f"  transcript: {view['transcript_path']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# summary queue / worker
# --------------------------------------------------------------------------

SUMMARY_ORDER = (
    "ORDER BY COALESCE(s.last_activity, s.last_seen, 0) ASC, s.key ASC"
)


def summary_batch(cfg) -> int:
    """The per-open summary cap (``[live] summary_batch``, default 5)."""
    try:
        value = int(getattr(cfg, "live_summary_batch", 5) or 5)
    except (TypeError, ValueError):
        value = 5
    return max(1, value)


def pending_summaries(conn, cfg, limit: int | None = None) -> list:
    """Live sessions with no summary, least recently active first.

    ``question`` and ``approval`` sessions are interactive prompts: they are
    never queued automatically. A completed summary is never re-run, even when
    it is stale; ``r`` / ``--session`` refresh one explicitly.

    ``limit=None`` applies ``[live] summary_batch``; ``limit<=0`` disables the
    cap (``pase summarize --all``).
    """
    rows = conn.execute(
        "SELECT s.*, m.session_key AS summary_key, "
        "COALESCE((SELECT MAX(e.id) FROM events e "
        "          WHERE e.session_key=s.key), 0) AS max_event "
        "FROM sessions s LEFT JOIN session_summaries m "
        "  ON m.session_key=s.key "
        "WHERE s.detached=0 AND TRIM(COALESCE(s.session_id, ''))<>'' "
        "AND COALESCE(s.status, '') NOT IN ('question', 'approval') "
        "AND m.session_key IS NULL "
        + SUMMARY_ORDER
    ).fetchall()
    if limit is None:
        limit = summary_batch(cfg)
    if limit is not None and int(limit) > 0:
        rows = rows[: int(limit)]
    return list(rows)


# Older callers/test helpers used the brief-flavoured name.
pending_sessions = pending_summaries


class BriefLock(sync.SyncLock):
    """The shared ``<state.db>.brief.lock`` for every automatic summarizer."""

    def __init__(self, cfg):
        db_path = Path(cfg.db_path).expanduser()
        super().__init__(
            db_path.with_name(db_path.name + ".brief.lock"),
            label="summaries",
        )


SummaryLock = BriefLock


def summarize_pending(
    conn,
    cfg,
    summarizer=None,
    stop_event: threading.Event | None = None,
    progress=None,
    log=None,
    limit: int | None = None,
) -> dict:
    """Summarize the pending live sessions once, sequentially, under the lock.

    ``summarizer`` defaults to :func:`summaries.summarize_session`; tests inject
    a fake so no model is called. Every successful summary is written to
    ``session_summaries``. This path never creates a work item, a snapshot or a
    queue row.

    ``limit=None`` uses ``[live] summary_batch``; ``limit<=0`` means every
    pending session (an explicit ``--all``).
    """
    summarizer = summarizer or summaries.summarize_session
    log = log or (lambda *_: None)
    report = {
        "total": 0,
        "done": 0,
        "failed": 0,
        "written": [],
        "results": [],
        "error": None,
        "backend_unavailable": False,
        "stopped": False,
    }
    with BriefLock(cfg):
        sessions = pending_summaries(conn, cfg, limit=limit)
        report["total"] = len(sessions)
        if not sessions:
            return report
        try:
            analysis.preflight(cfg)
        except analysis.LLMUnavailable as exc:
            report["error"] = str(exc)
            report["backend_unavailable"] = True
            return report

        for session in sessions:
            if stop_event is not None and stop_event.is_set():
                report["stopped"] = True
                break
            key = session["key"]
            # Announce the current row before the (possibly slow) call so the
            # header can show ``summarizing 3/5 · project · title``.
            if progress is not None:
                progress(report["done"], report["total"], key, False, session)
            try:
                summary = summarizer(conn, cfg, session)
            except analysis.LLMUnavailable as exc:
                # The backend went away: leave the remaining sessions
                # unsummarized and stop instead of retrying in a tight loop.
                report["error"] = f"{key}: {exc}"
                report["backend_unavailable"] = True
                log(f"summaries stopped ({key}): {exc}")
                break
            except analysis.LLMInvalid as exc:
                # One unusable reply must not stop the rest of the batch.
                report["failed"] += 1
                report["results"].append(
                    {"key": key, "session": session, "summary": None,
                     "error": str(exc)}
                )
                log(f"summary failed ({key}): {exc}")
                report["done"] += 1
                if progress is not None:
                    progress(report["done"], report["total"], key, False,
                             session)
                continue
            except Exception as exc:  # one broken session never stops the rest
                report["failed"] += 1
                report["error"] = report["error"] or f"{key}: {exc}"
                report["results"].append(
                    {"key": key, "session": session, "summary": None,
                     "error": f"unexpected: {exc}"}
                )
                log(f"summary failed ({key}): {exc}")
                report["done"] += 1
                if progress is not None:
                    progress(report["done"], report["total"], key, False,
                             session)
                continue

            cache_summary(conn, session, summary)
            report["written"].append(key)
            report["results"].append(
                {"key": key, "session": session, "summary": summary,
                 "error": None}
            )
            report["done"] += 1
            if progress is not None:
                progress(report["done"], report["total"], key, True, session)
    return report


class SummaryWorker:
    """Daemon thread that fills conversation summaries while the TUI draws.

    It owns its SQLite connection (SQLite connections are not shared between
    threads) and takes the same ``BriefLock`` as ``pase summarize``. The main
    loop polls :meth:`snapshot`; a new item in ``written`` tells it to refresh
    the live rows. :meth:`stop` asks it to finish the current call and exit; it
    is a daemon, so quitting never waits on a slow backend.
    """

    def __init__(self, cfg, summarizer=None, progress=None, log=None,
                 limit: int | None = None):
        self.cfg = cfg
        self.summarizer = summarizer
        self.progress_cb = progress
        self.log = log
        self.limit = limit
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.state = "idle"       # idle | running | done | error | locked
        self.total = 0
        self.done = 0
        self.current = ""
        self.current_project = ""
        self.current_title = ""
        self.error = ""
        self.written: list[str] = []

    # -- lifecycle -----------------------------------------------------
    def start(self) -> "SummaryWorker":
        if self.thread is None:
            self.thread = threading.Thread(
                target=self._run, name="pase-summary", daemon=True
            )
            self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def wait(self, timeout: float | None = None) -> None:
        if self.thread is not None:
            self.thread.join(timeout)

    def active(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    # -- shared progress ----------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state,
                "total": self.total,
                "done": self.done,
                "current": self.current,
                "current_project": self.current_project,
                "current_title": self.current_title,
                "error": self.error,
                "written": len(self.written),
            }

    def short_status(self) -> str:
        snap = self.snapshot()
        if snap["state"] == "running":
            bits = [f"summarizing {snap['done']}/{snap['total']}"]
            if snap["current_project"]:
                bits.append(snap["current_project"])
            if snap["current_title"]:
                bits.append(snap["current_title"])
            elif snap["current"]:
                bits.append(snap["current"])
            return " · ".join(bits)
        if snap["state"] == "locked":
            return "summaries skipped (another summarizer is running)"
        if snap["state"] == "error":
            return f"summaries stopped: {snap['error']}"
        return ""

    def _set(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self, key, value)

    def _progress(self, done: int, total: int, key: str,
                  written: bool = False, session=None) -> None:
        project = ""
        title = ""
        if session is not None:
            project = _project(
                _row_value(session, "cwd"), _row_value(session, "project")
            )
            title = _row_value(session, "name")
        with self._lock:
            self.done = done
            self.total = total
            self.current = key
            self.current_project = project
            self.current_title = title
            if written:
                self.written.append(key)
        if self.progress_cb is not None:
            try:
                self.progress_cb(done, total, key, written, session)
            except Exception:
                pass

    # -- the thread ----------------------------------------------------
    def _run(self) -> None:
        conn = None
        try:
            self._set(state="running")
            try:
                conn = db.open_db(self.cfg.db_path)
            except Exception as exc:
                self._set(state="error", error=f"cannot open state DB: {exc}")
                return
            try:
                report = summarize_pending(
                    conn,
                    self.cfg,
                    summarizer=self.summarizer,
                    stop_event=self._stop,
                    progress=self._progress,
                    log=self.log,
                    limit=self.limit,
                )
            except sync.LockHeld:
                self._set(state="locked")
                return
            except Exception as exc:
                self._set(state="error", error=str(exc))
                return
            self._set(
                total=int(report.get("total") or 0),
                done=int(report.get("done") or 0),
                current="",
                current_project="",
                current_title="",
            )
            if report.get("backend_unavailable"):
                self._set(state="error",
                          error=report.get("error") or "backend unavailable")
            else:
                self._set(state="done")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def cache_summary(conn, session, summary, now_ts: int | None = None) -> str:
    """Cache one conversation summary. The only persistence on this path."""
    summary.source = SOURCE_LLM
    db.save_summary(conn, session["key"], summary, now_ts)
    return session["key"]


def summary_payload(
    session,
    summary=None,
    *,
    cached: bool = False,
    error: str | None = None,
) -> dict:
    """The stable plain/JSON shape for one summarized session."""
    key = _row_value(session, "key") if session is not None else ""
    status = (_row_value(session, "status") if session is not None else "") \
        or "unknown"
    project = ""
    if session is not None:
        project = _project(
            _row_value(session, "cwd"), _row_value(session, "project")
        )
    payload = {
        "key": key,
        "project": project,
        "status": status,
        "title": "",
        "what": "",
        "story": "",
        "close_verdict": "",
        "close_reason": "",
        "next_action": "",
        "cached": cached,
    }
    if error is not None:
        payload["error"] = error
        return payload
    if summary is not None:
        payload.update({
            "title": summary.title,
            "what": summary.what,
            "story": summary.story,
            "close_verdict": summary.close_verdict,
            "close_reason": summary.close_reason,
            "next_action": summary.next_action,
        })
    return payload


def render_result(payload: dict) -> str:
    """Plain-text summary report for ``pase summarize`` / ``pase analyze``."""
    label = CLOSE_LABELS.get(payload.get("close_verdict") or "", "")
    head = (
        f"{payload['key']}  {payload['project'] or '-'}  "
        f"{payload['status']}"
    )
    if label:
        head += "  " + label
    lines = [head]
    if payload.get("error"):
        lines.append(f"  error: {payload['error']}")
        return "\n".join(lines)
    lines.extend([
        f"  title: {payload['title'] or '-'}",
        f"  what: {payload['what'] or '-'}",
        f"  story: {payload['story'] or '-'}",
        f"  close: {_summary_close_line(payload)}",
        f"  next: {payload['next_action'] or '-'}",
    ])
    if payload.get("cached"):
        lines.append("  cached: session summary")
    return "\n".join(lines)


def _summary_close_line(payload: dict) -> str:
    verdict = payload.get("close_verdict") or ""
    reason = payload.get("close_reason") or ""
    if verdict == CLOSE_SAFE:
        prefix = "safe to close"
    elif verdict == "needs_user":
        prefix = "needs you"
    elif verdict == CLOSE_KEEP:
        prefix = "keep open"
    else:
        prefix = "unknown"
    return prefix + (f" — {reason}" if reason else "")
