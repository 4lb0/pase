"""Inbox prioritization, rendering, and the resume briefing."""

from __future__ import annotations

import json
import shutil
import subprocess
import time

from . import db, gitinfo
from .models import (
    ATTENTION_STATUSES,
    CLASSIFICATION_RANK,
    DEFAULT_CLASSIFICATION,
    ITEM_ACTIVE,
    SOURCE_DETERMINISTIC,
)

MAX_ROWS = 30
RETURN_EMPTY = (
    "No checkpoints yet. Run `pase checkpoint '<next action>'` "
    "when you stop working."
)
STALE_SECONDS = 3 * 86400
LEGACY_ORIGIN = "session"


def _has_user_snapshot(conn, item_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM snapshots WHERE work_item_id=? AND source='user' LIMIT 1",
        (item_id,),
    ).fetchone()
    return row is not None


def _checkpointed(conn, item) -> bool:
    if (item["origin"] or "") == "checkpoint":
        return True
    return _has_user_snapshot(conn, item["id"])


def _glyph(view: dict) -> tuple[str, str]:
    """Return ``(glyph, semantic)`` for one item.

    ``●`` active with a next action, ``!`` blocked/needs a decision, ``○``
    stale (>3 days since the checkpoint), ``?`` no checkpoint/legacy, ``✓``
    done (only reachable from an explicit closed-item view).
    """
    if view["item"]["status"] == "done":
        return "✓", "done"
    if view["blocked"]:
        return "!", "blocked"
    if not view["checkpoint_at"]:
        return "?", "legacy"
    if view["stale"]:
        return "○", "stale"
    return "●", "active"


def _badges(view: dict) -> list[str]:
    badges: list[str] = []
    if view["blocked"]:
        badges.append("[blocked]")
    if view["unclear"]:
        badges.append("[unclear]")
    if view.get("origin") == "analysis":
        badges.append("[analysis]")
    if view["legacy"]:
        badges.append("[legacy]")
    if view["stale"]:
        badges.append("[stale]")
    return badges


def build_view(conn, item, now: float) -> dict | None:
    sessions = db.item_sessions(conn, item["id"])
    snapshot = db.latest_snapshot(conn, item["id"])
    why = effective_why(item, snapshot)
    git = _git_of(snapshot)
    session_activity = [
        int(s["last_activity"] or s["last_seen"] or 0) for s in sessions
    ]
    checkpoint_at = int(item["checkpoint_at"] or 0)
    last_activity = max(session_activity) if session_activity else 0
    last_activity = max(
        last_activity, checkpoint_at, int(item["updated_at"] or 0)
    )
    statuses = [s["status"] or "unknown" for s in sessions]
    detached = [bool(s["detached"]) for s in sessions]
    project = (
        (item["project"] or "").strip()
        or next((s["project"] for s in sessions if s["project"]), "")
    )
    classification = (
        snapshot["classification"] if snapshot is not None else DEFAULT_CLASSIFICATION
    )
    unclear = bool(snapshot["unclear"]) if snapshot is not None else not bool(why)
    origin = item["origin"] or LEGACY_ORIGIN
    # ``legacy`` means the old session auto-flow; analysis items are tracked
    # separately and get their own ``[analysis]`` badge.
    legacy = origin == LEGACY_ORIGIN and not _checkpointed(conn, item)
    stale = bool(checkpoint_at) and (now - checkpoint_at) > STALE_SECONDS
    view = {
        "item": item,
        "sessions": sessions,
        "snapshot": snapshot,
        "why": why,
        "classification": classification,
        "rank": CLASSIFICATION_RANK.get(classification, 3),
        "source": snapshot["source"] if snapshot is not None else None,
        "unanalyzed": snapshot is None or snapshot["source"] == SOURCE_DETERMINISTIC,
        "project": project,
        "cwd": (item["cwd"] or "") or next(
            (s["cwd"] for s in sessions if s["cwd"]), ""
        ),
        "checkpoint_at": checkpoint_at,
        "origin": origin,
        "legacy": legacy,
        "blocked": bool(item["blocked"]),
        "stale": stale,
        "last_activity": last_activity,
        "age": human_age(checkpoint_at or last_activity, now),
        "statuses": statuses,
        "detached": detached,
        "dirty": bool(git.get("dirty")),
        "git": git,
        "next_action": (snapshot["next_action"] if snapshot is not None else ""),
        "done": (snapshot["done"] if snapshot is not None else ""),
        "decisions": (snapshot["decisions"] if snapshot is not None else ""),
        "remaining": (snapshot["remaining"] if snapshot is not None else ""),
        "unclear": unclear,
        "note": item["note"] or "",
    }
    view["glyph"], view["glyph_kind"] = _glyph(view)
    view["badges"] = _badges(view)
    return view


def list_views(
    conn,
    cfg,
    now: float | None = None,
    include_closed: bool = False,
    show_all: bool = False,
    limit: int | None = None,
) -> list[dict]:
    now = now if now is not None else time.time()
    sql = "SELECT * FROM work_items"
    rows = conn.execute(sql).fetchall()
    views: list[dict] = []
    only_checkpointed = bool(getattr(cfg, "only_checkpointed", True))
    for item in rows:
        if not include_closed:
            if item["status"] != ITEM_ACTIVE or item["merged_into"]:
                continue
            if item["snoozed_until"] and int(item["snoozed_until"]) > int(now):
                continue
        view = build_view(conn, item, now)
        if view is None:
            continue
        if not show_all and view["origin"] == "analysis":
            # Explicit `pase analyze --save` items are opt-in evidence, never
            # part of the default return list. `pase --all` shows them.
            continue
        if not include_closed and not show_all and only_checkpointed:
            # The return view is deliberately short: only deliberate
            # checkpoints. Legacy session items stay in the DB and in --all.
            if view["legacy"]:
                continue
        if not include_closed and not show_all:
            # Never render a blank row: without a snapshot an item is only
            # interesting when it is actually awaiting the user. Checkpoint
            # items are allowed even with no sessions.
            if view["snapshot"] is None and not any(
                status in ATTENTION_STATUSES for status in view["statuses"]
            ):
                continue
            live = [s for s, det in zip(view["sessions"], view["detached"]) if not det]
            # A checkpoint is the user deliberately pausing: show it even if
            # the agent happens to still be running. hide_working is for the
            # auto/legacy items we do not want to surface unprompted.
            if (cfg.hide_working
                    and (item["origin"] or "") != "checkpoint"
                    and live
                    and all(s["status"] == "working" for s in live)
                    and not view["blocked"]):
                continue
        views.append(view)

    views.sort(key=lambda v: (
        0 if v["checkpoint_at"] else 1,
        -v["checkpoint_at"],
        0 if v["dirty"] else 1,
        -v["last_activity"],
    ))
    if limit is not None and limit >= 0:
        views = views[:limit]
    return views


def human_age(ts, now: float | None = None) -> str:
    if not ts:
        return "?"
    now = now if now is not None else time.time()
    seconds = max(0, int(now - float(ts)))
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def parse_duration(text: str) -> int:
    """Parse ``30m``, ``2h``, ``1d``, ``1d2h`` or a bare number of hours."""
    import re

    text = (text or "").strip().lower()
    if not text:
        raise ValueError("empty duration")
    if text.isdigit():
        return int(text) * 3600
    total = 0
    consumed = 0
    for match in re.finditer(r"(\d+)\s*([smhdw])", text):
        value = int(match.group(1))
        unit = match.group(2)
        total += value * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        consumed += match.end() - match.start()
    if total <= 0 or consumed < len(text.replace(" ", "")):
        raise ValueError(f"invalid duration: {text!r} (use 30m, 2h or 1d)")
    return total


def effective_why(item, snapshot) -> str:
    if item is not None and (item["why_goal"] or "").strip():
        return item["why_goal"].strip()
    if snapshot is not None:
        return (snapshot["why_goal"] or "").strip()
    return ""


def _git_of(snapshot) -> dict:
    if snapshot is None:
        return {}
    try:
        data = json.loads(snapshot["git_json"] or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _truncate(text: str, width: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)].rstrip() + "…"


def _dirty_mark(view: dict) -> str:
    return "*" if view["dirty"] else " "


def render_inbox(conn, cfg, now: float | None = None,
                 show_all: bool = False) -> str:
    """The return view: at most ``[inbox] max_rows`` checkpointed items.

    ``show_all`` prints every active item, including legacy session-created
    ones, with a ``[legacy]`` badge. Never falls back to session items when the
    return list is empty.
    """
    now = now if now is not None else time.time()
    all_views = list_views(conn, cfg, now, show_all=show_all)
    total = len(all_views)
    cap = None if show_all else int(getattr(cfg, "max_rows", 5) or 0)
    views = all_views if cap is None else all_views[: max(0, cap)]
    if not views:
        return RETURN_EMPTY if not show_all else "No active items."

    width_id = max(len(v["item"]["id"]) for v in views)
    project_width = max(
        6, min(20, max(len(v["project"] or "-") for v in views))
    )
    lines: list[str] = []
    for view in views:
        item_id = view["item"]["id"]
        project = (view["project"] or "-")[:project_width]
        age = view["age"] if view["checkpoint_at"] else "-"
        prefix = (
            f"{item_id:<{width_id}}  {project:<{project_width}}"
            f"{_dirty_mark(view)}  {age:>4}  {view['glyph']}  "
        )
        why = _truncate(
            view["why"] or "(unclear — add --why)", 92
        )
        head = f"{prefix}why: {why}"
        if view["badges"]:
            head += "  " + " ".join(view["badges"])
        lines.append(head)
        next_action = view["next_action"] or "(no next action)"
        lines.append(
            " " * len(prefix) + "next: " + _truncate(next_action, 92)
        )

    if not show_all and total > len(views):
        lines.append(
            f"… {total - len(views)} more item"
            f"{'' if total - len(views) == 1 else 's'} · pase --all"
        )
    return "\n".join(lines)


def views_json(conn, cfg, now: float | None = None,
               show_all: bool = False) -> dict:
    """Stable JSON shape for ``pase --json`` (same view as the return list)."""
    now = now if now is not None else time.time()
    all_views = list_views(conn, cfg, now, show_all=show_all)
    cap = None if show_all else int(getattr(cfg, "max_rows", 5) or 0)
    views = all_views if cap is None else all_views[: max(0, cap)]

    def session_payload(session) -> dict:
        return {
            "key": session["key"],
            "kind": session["kind"],
            "session_id": session["session_id"],
            "status": session["status"],
            "cwd": session["cwd"],
            "project": session["project"],
            "tmux_target": session["tmux_target"],
            "detached": bool(session["detached"]),
        }

    items = []
    for view in views:
        snapshot = view["snapshot"]
        items.append({
            "id": view["item"]["id"],
            "project": view["project"],
            "cwd": view["cwd"],
            "status": view["item"]["status"],
            "origin": view["origin"],
            "legacy": view["legacy"],
            "blocked": view["blocked"],
            "unclear": view["unclear"],
            "stale": view["stale"],
            "dirty": view["dirty"],
            "glyph": view["glyph"],
            "age": view["age"],
            "checkpoint_at": view["checkpoint_at"] or None,
            "updated_at": view["item"]["updated_at"],
            "why": view["why"],
            "done": view["done"],
            "decisions": view["decisions"],
            "remaining": view["remaining"],
            "next_action": view["next_action"],
            "classification": view["classification"],
            "source": view["source"],
            "git": view["git"],
            "sessions": [session_payload(s) for s in view["sessions"]],
            "resume": f"pase resume {view['item']['id']}",
        })
    return {
        "generated_at": int(now),
        "all": bool(show_all),
        "count": len(items),
        "total": len(all_views),
        "items": items,
    }


def render_show(conn, item_id: str, cfg, now: float | None = None,
                live_git: bool = True) -> str:
    item = db.resolve_item(conn, item_id)
    if item is None:
        return f"no such work item: {item_id}"
    now = now if now is not None else time.time()
    view = build_view(conn, item, now)

    lines = [f"{item['id']}  {item['status']}"
             + (f"  → merged into {item['merged_into']}" if item["merged_into"] else "")]
    if view["badges"]:
        lines[0] += "  " + " ".join(view["badges"])
    if view["checkpoint_at"]:
        lines.append(
            "checkpoint "
            + time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(view["checkpoint_at"])
            )
        )
    if item["snoozed_until"]:
        lines.append(f"snoozed until {time.strftime('%Y-%m-%d %H:%M', time.localtime(item['snoozed_until']))}")
    lines.append("")
    lines.append("Why & Goal")
    lines.append(
        f"  {view['why'] or '(unknown)'}"
        + ("  [unclear]" if view["unclear"] else "")
    )
    lines.append("")
    lines.append("Status")
    lines.append(
        f"  {_status_line(view)} · {view['classification']}"
        f" · {view['source'] or 'no snapshot'}"
        + (" · [unanalyzed]" if view["unanalyzed"] else "")
    )
    snap = view["snapshot"]
    lines.extend(_snapshot_lines(snap))
    if view["note"]:
        lines.append("")
        lines.append("Notes")
        for line in view["note"].splitlines():
            lines.append(f"  {line}")

    lines.append("")
    lines.append("Sessions")
    if not view["sessions"]:
        lines.append("  (checkpoint only — no session attached)")
    for session in view["sessions"]:
        flag = " (detached)" if session["detached"] else ""
        lines.append(
            f"  {session['key']}  {session['status'] or 'unknown'}{flag}"
            f"  {session['tmux_target'] or ''}".rstrip()
        )
        if session["transcript_path"]:
            lines.append(f"    transcript: {session['transcript_path']}")
        if session["issue"]:
            lines.append(f"    issue: {session['issue']}")

    lines.append("")
    lines.append("Git")
    if live_git:
        seen_cwds: set[str] = set()
        for session in view["sessions"][:3]:
            cwd = session["cwd"] or ""
            if not cwd or cwd in seen_cwds:
                continue
            seen_cwds.add(cwd)
            info = gitinfo.collect(cwd)
            lines.append(f"  {cwd}: {gitinfo.summary_line(info)}")
            for line in (info.get("status_short") or "").splitlines()[:8]:
                lines.append(f"    {line}")
        if not seen_cwds and view["cwd"]:
            info = gitinfo.collect(view["cwd"])
            lines.append(f"  {view['cwd']}: {gitinfo.summary_line(info)}")
        elif not seen_cwds:
            lines.append("  (no working directory)")
    else:
        lines.append(f"  {gitinfo.summary_line(view['git'])}")
    lines.append("")
    lines.append(f"Resume with: pase resume {item['id']}")
    return "\n".join(lines)


def _snapshot_lines(snapshot) -> list[str]:
    if snapshot is None:
        return ["", "Done", "  (not analyzed yet)", "", "Next action", "  (unknown)"]
    lines = ["", "Done"]
    lines.extend(_bullets(snapshot["done"]))
    lines.append("")
    lines.append("Decisions")
    lines.extend(_bullets(snapshot["decisions"]))
    lines.append("")
    lines.append("Remaining")
    lines.extend(_bullets(snapshot["remaining"]))
    lines.append("")
    lines.append("Next action")
    lines.append(f"  {snapshot['next_action'] or '(unknown)'}")
    return lines


def _bullets(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return ["  (none recorded)"]
    return [f"  {line.strip()}" for line in text.splitlines() if line.strip()]


def _status_line(view: dict) -> str:
    statuses = view["statuses"]
    if not statuses:
        return "no session"
    parts = []
    for status in dict.fromkeys(statuses):
        count = statuses.count(status)
        parts.append(status if count == 1 else f"{status}×{count}")
    if any(view["detached"]):
        parts.append("detached")
    return " + ".join(parts)


def continuation_prompt(view: dict) -> str:
    fields = {
        "why_goal": view["why"],
        "done": view["done"],
        "decisions": view["decisions"],
        "remaining": view["remaining"],
        "next_action": view["next_action"],
    }
    session = view["sessions"][0] if view["sessions"] else None
    lines = [
        "We are resuming a coding session captured by PASE.",
        "",
        f"Project: {view['project'] or '(unknown)'}",
        f"Repo state: {gitinfo.summary_line(view['git'])}",
        f"Why & goal: {fields['why_goal'] or '(unknown)'}",
        f"Done: {fields['done'] or '(unknown)'}",
        f"Decisions: {fields['decisions'] or '(none recorded)'}",
        f"Remaining: {fields['remaining'] or '(unknown)'}",
        f"Next action: {fields['next_action'] or '(decide from the repo state)'}",
    ]
    if session is not None:
        lines.append(f"Previous session: {session['key']}")
    lines.extend([
        "",
        "Continue from the next action. Verify the repository state first; do "
        "not redo work listed as done and do not commit or push without asking.",
    ])
    return "\n".join(lines)


def render_resume(conn, item_id: str, cfg, now: float | None = None) -> str:
    item = db.resolve_item(conn, item_id)
    if item is None:
        return f"no such work item: {item_id}"
    now = now if now is not None else time.time()
    view = build_view(conn, item, now)

    lines = [f"PASE resume · {item['id']} · {view['project'] or '-'}", ""]
    lines.append("Why & Goal")
    lines.append(
        f"  {view['why'] or '(unknown)'}"
        + ("  [unclear]" if view["unclear"] else "")
    )
    lines.append("")
    lines.append("Status")
    lines.append(
        f"  {_status_line(view)} · {view['classification']}"
        + (" · [unanalyzed]" if view["unanalyzed"] else "")
    )
    lines.append("")
    lines.append("Verified state")
    lines.append(f"  git: {gitinfo.summary_line(view['git'])}")
    if view["done"]:
        lines.append(f"  done: {view['done']}")
    snap = view["snapshot"]
    for label, key in (("Done", "done"), ("Decisions", "decisions"),
                       ("Remaining", "remaining")):
        lines.append("")
        lines.append(label)
        lines.extend(_bullets(snap[key] if snap is not None else ""))
    lines.append("")
    lines.append("Next action")
    lines.append(f"  {view['next_action'] or '(unknown)'}")
    lines.append("")
    lines.append("Sessions")
    if not view["sessions"]:
        lines.append("  (checkpoint only — no session attached)")
    for session in view["sessions"]:
        flag = " (detached)" if session["detached"] else ""
        lines.append(f"  {session['key']}  {session['status'] or 'unknown'}{flag}")
        if session["transcript_path"]:
            lines.append(f"    {session['transcript_path']}")
        if session["tmux_target"] and not session["detached"]:
            lines.append(f"    tmux switch-client -t {session['tmux_target']}")
    lines.append("")
    lines.append("Continuation prompt")
    lines.append("  " + "-" * 60)
    for line in continuation_prompt(view).splitlines():
        lines.append(f"  {line}")
    lines.append("  " + "-" * 60)
    return "\n".join(lines)


def copy_text(text: str) -> tuple[bool, str]:
    candidates = [
        ("pbcopy",),
        ("wl-copy",),
        ("xclip", "-selection", "clipboard"),
        ("xsel", "--clipboard", "--input"),
    ]
    for command in candidates:
        if shutil.which(command[0]) is None:
            continue
        try:
            proc = subprocess.run(
                list(command), input=text.encode("utf-8"),
                capture_output=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return True, f"copied with {command[0]}"
    return False, "no clipboard tool found (pbcopy/wl-copy/xclip/xsel)"
