"""SQLite storage: schema, idempotent init, and small helpers.

No ORM. Every table is created with ``IF NOT EXISTS`` so ``init_db`` is safe to
run on every invocation. ``meta.schema_version`` drives forward migrations.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 4


class SchemaError(RuntimeError):
    """The state DB was written by a newer PASE schema."""

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_items (
    id            TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'active',
    why_goal      TEXT,
    note          TEXT,
    snoozed_until INTEGER,
    merged_into   TEXT,
    -- v2 return model: a deliberate checkpoint creates an item. Items made by
    -- the old session auto-flow keep origin='session' and are hidden by default.
    origin        TEXT NOT NULL DEFAULT 'session',
    cwd           TEXT,
    project       TEXT,
    checkpoint_at INTEGER,
    blocked       INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id   TEXT NOT NULL,
    session_key    TEXT,
    why_goal       TEXT NOT NULL DEFAULT '',
    done           TEXT NOT NULL DEFAULT '',
    decisions      TEXT NOT NULL DEFAULT '',
    remaining      TEXT NOT NULL DEFAULT '',
    next_action    TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL,
    unclear        INTEGER NOT NULL DEFAULT 0,
    source         TEXT NOT NULL,
    git_json       TEXT,
    upto_event_id  INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshots_item_idx
    ON snapshots (work_item_id, id DESC);

CREATE TABLE IF NOT EXISTS sessions (
    key              TEXT PRIMARY KEY,
    kind             TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    work_item_id     TEXT,
    name             TEXT,
    cwd              TEXT,
    project          TEXT,
    tmux_target      TEXT,
    tmux_pane        TEXT,
    status           TEXT,
    confirmed        INTEGER NOT NULL DEFAULT 1,
    transcript_kind  TEXT,
    transcript_path  TEXT,
    last_activity    INTEGER,
    last_seen        INTEGER,
    detached         INTEGER NOT NULL DEFAULT 0,
    issue            TEXT,
    analyzed_upto    INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_item_idx ON sessions (work_item_id);

CREATE TABLE IF NOT EXISTS session_cursors (
    session_key TEXT PRIMARY KEY,
    cursor      TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS analysis_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key     TEXT NOT NULL,
    work_item_id    TEXT,
    reason          TEXT NOT NULL,
    upto_event_id   INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_attempt_at INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS analysis_queue_pending_idx
    ON analysis_queue (session_key) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS user_actions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id TEXT,
    session_key  TEXT,
    action       TEXT NOT NULL,
    detail       TEXT,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS prompt_templates (
    id         TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    ts          REAL,
    kind        TEXT NOT NULL,
    role        TEXT,
    text        TEXT NOT NULL DEFAULT '',
    tool        TEXT,
    created_at  INTEGER NOT NULL,
    UNIQUE (session_key, event_id)
);
CREATE INDEX IF NOT EXISTS events_session_idx ON events (session_key, id);

-- v3: the live expanded view. One cached LLM brief per live session; a user
-- checkpoint still wins for the next action. These rows never create work
-- items and are not part of the return list.
CREATE TABLE IF NOT EXISTS session_briefs (
    session_key    TEXT PRIMARY KEY,
    why_goal       TEXT NOT NULL DEFAULT '',
    done           TEXT NOT NULL DEFAULT '',
    decisions      TEXT NOT NULL DEFAULT '',
    remaining      TEXT NOT NULL DEFAULT '',
    next_action    TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT 'no_clear_next_step',
    unclear        INTEGER NOT NULL DEFAULT 0,
    source         TEXT NOT NULL DEFAULT 'llm',
    upto_event_id  INTEGER NOT NULL DEFAULT 0,
    git_json       TEXT,
    updated_at     INTEGER NOT NULL
);

-- v4: conversation-only handoff summaries. The live view reads these; the
-- older ``session_briefs`` table is kept untouched as legacy data. Rows are a
-- read-only cache and never create work items.
CREATE TABLE IF NOT EXISTS session_summaries (
    session_key    TEXT PRIMARY KEY,
    title          TEXT NOT NULL DEFAULT '',
    what           TEXT NOT NULL DEFAULT '',
    story          TEXT NOT NULL DEFAULT '',
    close_verdict  TEXT NOT NULL DEFAULT 'keep_open',
    close_reason   TEXT NOT NULL DEFAULT '',
    next_action    TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'llm',
    model          TEXT NOT NULL DEFAULT '',
    upto_event_id  INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);
"""


def _private_dir(path: Path) -> None:
    """Create missing parents 0700 regardless of the process umask.

    Existing directories are left alone (chmod-ing a shared ancestor such as
    ``/tmp`` or ``~/.local/share`` would be hostile); only directories this
    call creates are tightened.
    """
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path).expanduser()
    _private_dir(path.parent)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Create or migrate the schema. Idempotent."""
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
    else:
        try:
            version = int(row["value"])
        except (TypeError, ValueError):
            version = 0
        if version > SCHEMA_VERSION:
            raise SchemaError(
                f"state DB schema v{version} is newer than this PASE (v{SCHEMA_VERSION})"
            )
        # Future migrations go here, in order. v1 is the initial schema.
        if version < SCHEMA_VERSION:
            _migrate(conn, version)
            conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(SCHEMA_VERSION),),
            )
    conn.commit()
    conn.execute(
        "CREATE INDEX IF NOT EXISTS work_items_origin_idx "
        "ON work_items (origin, checkpoint_at DESC)"
    )
    seed_prompt_templates(conn)
    return conn


def _migrate(conn: sqlite3.Connection, version: int) -> None:
    """Forward-only, idempotent migrations for an existing state DB."""
    if version < 2:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(work_items)")
        }
        additions = (
            ("origin", "origin TEXT NOT NULL DEFAULT 'session'"),
            ("cwd", "cwd TEXT"),
            ("project", "project TEXT"),
            ("checkpoint_at", "checkpoint_at INTEGER"),
            ("blocked", "blocked INTEGER NOT NULL DEFAULT 0"),
        )
        for name, ddl in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE work_items ADD COLUMN {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS work_items_origin_idx "
            "ON work_items (origin, checkpoint_at DESC)"
        )
    # v3 only added ``session_briefs`` and v4 adds ``session_summaries``;
    # SCHEMA above creates both with IF NOT EXISTS, so no data migration is
    # needed. Existing briefs stay readable as legacy rows.


def seed_prompt_templates(conn: sqlite3.Connection) -> None:
    """Insert the current analyst prompt if it is missing.

    Templates are versioned so an old prompt can be inspected later. Editing a
    template in the DB does not get overwritten: only a missing row is seeded.
    """
    from .analysis import ANALYST_PROMPT_V1

    existing = conn.execute(
        "SELECT id FROM prompt_templates WHERE id='analyst'"
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO prompt_templates (id, version, body, created_at) "
            "VALUES ('analyst', 1, ?, ?)",
            (ANALYST_PROMPT_V1, int(time.time())),
        )
        conn.commit()


def open_db(path: str | Path) -> sqlite3.Connection:
    conn = connect(path)
    try:
        return init_db(conn)
    except BaseException:
        conn.close()
        raise


def now() -> int:
    return int(time.time())


def new_work_item_id(conn: sqlite3.Connection) -> str:
    for _ in range(50):
        candidate = "w_" + secrets.token_hex(3)
        row = conn.execute(
            "SELECT 1 FROM work_items WHERE id=?", (candidate,)
        ).fetchone()
        if row is None:
            return candidate
    raise RuntimeError("could not allocate a work item id")


def create_work_item(
    conn: sqlite3.Connection,
    why_goal: str | None = None,
    now_ts: int | None = None,
    *,
    origin: str = "session",
    cwd: str | None = None,
    project: str | None = None,
    checkpoint_at: int | None = None,
) -> str:
    item_id = new_work_item_id(conn)
    ts = now_ts if now_ts is not None else now()
    conn.execute(
        "INSERT INTO work_items (id, status, why_goal, origin, cwd, project, "
        "checkpoint_at, created_at, updated_at) "
        "VALUES (?, 'active', ?, ?, ?, ?, ?, ?, ?)",
        (item_id, why_goal, origin, cwd, project, checkpoint_at, ts, ts),
    )
    conn.commit()
    return item_id


def touch_item(conn: sqlite3.Connection, item_id: str, now_ts: int | None = None) -> None:
    conn.execute(
        "UPDATE work_items SET updated_at=? WHERE id=?",
        (now_ts if now_ts is not None else now(), item_id),
    )
    conn.commit()


def log_action(
    conn: sqlite3.Connection,
    action: str,
    item_id: str | None = None,
    session_key: str | None = None,
    detail: str | None = None,
    now_ts: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO user_actions (work_item_id, session_key, action, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (item_id, session_key, action, detail,
         now_ts if now_ts is not None else now()),
    )
    conn.commit()


def load_cursor(conn: sqlite3.Connection, session_key: str) -> dict:
    row = conn.execute(
        "SELECT cursor FROM session_cursors WHERE session_key=?", (session_key,)
    ).fetchone()
    if row is None:
        return {}
    try:
        data = json.loads(row["cursor"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cursor(conn: sqlite3.Connection, session_key: str, cursor: dict) -> None:
    conn.execute(
        "INSERT INTO session_cursors (session_key, cursor, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(session_key) DO UPDATE SET cursor=excluded.cursor, "
        "updated_at=excluded.updated_at",
        (session_key, json.dumps(cursor, sort_keys=True), now()),
    )
    conn.commit()


def latest_snapshot(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM snapshots WHERE work_item_id=? ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()


def latest_user_snapshot(
    conn: sqlite3.Connection, item_id: str
) -> sqlite3.Row | None:
    """The most recent user checkpoint snapshot for an item, if any."""
    return conn.execute(
        "SELECT * FROM snapshots WHERE work_item_id=? AND source='user' "
        "ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()


def latest_event_id(conn: sqlite3.Connection, session_key: str) -> int:
    row = conn.execute(
        "SELECT MAX(id) AS m FROM events WHERE session_key=?", (session_key,)
    ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def get_brief(
    conn: sqlite3.Connection, session_key: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM session_briefs WHERE session_key=?", (session_key,)
    ).fetchone()


def save_brief(
    conn: sqlite3.Connection,
    session_key: str,
    snapshot,
    now_ts: int | None = None,
) -> None:
    """Upsert the cached LLM brief for one session. Never touches items."""
    git = getattr(snapshot, "git", None) or {}
    conn.execute(
        "INSERT INTO session_briefs (session_key, why_goal, done, decisions, "
        "remaining, next_action, classification, unclear, source, "
        "upto_event_id, git_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "why_goal=excluded.why_goal, done=excluded.done, "
        "decisions=excluded.decisions, remaining=excluded.remaining, "
        "next_action=excluded.next_action, "
        "classification=excluded.classification, unclear=excluded.unclear, "
        "source=excluded.source, upto_event_id=excluded.upto_event_id, "
        "git_json=excluded.git_json, updated_at=excluded.updated_at",
        (
            session_key,
            snapshot.why_goal,
            snapshot.done,
            snapshot.decisions,
            snapshot.remaining,
            snapshot.next_action,
            snapshot.classification,
            int(bool(snapshot.unclear)),
            snapshot.source,
            int(snapshot.upto_event_id or 0),
            json.dumps(git, ensure_ascii=False),
            now_ts if now_ts is not None else now(),
        ),
    )
    conn.commit()


def get_summary(
    conn: sqlite3.Connection, session_key: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM session_summaries WHERE session_key=?", (session_key,)
    ).fetchone()


def save_summary(
    conn: sqlite3.Connection,
    session_key: str,
    summary,
    now_ts: int | None = None,
) -> None:
    """Upsert the conversation summary for one session. Never touches items."""
    ts = now_ts if now_ts is not None else now()
    conn.execute(
        "INSERT INTO session_summaries (session_key, title, what, story, "
        "close_verdict, close_reason, next_action, source, model, "
        "upto_event_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "title=excluded.title, what=excluded.what, story=excluded.story, "
        "close_verdict=excluded.close_verdict, "
        "close_reason=excluded.close_reason, "
        "next_action=excluded.next_action, source=excluded.source, "
        "model=excluded.model, upto_event_id=excluded.upto_event_id, "
        "updated_at=excluded.updated_at",
        (
            session_key,
            summary.title or "",
            summary.what or "",
            summary.story or "",
            summary.close_verdict or "keep_open",
            summary.close_reason or "",
            summary.next_action or "",
            summary.source or "llm",
            summary.model or "",
            int(summary.upto_event_id or 0),
            ts,
            ts,
        ),
    )
    conn.commit()


def item_sessions(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE work_item_id=? ORDER BY detached ASC, "
        "COALESCE(last_activity, last_seen, 0) DESC",
        (item_id,),
    ).fetchall()


def item_sessions_chronological(
    conn: sqlite3.Connection, item_id: str
) -> list[sqlite3.Row]:
    """Oldest first; used to preserve the item's original intent."""
    return conn.execute(
        "SELECT * FROM sessions WHERE work_item_id=? "
        "ORDER BY COALESCE(last_activity, last_seen, created_at) ASC, "
        "created_at ASC, key ASC",
        (item_id,),
    ).fetchall()


def resolve_item(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row | None:
    """Accept ``w_ab12cd``, a bare ``ab12cd``, or a unique prefix.

    Substring matching is intentionally not supported: destructive commands
    must never resolve ``w_ab`` to an arbitrary item containing those letters.
    Returns ``None`` when the id is unknown *or* ambiguous, so callers always
    fail closed.
    """
    value = (item_id or "").strip()
    if not value:
        return None
    candidates = [value]
    if not value.startswith("w_"):
        candidates.append("w_" + value)
    rows: dict[str, sqlite3.Row] = {}
    for candidate in candidates:
        row = conn.execute(
            "SELECT * FROM work_items WHERE id=?", (candidate,)
        ).fetchone()
        if row is not None:
            return row
    for candidate in candidates:
        for row in conn.execute(
            "SELECT * FROM work_items WHERE id LIKE ? ORDER BY id LIMIT 3",
            (candidate + "%",),
        ).fetchall():
            rows[row["id"]] = row
    return next(iter(rows.values())) if len(rows) == 1 else None


def resolve_session(conn: sqlite3.Connection, value: str) -> sqlite3.Row | None:
    """Resolve a session reference: full key, exact id, or a unique prefix."""
    value = (value or "").strip()
    if not value:
        return None
    row = conn.execute("SELECT * FROM sessions WHERE key=?", (value,)).fetchone()
    if row is not None:
        return row
    exact = conn.execute(
        "SELECT * FROM sessions WHERE session_id=?", (value,)
    ).fetchall()
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    rows: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        "SELECT * FROM sessions WHERE key LIKE ? OR session_id LIKE ? "
        "ORDER BY key LIMIT 3",
        (value + "%", value + "%"),
    ).fetchall():
        rows[row["key"]] = row
    return next(iter(rows.values())) if len(rows) == 1 else None
