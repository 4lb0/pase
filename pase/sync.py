"""The single reconciliation entry point: discovery -> ingest -> analysis.

``sync`` is idempotent and safe to run at any time. A pid-aware lock file keeps
two runs from overlapping. Per-session failures are recorded and skipped so one
broken adapter can never abort the run.
"""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path

from . import analysis, db, gitinfo, sessions_ls
from .models import DiscoveredSession
from .readers.base import UnsupportedTranscript
from .readers.claude import ClaudeReader
from .readers.opencode import OpenCodeReader
from .readers.pi import PiReader

TRIGGER_STATUSES = ("awaiting", "question", "approval")
LOCK_STALE_SECONDS = 3600


class LockHeld(RuntimeError):
    pass


class SyncLock:
    """O_EXCL pid lock with stale-pid reclamation."""

    def __init__(self, path: Path, label: str = "sync"):
        self.path = Path(path)
        self.label = label
        self.owned = False
        self.token = f"{os.getpid()} {time.time():.0f}"

    def __enter__(self) -> "SyncLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(
                    self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                with os.fdopen(fd, "w") as fh:
                    fh.write(self.token)
                self.owned = True
                return self
            except FileExistsError:
                if self._is_live():
                    raise LockHeld(
                        f"{self.label} already running (pid in {self.path})"
                    )
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    raise LockHeld(f"stale lock at {self.path} could not be removed")
            except OSError as exc:
                if exc.errno == errno.EEXIST:
                    continue
                raise
        raise LockHeld(f"could not acquire {self.path}")

    def _is_live(self) -> bool:
        try:
            raw = self.path.read_text(errors="replace").split()
        except OSError:
            return False
        try:
            pid = int(raw[0])
        except (IndexError, ValueError):
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        # Guard against pid reuse on very old locks.
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        return age < LOCK_STALE_SECONDS

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.owned:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.owned = False


def lock_path(cfg) -> Path:
    db_path = Path(cfg.db_path).expanduser()
    return db_path.with_name(db_path.name + ".lock")


def run(
    cfg,
    analyze: bool | None = None,
    discover=None,
    now_ts: int | None = None,
    log=None,
) -> dict:
    """Run one reconciliation pass. Raises only on lock contention.

    By default this is deterministic: it discovers sessions and ingests new
    transcript deltas so ``resume`` has real refs, but it does not create work
    items and does not call the LLM. Pass ``analyze=True`` or set
    ``[sync] auto_analyze = true`` to opt into the analysis queue.
    """
    log = log or (lambda *_: None)
    if analyze is None:
        analyze = bool(getattr(cfg, "sync_auto_analyze", False))
    auto_items = bool(getattr(cfg, "sync_auto_items", False))
    now = now_ts if now_ts is not None else int(time.time())
    report = {
        "discovered": 0,
        "new": 0,
        "new_items": 0,
        "updated": 0,
        "detached": 0,
        "events": 0,
        "queued": 0,
        "analysis": {},
        "errors": [],
        "discovery_failed": False,
    }

    conn = db.open_db(cfg.db_path)
    try:
        with SyncLock(lock_path(cfg)):
            discovered = _discover(cfg, discover, report, log)
            if discovered is None:
                # Discovery failed: keep tracked sessions exactly as they are.
                if analyze:
                    report["analysis"] = analysis.process_queue(
                        conn, cfg, now_ts=now, log=log
                    )
                return report

            report["discovered"] = len(discovered)
            seen: set[str] = set()
            for ds in discovered:
                try:
                    changed, was_new, ingested, made_item = _upsert_and_ingest(
                        conn, cfg, ds, now, log
                    )
                except Exception as exc:  # isolate the broken session
                    report["errors"].append(f"{ds.key}: {exc}")
                    log(f"session {ds.key} failed: {exc}")
                    continue
                seen.add(ds.key)
                report["new" if was_new else "updated"] += 1
                report["new_items"] += int(made_item)
                report["events"] += ingested
                if changed:
                    report["queued"] += 1

            if seen:
                placeholders = ",".join("?" for _ in seen)
                cur = conn.execute(
                    "UPDATE sessions SET detached=1, updated_at=? "
                    f"WHERE detached=0 AND key NOT IN ({placeholders})",
                    (now, *seen),
                )
            else:
                cur = conn.execute(
                    "UPDATE sessions SET detached=1, updated_at=? WHERE detached=0",
                    (now,),
                )
            report["detached"] = max(0, cur.rowcount)
            conn.commit()
            _backfill_detached_snapshots(conn, cfg, now)

            if analyze:
                report["analysis"] = analysis.process_queue(
                    conn, cfg, now_ts=now, log=log
                )
            return report
    finally:
        conn.close()


def ingest_one(
    conn,
    cfg,
    ds: DiscoveredSession,
    now_ts: int | None = None,
    log=None,
):
    """Persist one discovered session and ingest its transcript.

    Unlike :func:`run`, this touches exactly one row: no work items, no
    analysis queue and no detach pass. The TUI uses it to read a past
    conversation it discovered from an agent store before summarizing it.
    Returns the stored ``sessions`` row.
    """
    now = now_ts if now_ts is not None else int(time.time())
    project = ds.project or (
        os.path.basename(ds.cwd.rstrip("/")) if ds.cwd else ""
    )
    last_activity = int(ds.last_activity) if ds.last_activity else None
    existing = conn.execute(
        "SELECT key FROM sessions WHERE key=?", (ds.key,)
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, tmux_target, tmux_pane, status, confirmed, "
            "transcript_kind, transcript_path, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, 1, "
            "0, ?, ?)",
            (
                ds.key, ds.kind, ds.session_id, ds.name, ds.cwd, project,
                ds.status, int(ds.confirmed), ds.transcript_kind,
                ds.transcript_path, last_activity, now, now, now,
            ),
        )
    else:
        conn.execute(
            "UPDATE sessions SET name=?, cwd=?, project=?, status=?, "
            "confirmed=?, transcript_kind=?, transcript_path=?, "
            "last_activity=COALESCE(?, last_activity), last_seen=?, "
            "detached=1, updated_at=? WHERE key=?",
            (
                ds.name, ds.cwd, project, ds.status, int(ds.confirmed),
                ds.transcript_kind, ds.transcript_path, last_activity, now,
                now, ds.key,
            ),
        )
    conn.commit()
    _ingest(conn, cfg, ds, log or (lambda *_: None))
    return conn.execute(
        "SELECT * FROM sessions WHERE key=?", (ds.key,)
    ).fetchone()


def _discover(cfg, discover, report: dict, log) -> list[DiscoveredSession] | None:
    try:
        if discover is not None:
            return list(discover())
        return sessions_ls.discover(cfg)
    except sessions_ls.DiscoveryError as exc:
        report["errors"].append(str(exc))
        report["discovery_failed"] = True
        log(f"discovery failed: {exc}")
        return None
    except Exception as exc:
        report["errors"].append(f"discovery failed: {exc}")
        report["discovery_failed"] = True
        log(f"discovery failed: {exc}")
        return None


def _upsert_and_ingest(conn, cfg, ds: DiscoveredSession, now: int, log) -> tuple[bool, bool, int, bool]:
    """Upsert one discovered session.

    Returns ``(needs_analysis, is_new, events, created_item)``.
    """
    auto_items = bool(getattr(cfg, "sync_auto_items", False))
    row = conn.execute(
        "SELECT * FROM sessions WHERE key=?", (ds.key,)
    ).fetchone()
    prev_status = row["status"] if row is not None else None
    was_new = row is None
    made_item = False

    project = ds.project or (os.path.basename(ds.cwd.rstrip("/")) if ds.cwd else "")
    item_id = row["work_item_id"] if row is not None else None
    if auto_items and not item_id:
        item_id = db.create_work_item(conn, now_ts=now)
        made_item = True
    if was_new:
        conn.execute(
            "INSERT INTO sessions (key, kind, session_id, work_item_id, name, "
            "cwd, project, tmux_target, tmux_pane, status, confirmed, "
            "transcript_kind, transcript_path, last_activity, last_seen, "
            "detached, analyzed_upto, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)",
            (
                ds.key, ds.kind, ds.session_id, item_id, ds.name, ds.cwd,
                project, ds.tmux_target, ds.tmux_pane, ds.status,
                int(ds.confirmed), ds.transcript_kind, ds.transcript_path,
                int(ds.last_activity) if ds.last_activity else None,
                now, now, now,
            ),
        )
    else:
        conn.execute(
            "UPDATE sessions SET name=?, cwd=?, project=?, tmux_target=?, "
            "tmux_pane=?, status=?, confirmed=?, transcript_kind=?, "
            "transcript_path=?, last_activity=COALESCE(?, last_activity), "
            "last_seen=?, detached=0, updated_at=?, work_item_id=? WHERE key=?",
            (
                ds.name, ds.cwd, project, ds.tmux_target, ds.tmux_pane,
                ds.status, int(ds.confirmed), ds.transcript_kind,
                ds.transcript_path,
                int(ds.last_activity) if ds.last_activity else None,
                now, now, item_id, ds.key,
            ),
        )
    conn.commit()
    row = conn.execute("SELECT * FROM sessions WHERE key=?", (ds.key,)).fetchone()

    ingested = _ingest(conn, cfg, ds, log)
    max_event = _max_event_id(conn, ds.key)

    item = None
    if row["work_item_id"]:
        item = conn.execute(
            "SELECT status, merged_into FROM work_items WHERE id=?",
            (row["work_item_id"],),
        ).fetchone()
    item_open = (
        item is not None and item["status"] == "active" and not item["merged_into"]
    )

    needs_analysis = False
    reason = ""
    if item_open and ds.status in TRIGGER_STATUSES:
        if prev_status != ds.status:
            needs_analysis = True
            reason = "transition"
        elif max_event > int(row["analyzed_upto"] or 0):
            needs_analysis = True
            reason = "delta"

    if needs_analysis:
        analysis.enqueue(
            conn, ds.key, row["work_item_id"], reason, max_event, now_ts=now
        )
    # Any session with events attached to an open item gets a deterministic
    # snapshot, even if it never became ``awaiting``: a working session that
    # later goes detached must not turn into a blank inbox row. With the v2
    # defaults nothing is attached, so this is a no-op on the checkpoint path.
    if max_event > 0 and row["work_item_id"] and item_open:
        analysis.ensure_deterministic_snapshot(
            conn, cfg, ds.key, row["work_item_id"], max_event, now_ts=now
        )
    return needs_analysis, was_new, ingested, made_item


def _backfill_detached_snapshots(conn, cfg, now: int) -> None:
    """Give detached sessions real context even if they never hit awaiting.

    Only items that still have no snapshot at all are touched, so this is a
    no-op on a healthy database and costs one git probe at most per item.
    """
    rows = conn.execute(
        "SELECT s.key, s.work_item_id, MAX(e.id) AS max_event "
        "FROM sessions s "
        "JOIN events e ON e.session_key=s.key "
        "JOIN work_items w ON w.id=s.work_item_id "
        "LEFT JOIN snapshots sn ON sn.work_item_id=s.work_item_id "
        "WHERE s.detached=1 AND sn.id IS NULL "
        "AND w.status='active' AND w.merged_into IS NULL "
        "GROUP BY s.key, s.work_item_id"
    ).fetchall()
    for row in rows:
        try:
            analysis.ensure_deterministic_snapshot(
                conn, cfg, row["key"], row["work_item_id"],
                int(row["max_event"] or 0), now_ts=now,
            )
        except Exception:
            # A snapshot is best effort; never abort a sync over it.
            continue


def _max_event_id(conn, session_key: str) -> int:
    row = conn.execute(
        "SELECT MAX(id) AS m FROM events WHERE session_key=?", (session_key,)
    ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def _ingest(conn, cfg, ds: DiscoveredSession, log) -> int:
    if not ds.transcript_path:
        _set_issue(conn, ds.key, "no transcript handle")
        return 0
    reader = _reader_for(ds)
    if reader is None:
        _set_issue(conn, ds.key, f"unsupported transcript kind: {ds.transcript_kind}")
        return 0

    cursor = db.load_cursor(conn, ds.key)
    try:
        events, new_cursor = reader.iter_new_events(ds, cursor)
    except UnsupportedTranscript as exc:
        _set_issue(conn, ds.key, str(exc))
        log(f"{ds.key}: skipped ({exc})")
        return 0
    except Exception as exc:
        _set_issue(conn, ds.key, f"read failed: {exc}")
        log(f"{ds.key}: read failed: {exc}")
        return 0

    inserted = 0
    for event in events:
        # OpenCode re-reads messages whose parts arrived/streamed later, so an
        # event id may already exist with stale text: upsert instead of ignore.
        cur = conn.execute(
            "INSERT INTO events (session_key, event_id, ts, kind, role, text, "
            "tool, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_key, event_id) DO UPDATE SET "
            "ts=excluded.ts, kind=excluded.kind, role=excluded.role, "
            "text=excluded.text, tool=excluded.tool "
            "WHERE events.text<>excluded.text OR events.kind<>excluded.kind "
            "OR events.tool IS NOT excluded.tool OR events.ts IS NOT excluded.ts",
            (
                ds.key, event.event_id, event.ts, event.kind, event.role,
                event.text, event.tool, db.now(),
            ),
        )
        inserted += cur.rowcount if cur.rowcount > 0 else 0
    db.save_cursor(conn, ds.key, new_cursor)
    warnings = getattr(reader, "warnings", [])
    _set_issue(conn, ds.key, warnings[0] if warnings else None)
    for warning in warnings[:3]:
        log(f"{ds.key}: {warning}")
    return inserted


def _reader_for(ds: DiscoveredSession):
    if ds.kind == "pi" or ds.transcript_kind == "pi-jsonl":
        return PiReader()
    if ds.transcript_kind == "jsonl" or ds.kind == "claude":
        return ClaudeReader()
    if ds.transcript_kind == "sqlite" or ds.kind == "opencode":
        return OpenCodeReader()
    return None


def _set_issue(conn, session_key: str, issue: str | None) -> None:
    conn.execute(
        "UPDATE sessions SET issue=? WHERE key=?", (issue, session_key)
    )
    conn.commit()


def item_git(conn, item_id: str) -> dict:
    """Git state for an item: the most recently active session's repo."""
    sessions = db.item_sessions(conn, item_id)
    for session in sessions:
        if session["cwd"]:
            return gitinfo.collect(session["cwd"])
    return gitinfo.collect(None)
