"""Snapshot generation: deterministic fallback + optional OpenAI-compatible LLM.

The LLM is never on the critical path. ``sync`` always creates a deterministic
snapshot first; the model only upgrades it. A failed call leaves the previous
snapshot in place and the queue row pending for a later sync.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

from . import db, gitinfo, preprocess
from .config import BACKEND_DEFAULTS, resolve_api_key
from .models import (
    CLASSIFICATIONS,
    DEFAULT_CLASSIFICATION,
    PASE_SESSION_TITLE,
    SOURCE_DETERMINISTIC,
    SOURCE_LLM,
    SnapshotData,
)
from .readers.base import clean_text

ANALYST_PROMPT_V1 = """\
You maintain a short continuity snapshot for a coding session the engineer \
left. Use only the pruned digest, the git state and the previous snapshot. Do \
not invent progress.

- why_goal: original motivation + objective.
- done: verified progress only; "" if unsure.
- decisions: non-obvious choices only; "" if none.
- remaining: unfinished or blocked work.
- next_action: one concrete executable resume step.
- classification: exactly one of awaiting_validation, incomplete, \
needs_decision, exploratory, no_clear_next_step, likely_complete.
- unclear: true only if motivation cannot be inferred.
Never treat an agent claim as completion.

PREVIOUS
<<PREVIOUS>>

GIT
<<GIT>>

DIGEST
<<DIGEST>>
"""

# Ollama honors response_format json_schema; the 1B model returns correct types
# only when constrained this way. Plain json_object is not enough.
SNAPSHOT_SCHEMA = {
    "type": "object",
    "properties": {
        "why_goal": {"type": "string"},
        "done": {"type": "string"},
        "decisions": {"type": "string"},
        "remaining": {"type": "string"},
        "next_action": {"type": "string"},
        "classification": {"type": "string", "enum": list(CLASSIFICATIONS)},
        "unclear": {"type": "boolean"},
    },
    "required": [
        "why_goal", "done", "decisions", "remaining", "next_action",
        "classification", "unclear",
    ],
    "additionalProperties": False,
}

PLACEHOLDER_VALUES = {
    "", "none", "n/a", "na", "null", "nil", "-", "--", "unknown", "yes", "no",
    "true", "false",
    # Bare acknowledgements / status words a small model emits instead of text.
    "done", "ok", "okay", "sure", "yep", "nope", "todo", "tbd", "pending",
    "not specified", "not available", "not enough information",
    # Echoes of the prompt template itself.
    "original motivation + objective",
    "original motivation and objective",
    "motivation + objective",
    "verified progress",
    "verified progress only",
    "non-obvious choices",
    "non-obvious choices only",
    "unfinished or blocked work",
    "one concrete executable resume step",
    "one concrete step",
    "why & goal", "why and goal", "why_goal", "next action", "next_action",
    "done:", "decisions:", "remaining:",
}

MAX_ANALYSIS_ATTEMPTS = 5

STRICT_RETRY = (
    "Your previous reply was not valid JSON. Reply again with ONLY one JSON "
    "object, no markdown fences and no prose, using exactly the seven keys: "
    "why_goal, done, decisions, remaining, next_action, classification, "
    "unclear. Every text field must be a string and unclear must be a boolean."
)

# The OpenCode CLI brings its own system prompt and tools; make the analyst
# contract unambiguous without relying on it honouring a system role.
OPENCODE_DIRECTIVE = "Do not use tools. Return only the requested JSON."


class LLMUnavailable(RuntimeError):
    """Endpoint unreachable, timed out, or returned an HTTP error."""


class LLMInvalid(RuntimeError):
    """The endpoint replied, but not with a usable snapshot."""


class TokenUsage:
    """Thread-safe, process-wide LLM token counter (input + output)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.input = 0
        self.output = 0
        self.calls = 0
        self.estimated = False

    def add(self, input_tokens=0, output_tokens=0,
            estimated: bool = False) -> None:
        try:
            inp = max(0, int(input_tokens or 0))
            out = max(0, int(output_tokens or 0))
        except (TypeError, ValueError):
            return
        if not inp and not out:
            return
        with self._lock:
            self.input += inp
            self.output += out
            self.calls += 1
            self.estimated = self.estimated or estimated

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "input": self.input,
                "output": self.output,
                "total": self.input + self.output,
                "calls": self.calls,
                "estimated": self.estimated,
            }

    def reset(self) -> None:
        with self._lock:
            self.input = 0
            self.output = 0
            self.calls = 0
            self.estimated = False


USAGE = TokenUsage()


# --------------------------------------------------------------------------
# deterministic fallback
# --------------------------------------------------------------------------

def _item_groups(
    conn, item_id: str, trigger_key: str | None = None, trigger_upto: int = 0
) -> list[tuple]:
    """Every session in the item, oldest first, with its digest events.

    The triggering session is capped at ``trigger_upto`` (the queue row's
    watermark); the rest contribute their full stored history.
    """
    groups: list[tuple] = []
    for session in db.item_sessions_chronological(conn, item_id):
        cap = int(trigger_upto or 0) if session["key"] == trigger_key else 0
        groups.append((session, load_digest_events(conn, session["key"], cap)))
    return groups


def _item_max_event(conn, groups) -> int:
    maximum = 0
    for session, events in groups:
        for event in events:
            maximum = max(maximum, int(event["id"] or 0))
    return maximum


def _original_why(conn, item, groups) -> str:
    """The item's intent: explicit ``note --why`` first, else its first prompt."""
    if item is not None and (item["why_goal"] or "").strip():
        return item["why_goal"].strip()
    for _session, events in groups:
        text = preprocess.first_user_prompt(events)
        if text:
            return text
    return ""


def _latest_events(groups) -> list:
    for _session, events in reversed(groups):
        if events:
            return events
    return []


def build_item_digest(groups, max_chars: int) -> str:
    """Bound the combined history of every session in the work item."""
    if not groups:
        return "(no transcript content available)"
    per_session = max(300, max_chars // max(1, len(groups)))
    sections: list[str] = []
    for session, events in groups:
        digest = preprocess.build_digest(events, per_session)
        if digest.startswith("(no transcript"):
            continue
        sections.append(f"## session {session['key']}\n{digest}")
    if not sections:
        return "(no transcript content available)"
    text = "\n\n".join(sections)
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


def ensure_deterministic_snapshot(
    conn,
    cfg,
    session_key: str,
    item_id: str,
    upto_event_id: int = 0,
    now_ts: int | None = None,
    force: bool = False,
) -> int | None:
    """Create/refresh the item's fallback snapshot.

    The snapshot belongs to the work item, not to one session: ``why_goal``
    always comes from the item's earliest intent (or explicit ``note --why``),
    while ``remaining``/``next_action`` come from the most recently active
    session. Never overwrites an LLM snapshot.
    """
    latest = db.latest_snapshot(conn, item_id)
    if latest is not None and latest["source"] != SOURCE_DETERMINISTIC:
        return None
    groups = _item_groups(conn, item_id, session_key, upto_event_id)
    item_upto = _item_max_event(conn, groups)
    if (not force and latest is not None and item_upto
            and int(latest["upto_event_id"] or 0) >= item_upto):
        return None

    item = conn.execute(
        "SELECT * FROM work_items WHERE id=?", (item_id,)
    ).fetchone()
    first = ""
    for _session, events in groups:
        first = preprocess.first_user_prompt(events)
        if first:
            break
    latest_events = _latest_events(groups)
    latest_user = preprocess.latest_user_prompt(latest_events)
    latest_assistant = preprocess.latest_assistant_text(latest_events)
    remaining = latest_user or latest_assistant
    why = _original_why(conn, item, groups) or latest_assistant
    if latest_user:
        next_action = "Continue with: " + latest_user
    elif latest_assistant:
        next_action = "Review the last agent output and decide the next step."
    else:
        next_action = "Inspect the session transcript and decide the next step."
    if len(next_action) > 300:
        next_action = next_action[:299].rstrip() + "…"

    session = conn.execute(
        "SELECT * FROM sessions WHERE key=?", (session_key,)
    ).fetchone()
    if session is None:
        session = groups[-1][0] if groups else None
    git = gitinfo.collect(session["cwd"] if session is not None else None)

    snapshot = SnapshotData(
        why_goal=why[:500],
        done="",
        decisions="",
        remaining=remaining[:500],
        next_action=next_action,
        classification=(
            "exploratory" if not first else DEFAULT_CLASSIFICATION
        ),
        unclear=not bool(why),
        source=SOURCE_DETERMINISTIC,
        upto_event_id=item_upto,
        git=git,
    )
    return insert_snapshot(conn, item_id, session_key, snapshot, now_ts)


def load_digest_events(conn, session_key: str, upto_event_id: int = 0):
    """First user event plus the recent tail, capped to keep memory bounded."""
    rows: list = []
    if upto_event_id:
        tail = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND id<=? "
            "ORDER BY id DESC LIMIT 400",
            (session_key, upto_event_id),
        ).fetchall()
    else:
        tail = conn.execute(
            "SELECT * FROM events WHERE session_key=? ORDER BY id DESC LIMIT 400",
            (session_key,),
        ).fetchall()
    tail = list(reversed(tail))
    if upto_event_id:
        first = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND kind='user' AND id<=? "
            "ORDER BY id LIMIT 1",
            (session_key, upto_event_id),
        ).fetchone()
    else:
        first = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND kind='user' "
            "ORDER BY id LIMIT 1",
            (session_key,),
        ).fetchone()
    if first is not None and (not tail or first["id"] != tail[0]["id"]):
        rows.append(first)
    rows.extend(tail)
    return rows


def insert_snapshot(
    conn,
    item_id: str,
    session_key: str | None,
    snapshot: SnapshotData,
    now_ts: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO snapshots (work_item_id, session_key, why_goal, done, "
        "decisions, remaining, next_action, classification, unclear, source, "
        "git_json, upto_event_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item_id,
            session_key,
            snapshot.why_goal,
            snapshot.done,
            snapshot.decisions,
            snapshot.remaining,
            snapshot.next_action,
            snapshot.classification,
            int(bool(snapshot.unclear)),
            snapshot.source,
            json.dumps(snapshot.git or {}, ensure_ascii=False),
            int(snapshot.upto_event_id or 0),
            now_ts if now_ts is not None else db.now(),
        ),
    )
    conn.commit()
    db.touch_item(conn, item_id, now_ts)
    return int(cursor.lastrowid)


# --------------------------------------------------------------------------
# queue
# --------------------------------------------------------------------------

def enqueue(
    conn,
    session_key: str,
    item_id: str | None,
    reason: str,
    upto_event_id: int,
    now_ts: int | None = None,
) -> None:
    ts = now_ts if now_ts is not None else db.now()
    existing = conn.execute(
        "SELECT id, upto_event_id FROM analysis_queue "
        "WHERE session_key=? AND status='pending'",
        (session_key,),
    ).fetchone()
    if existing is not None:
        conn.execute(
            "UPDATE analysis_queue SET work_item_id=?, reason=?, "
            "upto_event_id=MAX(upto_event_id, ?), updated_at=? WHERE id=?",
            (item_id, reason, int(upto_event_id or 0), ts, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO analysis_queue (session_key, work_item_id, reason, "
            "upto_event_id, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (session_key, item_id, reason, int(upto_event_id or 0), ts, ts),
        )
    conn.commit()


def pending_count(conn) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_queue WHERE status='pending'"
    ).fetchone()
    return int(row["n"]) if row else 0


def process_queue(
    conn,
    cfg,
    limit: int = 5,
    now_ts: int | None = None,
    log=None,
) -> dict:
    """Try pending analyses. Returns a small report; never raises per item.

    The backoff filter runs in SQL so ``limit`` counts *eligible* rows. A row
    that keeps failing is dead-lettered (``status='failed'``) after
    ``llm_max_attempts`` (default 5) and no longer blocks the queue.
    """
    ts = now_ts if now_ts is not None else db.now()
    log = log or (lambda *_: None)
    max_attempts = int(getattr(cfg, "llm_max_attempts", MAX_ANALYSIS_ATTEMPTS) or 0)
    if max_attempts <= 0:
        max_attempts = MAX_ANALYSIS_ATTEMPTS
    eligible_before = int(ts) - max(0, int(cfg.llm_retry_seconds))
    rows = conn.execute(
        "SELECT * FROM analysis_queue WHERE status='pending' "
        "AND (attempts=0 OR last_attempt_at IS NULL OR last_attempt_at<=?) "
        "ORDER BY created_at, id LIMIT ?",
        (eligible_before, limit),
    ).fetchall()
    backoff = conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_queue WHERE status='pending' "
        "AND attempts>0 AND last_attempt_at IS NOT NULL AND last_attempt_at>?",
        (eligible_before,),
    ).fetchone()
    report = {
        "processed": 0, "done": 0, "failed": 0,
        "skipped": int(backoff["n"] or 0) if backoff is not None else 0,
    }
    for row in rows:
        report["processed"] += 1

        item = conn.execute(
            "SELECT * FROM work_items WHERE id=?", (row["work_item_id"],)
        ).fetchone()
        session = conn.execute(
            "SELECT * FROM sessions WHERE key=?", (row["session_key"],)
        ).fetchone()
        session_key = row["session_key"]
        upto = int(row["upto_event_id"] or 0)

        if item is None or session is None:
            _finish_queue(conn, row["id"], "skipped", "session or item gone", ts)
            report["skipped"] += 1
            continue
        if item["status"] != "active" or item["merged_into"]:
            _finish_queue(conn, row["id"], "skipped", "item is closed", ts)
            report["skipped"] += 1
            continue

        if cfg.no_llm:
            ensure_deterministic_snapshot(conn, cfg, session_key, item["id"], upto, ts)
            advance_analysis(conn, session_key, upto)
            _finish_queue(conn, row["id"], "done", "llm disabled", ts)
            report["done"] += 1
            continue

        ensure_deterministic_snapshot(conn, cfg, session_key, item["id"], upto, ts)
        try:
            snapshot = analyze(
                conn, cfg, item, session, upto, now_ts=ts
            )
        except (LLMUnavailable, LLMInvalid) as exc:
            _fail_queue(conn, row["id"], str(exc), ts, max_attempts)
            report["failed"] += 1
            log(f"analysis deferred ({session_key}): {exc}")
            continue
        except Exception as exc:  # never let one adapter kill sync
            _fail_queue(conn, row["id"], f"unexpected: {exc}", ts, max_attempts)
            report["failed"] += 1
            log(f"analysis failed ({session_key}): {exc}")
            continue

        insert_snapshot(conn, item["id"], session_key, snapshot, ts)
        advance_analysis(conn, session_key, upto)
        _finish_queue(conn, row["id"], "done", None, ts)
        report["done"] += 1
    return report


def advance_analysis(conn, session_key: str, upto_event_id: int) -> None:
    conn.execute(
        "UPDATE sessions SET analyzed_upto=MAX(analyzed_upto, ?), updated_at=? "
        "WHERE key=?",
        (int(upto_event_id or 0), db.now(), session_key),
    )
    conn.commit()


def _finish_queue(conn, queue_id: int, status: str, detail: str | None, ts: int) -> None:
    conn.execute(
        "UPDATE analysis_queue SET status=?, last_error=?, updated_at=? WHERE id=?",
        (status, detail, ts, queue_id),
    )
    conn.commit()


def _fail_queue(
    conn, queue_id: int, error: str, ts: int, max_attempts: int = MAX_ANALYSIS_ATTEMPTS
) -> None:
    row = conn.execute(
        "SELECT attempts FROM analysis_queue WHERE id=?", (queue_id,)
    ).fetchone()
    attempts = int(row["attempts"] or 0) + 1 if row is not None else 1
    status = "failed" if attempts >= max_attempts else "pending"
    conn.execute(
        "UPDATE analysis_queue SET attempts=?, status=?, last_error=?, "
        "last_attempt_at=?, updated_at=? WHERE id=?",
        (attempts, status, error[:500], ts, ts, queue_id),
    )
    conn.commit()


# --------------------------------------------------------------------------
# LLM call
# --------------------------------------------------------------------------

def prompt_body(conn) -> str:
    row = conn.execute(
        "SELECT body FROM prompt_templates WHERE id='analyst' "
        "ORDER BY version DESC LIMIT 1"
    ).fetchone()
    return row["body"] if row is not None else ANALYST_PROMPT_V1


def analyze(conn, cfg, item, session, upto_event_id: int, now_ts=None) -> SnapshotData:
    """Analyze one session inside its work item (the queue path)."""
    groups = _item_groups(conn, item["id"], session["key"], upto_event_id)
    previous = db.latest_snapshot(conn, item["id"])
    return analyze_groups(
        conn, cfg, session, groups, item=item, previous=previous
    )


def analyze_session(conn, cfg, session) -> SnapshotData:
    """Analyze one stored session on demand (``pase analyze``).

    Independent of ``analysis_queue`` and of any work item: the digest is the
    session's own stored events, and a previous snapshot is supplied only when
    the session is already attached to an item.
    """
    events = load_digest_events(conn, session["key"])
    if not events:
        raise LLMInvalid(
            f"no stored transcript events for {session['key']}; run `pase sync`"
        )
    item = None
    previous = None
    if session["work_item_id"]:
        item = conn.execute(
            "SELECT * FROM work_items WHERE id=?", (session["work_item_id"],)
        ).fetchone()
        if item is not None:
            previous = db.latest_snapshot(conn, item["id"])
    return analyze_groups(
        conn, cfg, session, [(session, events)], item=item, previous=previous
    )


def analyze_groups(conn, cfg, session, groups, item=None,
                   previous=None) -> SnapshotData:
    """Run the analyst prompt/schema/retry over pre-built event groups.

    ``groups`` is a list of ``(session_row, events)``; the shared work-item
    path passes every attached session, while ``analyze_session`` passes one.
    """
    events = _latest_events(groups)
    original_why = _original_why(conn, item, groups)
    item_upto = _item_max_event(conn, groups)
    digest = build_item_digest(groups, cfg.max_digest_chars)
    git = gitinfo.collect(session["cwd"])
    previous_payload = _previous_payload(previous)

    body = prompt_body(conn)
    body = body.replace(
        "<<PREVIOUS>>", json.dumps(previous_payload, ensure_ascii=False)
    )
    body = body.replace(
        "<<GIT>>",
        json.dumps(gitinfo.for_prompt(git), ensure_ascii=False, indent=2),
    )
    body = body.replace("<<DIGEST>>", digest)

    messages = [
        {"role": "system",
         "content": "You are a terse work-continuity analyst. Output strict JSON only."},
        {"role": "user", "content": body},
    ]
    content = _chat(cfg, messages)
    try:
        snapshot = parse_snapshot(content, previous_payload)
    except LLMInvalid as first_error:
        messages.append({"role": "assistant", "content": content[:2000]})
        messages.append({"role": "user", "content": STRICT_RETRY})
        content = _chat(cfg, messages)
        try:
            snapshot = parse_snapshot(content, previous_payload)
        except LLMInvalid:
            raise LLMInvalid(f"invalid snapshot after retry: {first_error}") from None

    # Deterministic safety nets for an empty small-model output.
    latest_user = preprocess.latest_user_prompt(events)
    latest_assistant = preprocess.latest_assistant_text(events)
    if not snapshot.next_action:
        if latest_user:
            snapshot.next_action = ("Continue with: " + latest_user)[:300]
        else:
            snapshot.next_action = (
                "Review the last agent output and decide the next step."
            )
    if not snapshot.remaining:
        snapshot.remaining = (latest_user or latest_assistant)[:500]
    # The work item's original intent wins over whatever the model decided to
    # describe: a merged session must never rewrite the item's Why & Goal.
    if original_why:
        snapshot.why_goal = original_why[:500]

    snapshot.source = SOURCE_LLM
    snapshot.upto_event_id = item_upto
    snapshot.git = git
    return snapshot


def _previous_payload(previous) -> dict:
    if previous is None:
        return {}
    return {
        "why_goal": _clip(previous["why_goal"], 150),
        "done": _clip(previous["done"], 150),
        "decisions": _clip(previous["decisions"], 150),
        "remaining": _clip(previous["remaining"], 150),
        "next_action": _clip(previous["next_action"], 150),
        "classification": previous["classification"],
        "unclear": bool(previous["unclear"]),
        "source": previous["source"],
    }


def _clip(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _backend(cfg) -> str:
    backend = (getattr(cfg, "llm_backend", "ollama") or "ollama").strip().lower()
    if backend not in BACKEND_DEFAULTS:
        raise LLMUnavailable(
            f"unknown llm backend {backend!r} "
            "(use ollama, deepseek, opencode or pi)"
        )
    if backend == "opencode" and _prefers_pi(cfg):
        return "pi"
    return backend


def _prefers_pi(cfg) -> bool:
    """Use pi instead of the OpenCode CLI when it is installed.

    OpenCode's ``run --archived`` keeps a summary run out of the session lists,
    but the throwaway session still syncs to the mobile app. pi's
    ``--no-session`` never records one at all. An empty ``pi_bin`` disables the
    preference; ``[llm] prefer_pi = false`` keeps OpenCode.
    """
    if not getattr(cfg, "prefer_pi", True):
        return False
    binary = _pi_binary(cfg)
    return bool(binary) and shutil.which(binary) is not None


def _pi_binary(cfg) -> str:
    return (getattr(cfg, "pi_bin", "pi") or "").strip()


def effective_backend(cfg) -> str:
    """The backend a run will actually use (pi may stand in for opencode)."""
    return _backend(cfg)


def _api_key(cfg) -> str:
    return resolve_api_key(
        _backend(cfg),
        getattr(cfg, "llm_api_key", "") or "",
        getattr(cfg, "llm_api_key_env", "") or "",
    )


def preflight(cfg) -> None:
    """Fail once, before a batch, when the backend cannot possibly work.

    Without this, `pase analyze` over N sessions prints the same missing-key
    or missing-binary warning N times.
    """
    if getattr(cfg, "no_llm", False):
        raise LLMUnavailable(
            "LLM is disabled ([llm] enabled=false); `pase analyze` needs an "
            "available backend"
        )
    backend = _backend(cfg)
    if backend == "deepseek" and not _api_key(cfg):
        env_name = (
            getattr(cfg, "llm_api_key_env", "") or "DEEPSEEK_API_KEY"
        ).strip() or "DEEPSEEK_API_KEY"
        raise LLMUnavailable(
            f"{env_name} is not set (export it or set [llm] api_key)"
        )
    if backend == "opencode":
        binary = (getattr(cfg, "opencode_bin", "") or "opencode").strip()
        if shutil.which(binary) is None:
            raise LLMUnavailable(f"opencode CLI not found: {binary}")
    if backend == "pi":
        binary = _pi_binary(cfg)
        if not binary:
            raise LLMUnavailable("pi backend selected but [llm] pi_bin is empty")
        if shutil.which(binary) is None:
            raise LLMUnavailable(f"pi CLI not found: {binary}")


def _chat(cfg, messages: list[dict], schema=SNAPSHOT_SCHEMA,
          schema_name: str = "snapshot") -> str:
    """The one LLM entry point: dispatch to the configured backend.

    ``schema`` is the strict ``response_format`` used by OpenAI-compatible
    backends. Pass ``None`` for a plain prose answer (the summary chunk pass).
    """
    backend = _backend(cfg)
    if backend == "opencode":
        return _chat_opencode(cfg, messages, json_mode=schema is not None)
    if backend == "pi":
        return _chat_pi(cfg, messages, json_mode=schema is not None)
    return _chat_openai(
        cfg, messages, backend, schema=schema, schema_name=schema_name
    )


def _chat_openai(cfg, messages: list[dict], backend: str,
                 schema=SNAPSHOT_SCHEMA,
                 schema_name: str = "snapshot") -> str:
    if backend == "deepseek" and not _api_key(cfg):
        env_name = (
            getattr(cfg, "llm_api_key_env", "") or "DEEPSEEK_API_KEY"
        ).strip() or "DEEPSEEK_API_KEY"
        raise LLMUnavailable(
            f"{env_name} is not set (export it or set [llm] api_key)"
        )
    url = cfg.llm_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.llm_model,
        "messages": messages,
        "temperature": 0,
        "stream": False,
    }
    if schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": schema,
            },
        }
    raw = _post(cfg, url, payload)
    try:
        reply = json.loads(raw.decode("utf-8", "replace"))
        content = reply["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMInvalid(f"unexpected response shape: {exc}") from exc
    _record_usage(reply.get("usage"))
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise LLMInvalid("empty model reply")
    return content


def _record_usage(usage) -> None:
    """Count tokens reported by an OpenAI-compatible backend."""
    if not isinstance(usage, dict):
        return
    inp = usage.get("prompt_tokens", usage.get("input_tokens"))
    out = usage.get("completion_tokens", usage.get("output_tokens"))
    if not inp and not out and usage.get("total_tokens"):
        out = usage.get("total_tokens")
    USAGE.add(inp, out)


def _chat_opencode(cfg, messages: list[dict], json_mode: bool = True) -> str:
    """Run the OpenCode CLI and concatenate its JSONL text parts.

    ``--archived`` keeps the run out of the user's session lists. PASE never
    reads OpenCode's auth files or database: authentication is the CLI's job.
    """
    directive = (
        OPENCODE_DIRECTIVE if json_mode
        else "Do not use tools. Return only the requested plain text."
    )
    prompt = directive + "\n\n" + "\n\n".join(
        str(message.get("content") or "")
        for message in messages if message.get("content")
    )
    binary = (getattr(cfg, "opencode_bin", "") or "opencode").strip() or "opencode"
    command = [
        binary, "run", "--format", "json", "--archived",
        "--title", PASE_SESSION_TITLE,
    ]
    model = (getattr(cfg, "llm_model", "") or "").strip()
    if model:
        command.extend(["--model", model])
    command.append(prompt)

    timeout = max(0.1, float(getattr(cfg, "llm_timeout", 60.0) or 60.0))
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise LLMUnavailable(
            f"opencode timed out after {timeout:g}s"
        ) from None
    except FileNotFoundError as exc:
        raise LLMUnavailable(f"opencode binary not found: {binary}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LLMUnavailable(f"could not run opencode: {exc}") from exc

    if proc.returncode != 0:
        detail = _stderr_tail(proc.stderr)
        raise LLMUnavailable(
            f"opencode exited with {proc.returncode}"
            + (f": {detail}" if detail else "")
        )
    text = parse_opencode_jsonl(proc.stdout)
    if not text.strip():
        detail = _stderr_tail(proc.stderr)
        raise LLMInvalid(
            "opencode returned no text" + (f" (stderr: {detail})" if detail else "")
        )
    used_in, used_out = parse_opencode_usage(proc.stdout)
    if used_in or used_out:
        USAGE.add(used_in, used_out)
    else:
        # Older CLIs do not report usage; keep the footer useful with a rough
        # estimate (~4 chars per token) instead of hiding the counter.
        USAGE.add(len(prompt) // 4, len(text) // 4, estimated=True)
    return text


def _chat_pi(cfg, messages: list[dict], json_mode: bool = True) -> str:
    """Run the pi CLI in one-shot JSON mode and return its final text.

    ``--no-session`` keeps the run ephemeral: unlike OpenCode's ``--archived``,
    nothing appears in any session list, so PASE summaries never show up in the
    mobile app. Tools, MCP servers, skills and context files are disabled so the
    digest is the only input and the call stays fast and deterministic.
    """
    directive = (
        OPENCODE_DIRECTIVE if json_mode
        else "Do not use tools. Return only the requested plain text."
    )
    prompt = directive + "\n\n" + "\n\n".join(
        str(message.get("content") or "")
        for message in messages if message.get("content")
    )
    binary = _pi_binary(cfg)
    if not binary:
        raise LLMUnavailable("pi backend selected but [llm] pi_bin is empty")
    model = (getattr(cfg, "llm_model", "") or "").strip()
    command = [
        binary, "-p", "--mode", "json", "--no-session", "--no-tools", "--no-mcp",
        "--no-skills", "--no-prompt-templates", "--no-context-files",
        "--name", PASE_SESSION_TITLE,
    ]
    if model:
        command.extend(["--model", model])
    command.append(prompt)

    timeout = max(0.1, float(getattr(cfg, "llm_timeout", 60.0) or 60.0))
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise LLMUnavailable(f"pi timed out after {timeout:g}s") from None
    except FileNotFoundError as exc:
        raise LLMUnavailable(f"pi binary not found: {binary}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LLMUnavailable(f"could not run pi: {exc}") from exc

    if proc.returncode != 0:
        detail = _stderr_tail(proc.stderr)
        raise LLMUnavailable(
            f"pi exited with {proc.returncode}"
            + (f": {detail}" if detail else "")
        )
    text = parse_pi_jsonl(proc.stdout)
    if not text.strip():
        detail = _stderr_tail(proc.stderr)
        raise LLMInvalid(
            "pi returned no text" + (f" (stderr: {detail})" if detail else "")
        )
    used_in, used_out = parse_pi_usage(proc.stdout)
    if used_in or used_out:
        USAGE.add(used_in, used_out)
    else:
        USAGE.add(len(prompt) // 4, len(text) // 4, estimated=True)
    return text


def parse_pi_usage(stdout: str) -> tuple[int, int]:
    """Sum the token counts of every assistant ``message_end`` event."""
    used_in = used_out = 0
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "message_end":
            continue
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        try:
            used_in += max(0, int(usage.get("input") or 0))
            used_out += max(0, int(usage.get("output") or 0))
        except (TypeError, ValueError):
            continue
    return used_in, used_out


def parse_pi_jsonl(stdout: str) -> str:
    """Return the text of the last assistant ``message_end`` event."""
    text = ""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "message_end":
            continue
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(
                part.get("text", "") for part in content
                if isinstance(part, dict) and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            )
    return text


def parse_opencode_usage(stdout: str) -> tuple[int, int]:
    """Sum the token counts of every ``step_finish`` event, if reported."""
    used_in = used_out = 0
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "step_finish":
            continue
        part = event.get("part")
        tokens = part.get("tokens") if isinstance(part, dict) else None
        if not isinstance(tokens, dict):
            continue
        try:
            used_in += max(0, int(tokens.get("input") or 0))
            used_out += max(0, int(tokens.get("output") or 0))
        except (TypeError, ValueError):
            continue
    return used_in, used_out


def parse_opencode_jsonl(stdout: str) -> str:
    """Concatenate ``{"type":"text","part":{"type":"text","text":…}}`` lines."""
    chunks: list[str] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "text":
            continue
        part = event.get("part")
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text")
        if isinstance(text, str):
            chunks.append(text)
    return "".join(chunks)


def _stderr_tail(stderr: str | None, limit: int = 300) -> str:
    text = (stderr or "").strip()
    if not text:
        return ""
    return "\n".join(text.splitlines()[-3:])[-limit:]


def _post(cfg, url: str, payload: dict, allow_schema_fallback: bool = True,
          api_key: str | None = None) -> bytes:
    if api_key is None:
        api_key = _api_key(cfg)
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=cfg.llm_timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        # Some OpenAI-compatible servers reject response_format. Ollama is the
        # supported path and honors it; this fallback keeps other endpoints
        # usable instead of queueing forever.
        try:
            if (allow_schema_fallback and exc.code in (400, 422)
                    and "response_format" in payload):
                relaxed = dict(payload)
                relaxed.pop("response_format", None)
                relaxed["messages"] = list(payload["messages"]) + [{
                    "role": "system",
                    "content": "Return only one JSON object with the required keys.",
                }]
                return _post(
                    cfg, url, relaxed, allow_schema_fallback=False,
                    api_key=api_key,
                )
            raise LLMUnavailable(f"HTTP {exc.code}: {exc.reason}") from exc
        finally:
            # HTTPError is a file-like wrapper; leaving it open leaks a socket
            # (and emits a ResourceWarning under -W error in the tests).
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMUnavailable(str(exc)) from exc
    except Exception as exc:  # http.client errors, etc.
        raise LLMUnavailable(str(exc)) from exc


def parse_snapshot(content: str, previous: dict | None = None) -> SnapshotData:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise LLMInvalid("no JSON object in reply")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise LLMInvalid(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMInvalid("reply is not a JSON object")

    fields = {
        key: coerce_text(data.get(key), key)
        for key in ("why_goal", "done", "decisions", "remaining", "next_action")
    }
    if not any(fields.values()):
        raise LLMInvalid("snapshot has no usable text fields")

    previous = previous or {}
    for key in ("why_goal", "done", "decisions", "remaining"):
        if not fields[key]:
            fields[key] = coerce_text(previous.get(key), key)

    classification = data.get("classification")
    if not isinstance(classification, str) or classification not in CLASSIFICATIONS:
        classification = DEFAULT_CLASSIFICATION

    return SnapshotData(
        classification=classification,
        unclear=coerce_bool(data.get("unclear")),
        **fields,
    )


def _canonical(text: str) -> str:
    return " ".join(text.split()).casefold().strip(" .:;,-*\"'")


def coerce_text(value, field: str | None = None,
                limit: int = 1000) -> str:
    """Normalize a small model's literal output into one clean string.

    Arrays are joined with ``; ``, booleans and placeholder words collapse to
    an empty string (a bare "Yes" is not progress), ANSI/control characters are
    stripped, template echoes are rejected, and every field is capped at
    ``limit`` (default 1000).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        parts = [coerce_text(item, field, limit) for item in value]
        return "; ".join(part for part in parts if part)[:limit]
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            text = coerce_text(item)
            if text:
                parts.append(f"{key}: {text}")
        return "; ".join(parts)[:limit]
    if not isinstance(value, str):
        return ""
    text = clean_text(value, 4000)
    canonical = _canonical(text)
    if canonical in PLACEHOLDER_VALUES:
        return ""
    if field and canonical in {field, field.replace("_", " ")}:
        return ""
    return text[:limit]


def coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "yes", "1", "y"}
    return False
