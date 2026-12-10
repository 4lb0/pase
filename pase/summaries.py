"""Conversation-only session summaries.

A summary is a short handoff note for a live session: what the user was doing,
a short story of the exchange, a conservative close recommendation and one next
step. It is built from **user + assistant prose only**; tools, command output,
file contents, base64, ANSI and git never enter the digest or the prompt.

This module is pure cache generation: it never creates a work item or a
snapshot. The model plumbing (backend selection, preflight, JSON coercion,
placeholder rejection, one strict retry) is shared with :mod:`pase.analysis`.
"""

from __future__ import annotations

import json

from . import analysis, db, preprocess
from .models import (
    BLOCKED_STATUSES,
    CLOSE_KEEP,
    CLOSE_NEEDS_USER,
    CLOSE_SAFE,
    SOURCE_LLM,
    SummaryData,
)

SUMMARY_PROMPT = """\
You write a handoff note for an engineer who is coming back to a coding session
that is still open in a terminal. Use ONLY the user and assistant conversation
below. Tools, terminal output, file contents and git state are deliberately
absent: never claim progress from them and never ask for them.

Answer three questions in the user's own language and terms:
1. What was I doing?
2. Can I close this? (a recommendation, not just evidence)
3. If not, what is the next step?

Return STRICT JSON with exactly these keys:
- "title": a short human title (max ~60 characters), no quotes around it.
- "what": 2-3 sentences describing the goal and the work.
- "story": 4-8 sentences in chronological order: what was tried, decided and
  left open.
- "close_verdict": "safe_to_close" only if the conversation clearly ended and
  the last conclusion is complete. Otherwise "keep_open". Use "needs_user" only
  when the assistant ended by asking the user a direct question or waiting for
  approval. Be conservative: a missing answer is not completion.
- "close_reason": one sentence explaining the verdict.
- "next_action": one concrete executable step. Use "" only when
  close_verdict is "safe_to_close".

Never invent progress. Never mention tools, commands, files, tests or git.

CONVERSATION
<<CONVERSATION>>
"""

CHUNK_PROMPT = """\
You compress one slice of a coding-session conversation. Use only the user and
assistant prose below; ignore any tool, command or file material. Return 4-8
plain sentences (no JSON, no markdown, no bullets). Preserve the original goal,
what was actually decided or done, open threads, and whether the exchange ended
cleanly or was waiting on the user.

SLICE <<INDEX>> OF <<TOTAL>>
<<CONVERSATION>>
"""

STRICT_RETRY = (
    "Your previous reply was not a usable summary. Reply again with ONLY one "
    "JSON object, no markdown fences and no prose, using exactly these six "
    "keys: title, what, story, close_verdict, close_reason, next_action. "
    "close_verdict must be one of safe_to_close, keep_open, needs_user."
)

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "what": {"type": "string"},
        "story": {"type": "string"},
        "close_verdict": {
            "type": "string",
            "enum": [CLOSE_SAFE, CLOSE_KEEP, CLOSE_NEEDS_USER],
        },
        "close_reason": {"type": "string"},
        "next_action": {"type": "string"},
    },
    "required": [
        "title", "what", "story", "close_verdict", "close_reason",
        "next_action",
    ],
    "additionalProperties": False,
}

_MAX_TITLE = 90
_MAX_WHAT = 1200
_MAX_STORY = 4000
_MAX_REASON = 600
_MAX_NEXT = 400


def load_conversation_events(
    conn, session_key: str, upto_event_id: int = 0, limit: int = 1500
) -> list:
    """Conversation events (user/assistant only), oldest first.

    The first user prompt is always included even when the tail is capped, so
    a long session never loses its original intent.
    """
    limit = max(20, int(limit))
    if upto_event_id:
        tail = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND id<=? "
            "AND kind IN ('user', 'assistant') AND text<>'' "
            "ORDER BY id DESC LIMIT ?",
            (session_key, int(upto_event_id), limit),
        ).fetchall()
    else:
        tail = conn.execute(
            "SELECT * FROM events WHERE session_key=? "
            "AND kind IN ('user', 'assistant') AND text<>'' "
            "ORDER BY id DESC LIMIT ?",
            (session_key, limit),
        ).fetchall()
    rows = list(reversed(tail))
    if upto_event_id:
        first = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND kind='user' "
            "AND text<>'' AND id<=? ORDER BY id LIMIT 1",
            (session_key, int(upto_event_id)),
        ).fetchone()
    else:
        first = conn.execute(
            "SELECT * FROM events WHERE session_key=? AND kind='user' "
            "AND text<>'' ORDER BY id LIMIT 1",
            (session_key,),
        ).fetchone()
    if first is not None and (not rows or rows[0]["id"] != first["id"]):
        rows.insert(0, first)
    return rows


def summarize_session(conn, cfg, session) -> SummaryData:
    """Build one summary from stored conversation events.

    Raises :class:`analysis.LLMInvalid` when there is no conversation or the
    model cannot produce a usable summary, and :class:`analysis.LLMUnavailable`
    when the backend is gone.
    """
    key = session["key"]
    upto = db.latest_event_id(conn, key)
    events = load_conversation_events(conn, key, upto)
    if not events:
        raise analysis.LLMInvalid(
            f"no stored conversation events for {key}; run `pase sync`"
        )

    conversation = preprocess.build_conversation_text(
        events, preprocess.CONVERSATION_MAX_CHARS
    )
    if conversation.startswith("(no conversation"):
        raise analysis.LLMInvalid(f"no conversation text for {key}")

    latest = preprocess.latest_conversation_text(events)
    if len(conversation) <= preprocess.SUMMARY_MAX_CHARS:
        body = SUMMARY_PROMPT.replace("<<CONVERSATION>>", conversation)
    else:
        chunks, truncated = preprocess.chunk_conversation(conversation)
        notes: list[str] = []
        for index, chunk in enumerate(chunks, start=1):
            prompt = (
                CHUNK_PROMPT
                .replace("<<INDEX>>", str(index))
                .replace("<<TOTAL>>", str(len(chunks)))
                .replace("<<CONVERSATION>>", chunk)
            )
            try:
                note = analysis._chat(
                    cfg,
                    [
                        {"role": "system",
                         "content": "You compress coding-session conversations."},
                        {"role": "user", "content": prompt},
                    ],
                    schema=None,
                )
            except analysis.LLMInvalid:
                continue
            note = analysis.coerce_text(note, "story", limit=1200)[:1200]
            if note:
                notes.append(f"[slice {index}] {note}")
        if not notes:
            # The model could not map any chunk; fall back to the bounded
            # conversation rather than losing the session entirely.
            notes = ["[conversation] " + conversation[-preprocess.SUMMARY_MAX_CHARS:]]
        assembly = "CHUNK SUMMARIES\n" + "\n\n".join(notes)
        assembly += "\n\nLATEST MESSAGES\n" + (latest or "(none)")
        if truncated:
            assembly += (
                "\n\nNOTE: the middle of a very long conversation was omitted; "
                "say so in the story if it matters."
            )
        body = SUMMARY_PROMPT.replace("<<CONVERSATION>>", assembly)

    summary = _request_summary(cfg, body)
    summary.source = SOURCE_LLM
    summary.model = str(getattr(cfg, "llm_model", "") or "")
    summary.upto_event_id = upto
    entries = preprocess.conversation_entries(events)
    return finalize_summary(summary, entries, session)


def _request_summary(cfg, body: str) -> SummaryData:
    messages = [
        {"role": "system",
         "content": "You write terse, conservative session handoff notes. "
                    "Output strict JSON only."},
        {"role": "user", "content": body},
    ]
    content = analysis._chat(
        cfg, messages, schema=SUMMARY_SCHEMA, schema_name="session_summary"
    )
    try:
        return parse_summary(content)
    except analysis.LLMInvalid as first_error:
        messages.append({"role": "assistant", "content": content[:2000]})
        messages.append({"role": "user", "content": STRICT_RETRY})
        content = analysis._chat(
            cfg, messages, schema=SUMMARY_SCHEMA, schema_name="session_summary"
        )
        try:
            return parse_summary(content)
        except analysis.LLMInvalid:
            raise analysis.LLMInvalid(
                f"invalid summary after retry: {first_error}"
            ) from None


def parse_summary(content: str) -> SummaryData:
    """Parse the strict-JSON reply, coercing small-model output conservatively."""
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise analysis.LLMInvalid("no JSON object in summary reply")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise analysis.LLMInvalid(f"invalid summary JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise analysis.LLMInvalid("summary reply is not a JSON object")

    title = _clean_title(analysis.coerce_text(data.get("title"), "title"))
    what = analysis.coerce_text(
        data.get("what"), "what", limit=_MAX_WHAT
    )[:_MAX_WHAT]
    story = analysis.coerce_text(
        data.get("story"), "story", limit=_MAX_STORY
    )[:_MAX_STORY]
    reason = analysis.coerce_text(
        data.get("close_reason"), "close_reason", limit=_MAX_REASON
    )[:_MAX_REASON]
    next_action = analysis.coerce_text(
        data.get("next_action"), "next_action", limit=_MAX_NEXT
    )[:_MAX_NEXT]
    if not what and not story:
        raise analysis.LLMInvalid("summary has no usable text fields")
    if not story:
        story = what
    if not what:
        what = story

    return SummaryData(
        title=title,
        what=what,
        story=story,
        close_verdict=_coerce_verdict(data.get("close_verdict")),
        close_reason=reason,
        next_action=next_action,
    )


def _clean_title(value: str) -> str:
    title = " ".join(str(value or "").split())
    title = title.strip(" \t\"'`#*-")
    if len(title) > _MAX_TITLE:
        title = title[: _MAX_TITLE - 1].rstrip() + "…"
    return title


def _coerce_verdict(value) -> str:
    if not isinstance(value, str):
        return CLOSE_KEEP
    verdict = value.strip().casefold().replace("-", "_").replace(" ", "_")
    if verdict == CLOSE_SAFE or verdict in {"safe", "close", "closed"}:
        return CLOSE_SAFE
    if verdict == CLOSE_NEEDS_USER or verdict in {
        "needs_you", "needs_user_input", "blocked", "question", "approval",
    }:
        return CLOSE_NEEDS_USER
    return CLOSE_KEEP


_QUESTION_MARKERS = (
    "?", "¿", "would you like", "do you want", "should i", "shall i",
    "let me know", "can you confirm", "waiting for your", "your call",
    "which one", "what do you prefer", "quieres que", "avísame",
)


def conversation_ended(entries) -> bool:
    """Deterministic guard: did the assistant finish a complete conclusion?

    Conservative by construction. A question, a user message in the tail, no
    assistant text, or an explicit "let me know" all mean the conversation is
    still open.
    """
    if not entries:
        return False
    label, text = entries[-1]
    if label != "assistant":
        return False
    lowered = text.casefold()
    if any(marker in lowered for marker in _QUESTION_MARKERS):
        return False
    if len(text.strip()) < 12:
        return False
    return True


def fallback_next(entries) -> str:
    """One deterministic next step built from conversation prose only."""
    last_user = ""
    for label, text in reversed(entries):
        if label == "user":
            last_user = " ".join(text.split())
            break
    if last_user:
        step = "Continue with: " + last_user
    else:
        step = "Review the last exchange and decide the next step."
    if len(step) > 300:
        step = step[:299].rstrip() + "…"
    return step


def finalize_summary(summary: SummaryData, entries, session) -> SummaryData:
    """Apply the conservative close rules and deterministic fallbacks."""
    status = str((session["status"] if session is not None else "") or "")
    verdict = summary.close_verdict

    if verdict == CLOSE_SAFE and not conversation_ended(entries):
        verdict = CLOSE_KEEP
        # Never keep a "Done." reason next to a now-open verdict.
        summary.close_reason = (
            "The conversation did not clearly end with a complete conclusion."
        )
    if verdict == CLOSE_NEEDS_USER and status not in BLOCKED_STATUSES:
        verdict = CLOSE_KEEP
    if verdict not in (CLOSE_SAFE, CLOSE_KEEP, CLOSE_NEEDS_USER):
        verdict = CLOSE_KEEP

    if verdict == CLOSE_SAFE:
        summary.next_action = ""
        if not summary.close_reason:
            summary.close_reason = "The conversation ended with a complete conclusion."
    elif not summary.next_action:
        summary.next_action = fallback_next(entries)

    summary.close_verdict = verdict
    return summary


def close_label(verdict: str) -> str:
    if verdict == CLOSE_SAFE:
        return "[close]"
    if verdict == CLOSE_NEEDS_USER:
        return "[needs you]"
    if verdict == CLOSE_KEEP:
        return "[keep]"
    return ""


def close_text(summary) -> str:
    """Human Close line: ``Not yet — reason`` / ``Safe to close — reason``."""
    if summary is None:
        return "unknown"
    verdict = summary["close_verdict"] if not isinstance(summary, dict) else \
        summary.get("close_verdict", "")
    reason = summary["close_reason"] if not isinstance(summary, dict) else \
        summary.get("close_reason", "")
    if verdict == CLOSE_SAFE:
        prefix = "Safe to close"
    elif verdict == CLOSE_NEEDS_USER:
        prefix = "Needs you"
    elif verdict == CLOSE_KEEP:
        prefix = "Not yet"
    else:
        return "unknown"
    reason = " ".join(str(reason or "").split())
    return prefix + (" — " + reason if reason else "")
