"""``pase checkpoint`` — the deliberate, session-free input to PASE v2.

A checkpoint is a tiny cache of intent written by the user when they stop
working: why the work exists, what is verified done, what remains, and the one
next action. It never calls the model. Sessions are evidence, never the source
of the next action.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import db, gitinfo, preprocess, sessions_ls
from .models import (
    ITEM_ACTIVE,
    SOURCE_USER,
    SnapshotData,
)

ORIGIN_CHECKPOINT = "checkpoint"


class CheckpointError(RuntimeError):
    """The checkpoint could not be resolved or written."""


def _abs_path(value: str | None) -> str:
    raw = value or os.getcwd()
    return str(Path(raw).expanduser().resolve())


def _project_name(cwd: str) -> str:
    name = os.path.basename(cwd.rstrip("/"))
    return name or cwd


def _active_item(conn, item_id: str | None):
    if not item_id:
        return None
    row = conn.execute(
        "SELECT * FROM work_items WHERE id=?", (item_id,)
    ).fetchone()
    if row is None or row["status"] != ITEM_ACTIVE or row["merged_into"]:
        return None
    return row


def _session_events(conn, session_key: str) -> list:
    return conn.execute(
        "SELECT * FROM events WHERE session_key=? ORDER BY id", (session_key,)
    ).fetchall()


def _session_first_prompt(conn, session_key: str | None) -> str:
    if not session_key:
        return ""
    return preprocess.first_user_prompt(_session_events(conn, session_key))


def _session_max_event(conn, session_key: str | None) -> int:
    if not session_key:
        return 0
    row = conn.execute(
        "SELECT MAX(id) AS m FROM events WHERE session_key=?", (session_key,)
    ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def _pane_session(conn, cfg):
    """The session in ``$TMUX_PANE``, preferring the already-discovered row.

    ``sync`` stores the pane target from sessions-ls, so a DB hit is the same
    evidence without a second subprocess. Discovery is the fallback for a pane
    that appeared since the last sync.
    """
    pane = (os.environ.get("TMUX_PANE") or "").strip()
    if not pane:
        return None
    row = conn.execute(
        "SELECT * FROM sessions WHERE tmux_pane=? ORDER BY "
        "COALESCE(last_activity, last_seen, 0) DESC LIMIT 1",
        (pane,),
    ).fetchone()
    if row is not None:
        return row
    try:
        discovered = sessions_ls.discover(cfg)
    except Exception:
        return None
    for candidate in discovered:
        if (candidate.tmux_pane or "") != pane:
            continue
        row = conn.execute(
            "SELECT * FROM sessions WHERE key=?", (candidate.key,)
        ).fetchone()
        if row is not None:
            return row
    return None


def _project_item(conn, cwd: str, project: str):
    """Most recent active checkpointed item for the same project or cwd."""
    return conn.execute(
        "SELECT * FROM work_items "
        "WHERE status=? AND merged_into IS NULL AND origin=? "
        "AND ((cwd IS NOT NULL AND cwd<>'' AND (cwd=? OR cwd LIKE ? "
        "      OR ? LIKE cwd || '/%')) "
        "     OR (project IS NOT NULL AND project<>'' AND project=?)) "
        "ORDER BY COALESCE(checkpoint_at, 0) DESC, updated_at DESC LIMIT 1",
        (
            ITEM_ACTIVE,
            ORIGIN_CHECKPOINT,
            cwd,
            cwd.rstrip("/") + "/%",
            cwd,
            project,
        ),
    ).fetchone()


def _resolve_explicit(conn, session_ref: str | None):
    if not session_ref:
        return None
    return db.resolve_session(conn, session_ref)


def attach_session(conn, item_id: str, session_key: str | None) -> None:
    if not session_key:
        return
    conn.execute(
        "UPDATE sessions SET work_item_id=?, updated_at=? WHERE key=?",
        (item_id, db.now(), session_key),
    )
    conn.commit()


def record(
    conn,
    cfg,
    next_action: str,
    *,
    why: str | None = None,
    done: str | None = None,
    remaining: str | None = None,
    blocked: bool = False,
    session_ref: str | None = None,
    project_path: str | None = None,
    now_ts: int | None = None,
) -> dict:
    """Create or update one checkpointed work item. Never calls the LLM."""
    action = " ".join((next_action or "").split())
    if not action:
        raise CheckpointError("a checkpoint needs one concrete next action")

    now = int(now_ts if now_ts is not None else db.now())
    cwd = _abs_path(project_path)
    project = _project_name(cwd)

    explicit = _resolve_explicit(conn, session_ref)
    pane = _pane_session(conn, cfg) if explicit is None else None

    item = _active_item(conn, explicit["work_item_id"]) if explicit else None
    if item is None and pane is not None:
        item = _active_item(conn, pane["work_item_id"])
    if item is None:
        item = _project_item(conn, cwd, project)

    created = item is None
    if created:
        item_id = db.create_work_item(
            conn, now_ts=now, origin=ORIGIN_CHECKPOINT,
            cwd=cwd, project=project, checkpoint_at=now,
        )
        item = conn.execute(
            "SELECT * FROM work_items WHERE id=?", (item_id,)
        ).fetchone()
    else:
        item_id = item["id"]

    # Sessions are evidence: attach an explicitly named session, never create
    # an item from one. The tmux pane is only used when it already owns an item.
    attached_key = explicit["key"] if explicit is not None else None
    if attached_key:
        attach_session(conn, item_id, attached_key)
    inference_key = attached_key or (pane["key"] if pane is not None else None)

    previous = db.latest_snapshot(conn, item_id)
    # Only a previous *user* checkpoint is authoritative. A legacy/auto
    # analysis must not leak its claims (done/remaining/classification) into
    # the user's checkpoint.
    prev_user = (
        previous
        if previous is not None and previous["source"] == SOURCE_USER
        else None
    )
    inferred_why = _session_first_prompt(conn, inference_key)
    why_value = (
        " ".join(why.split()) if why is not None and why.strip()
        else (
            (item["why_goal"] or "").strip()
            or (previous["why_goal"] if previous is not None else "").strip()
            or inferred_why
        )
    )
    done_value = (
        " ".join(done.split()) if done is not None and done.strip()
        else ((prev_user["done"] if prev_user is not None else "") or "").strip()
    )
    remaining_value = (
        " ".join(remaining.split())
        if remaining is not None and remaining.strip()
        else (
            (prev_user["remaining"] if prev_user is not None else "") or ""
        ).strip()
    )
    decisions_value = (
        (prev_user["decisions"] if prev_user is not None else "") or ""
    ).strip()
    unclear = not bool(why_value)
    # A checkpoint with a concrete next action is incomplete by definition;
    # do not inherit a stale classification from an earlier snapshot.
    classification = "needs_decision" if blocked else "incomplete"
    git = gitinfo.collect(cwd)

    snap = SnapshotData(
        why_goal=why_value[:500],
        done=done_value[:1000],
        decisions=decisions_value[:1000],
        remaining=remaining_value[:1000],
        next_action=action[:300],
        classification=classification,
        unclear=unclear,
        source=SOURCE_USER,
        upto_event_id=_session_max_event(conn, inference_key),
        git=git,
    )
    from .analysis import insert_snapshot

    snapshot_id = insert_snapshot(conn, item_id, inference_key, snap, now_ts=now)

    conn.execute(
        "UPDATE work_items SET origin=?, cwd=?, project=?, why_goal=?, "
        "checkpoint_at=?, blocked=?, updated_at=? WHERE id=?",
        (
            ORIGIN_CHECKPOINT,
            (item["cwd"] or cwd),
            (item["project"] or project),
            why_value,
            now,
            1 if blocked else int(item["blocked"] or 0),
            now,
            item_id,
        ),
    )
    conn.commit()
    db.log_action(conn, "checkpoint", item_id, detail=action[:500], now_ts=now)

    item = conn.execute(
        "SELECT * FROM work_items WHERE id=?", (item_id,)
    ).fetchone()
    return {
        "id": item_id,
        "created": created,
        "project": item["project"] or project,
        "cwd": item["cwd"] or cwd,
        "next_action": action,
        "why": why_value,
        "done": done_value,
        "remaining": remaining_value,
        "blocked": bool(item["blocked"]),
        "unclear": unclear,
        "git": git,
        "session": inference_key,
        "snapshot_id": snapshot_id,
        "checkpoint_at": now,
    }


def format_result(result: dict) -> str:
    lines = [
        f"{result['id']}  {result['project'] or '-'}",
        f"  next: {result['next_action']}",
    ]
    if result["blocked"]:
        lines.append("  [blocked]")
    if result["unclear"]:
        lines.append("  [unclear]  add --why '<why this work exists>'")
    lines.append(f"pase resume {result['id']}")
    return "\n".join(lines)
