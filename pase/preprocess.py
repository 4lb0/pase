"""Deterministic transcript pre-processor.

Raw history never reaches the model. This module turns stored events into a
small, bounded digest of user prompts, assistant prose and one-line tool
summaries. It is deterministic, so it is also useful without an LLM.
"""

from __future__ import annotations

import re

from .readers.base import ANSI_RE, clean_text

PER_KIND_LIMIT = {
    "user": 900,
    "assistant": 700,
    "tool": 180,
    "compact": 500,
    "system": 300,
}

LABELS = {
    "user": "user",
    "assistant": "assistant",
    "tool": "tool",
    "compact": "compaction",
    "system": "system",
}

BOILERPLATE_MARKERS = (
    "<local-command-stdout>",
    "<command-name>",
    "Caveat: The messages below were generated",
)

# --- conversation-only digest (session summaries) -------------------------
# A summary is a handoff note for a human, so it is built from user and
# assistant prose only. Tools, tool results, commands, file contents, base64
# blobs and ANSI never enter it. The budget is deliberately larger than the
# 6k tool-aware analysis digest (the TUI summary is not constrained by the
# 2k-context Ollama path).
CONVERSATION_KIND_LIMITS = {
    "user": 2400,
    "assistant": 3600,
}
CONVERSATION_MAX_CHARS = 96_000
SUMMARY_MAX_CHARS = 24_000
SUMMARY_CHUNK_CHARS = 16_000
SUMMARY_MAX_CHUNKS = 6

_PAYLOAD_MARKERS = (
    "<tool_result",
    "</tool_result",
    '"tool_use_id"',
    "data:image/",
    "data:application/",
    "<system-reminder>",
    "</system-reminder>",
    "<pasted_content",
    "</pasted_content>",
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<agent-message>",
    "<task-notification>",
    "Caveat: The messages below were generated",
)
_BASE64_RE = re.compile(r"(?:[A-Za-z0-9+/]{4}){40,}={0,2}")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_WRAPPED_PAYLOAD_RE = re.compile(
    r"<(pasted_content|system-reminder|agent-message|task-notification)\b"
    r"[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)


def _strip_payload_blocks(text: str) -> str:
    """Drop long fenced/wrapped file dumps but keep short inline snippets."""
    def replace(match: re.Match) -> str:
        block = match.group(0)
        if len(block) <= 300:
            return block
        return "[omitted payload]"

    text = _FENCE_RE.sub(replace, text)
    text = _WRAPPED_PAYLOAD_RE.sub(replace, text)
    return text


def _looks_like_payload(text: str) -> bool:
    lowered = text.casefold()
    if any(marker.casefold() in lowered for marker in _PAYLOAD_MARKERS):
        return True
    if _BASE64_RE.search(text):
        return True
    # A single 400+ character ASCII token is a blob/code line, not
    # conversation. Non-ASCII prose (CJK, etc.) often has no spaces, so it is
    # kept.
    if any(len(token) > 400 and token.isascii() for token in text.split()):
        return True
    return False


def conversation_entries(events) -> list[tuple[str, str]]:
    """Return ``[(label, text)]`` for user + assistant prose only.

    Tool events, tool results, command wrappers, fenced file dumps, base64 and
    repeated boilerplate are excluded. Duplicate long texts are kept once.
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in events:
        kind = str(_get(row, "kind", "") or "")
        if kind not in CONVERSATION_KIND_LIMITS:
            continue
        raw = _get(row, "text", "") or ""
        text = clean_text(_strip_payload_blocks(str(raw)),
                          CONVERSATION_KIND_LIMITS[kind])
        if not text or _looks_like_payload(text):
            continue
        if kind in ("assistant", "system") and any(
            marker.casefold() in text.casefold()
            for marker in BOILERPLATE_MARKERS
        ):
            continue
        key = text.casefold()
        if len(key) > 40 and key in seen:
            continue
        seen.add(key)
        out.append((LABELS[kind], text))
    return out


def build_conversation_text(
    events, max_chars: int = CONVERSATION_MAX_CHARS
) -> str:
    """A bounded conversation-only digest, keeping the first prompt and tail."""
    entries = conversation_entries(events)
    if not entries:
        return "(no conversation content available)"

    rendered = [f"[{label}] {text}" for label, text in entries]
    full = "\n".join(rendered)
    if len(full) <= max_chars:
        return full

    first_user = next(
        (i for i, (label, _) in enumerate(entries) if label == "user"), None
    )
    head_index = first_user if first_user is not None else 0
    head = rendered[head_index]
    head_budget = max(300, min(3000, max_chars // 3))
    if len(head) > head_budget:
        head = head[: head_budget - 1].rstrip() + "…"

    marker = "[… earlier conversation omitted …]"
    tail_budget = max(0, max_chars - len(head) - len(marker) - 2)
    tail: list[str] = []
    used = 0
    for index in range(len(rendered) - 1, -1, -1):
        if index == head_index:
            continue
        line = rendered[index]
        cost = len(line) + 1
        if used + cost > tail_budget:
            break
        tail.append(line)
        used += cost
    tail.reverse()

    if not tail:
        return (head + "\n" + marker)[:max_chars]
    output = head + "\n" + marker + "\n" + "\n".join(tail)
    return output[:max_chars]


def chunk_conversation(
    text: str,
    chunk_chars: int = SUMMARY_CHUNK_CHARS,
    max_chunks: int = SUMMARY_MAX_CHUNKS,
) -> tuple[list[str], bool]:
    """Split a conversation digest into map-reduce chunks.

    Returns ``(chunks, truncated)``. Chunks break on line boundaries where
    possible; an oversized single line is hard-sliced. The number of chunks is
    capped so a pathological transcript cannot fan out into dozens of calls;
    the final reduce prompt always carries the latest messages separately.
    """
    text = text or ""
    chunk_chars = max(500, int(chunk_chars))
    if not text:
        return [], False
    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for line in text.splitlines():
        if len(line) + 1 > chunk_chars:
            if current:
                chunks.append("\n".join(current))
                current, used = [], 0
            for start in range(0, len(line), chunk_chars):
                chunks.append(line[start:start + chunk_chars])
            continue
        if used + len(line) + 1 > chunk_chars and current:
            chunks.append("\n".join(current))
            current, used = [], 0
        current.append(line)
        used += len(line) + 1
    if current:
        chunks.append("\n".join(current))

    truncated = len(chunks) > max_chunks
    if truncated:
        chunks = chunks[:max_chunks]
    return chunks, truncated


def latest_conversation_text(events, count: int = 6,
                             max_chars: int = 4000) -> str:
    """The last few conversation entries, used by the reduce prompt."""
    entries = conversation_entries(events)
    selected = entries[-max(1, int(count)):]
    text = "\n".join(f"[{label}] {value}" for label, value in selected)
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def _get(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def normalize_events(events, max_chars: int = 12000) -> list[tuple[str, str]]:
    """Return ``[(label, text)]`` with duplicates and payloads removed."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in events:
        kind = str(_get(row, "kind", "") or "")
        if kind not in PER_KIND_LIMIT:
            continue
        text = clean_text(_get(row, "text", "") or "", PER_KIND_LIMIT[kind])
        if not text:
            continue
        if kind in ("assistant", "system") and any(
            marker in text for marker in BOILERPLATE_MARKERS
        ):
            continue
        key = text.casefold()
        if len(key) > 40 and key in seen:
            continue
        seen.add(key)
        out.append((LABELS[kind], text))
    return out


def build_digest(events, max_chars: int = 12000) -> str:
    """Build a bounded digest, keeping the first prompt and the recent tail."""
    entries = normalize_events(events, max_chars)
    if not entries:
        return "(no transcript content available)"

    rendered = [f"[{label}] {text}" for label, text in entries]
    full = "\n".join(rendered)
    if len(full) <= max_chars:
        return full

    # Always keep the first user prompt: it carries the original intent.
    first_user = next(
        (i for i, (label, _) in enumerate(entries) if label == "user"), None
    )
    head_index = first_user if first_user is not None else 0
    head = rendered[head_index]
    head_budget = max(200, min(1500, max_chars // 3))
    if len(head) > head_budget:
        head = head[: head_budget - 1].rstrip() + "…"

    marker = "[… earlier events omitted …]"
    tail_budget = max(0, max_chars - len(head) - len(marker) - 2)
    tail: list[str] = []
    used = 0
    for index in range(len(rendered) - 1, -1, -1):
        if index == head_index:
            continue
        line = rendered[index]
        cost = len(line) + 1
        if used + cost > tail_budget:
            break
        tail.append(line)
        used += cost
    tail.reverse()

    if not tail:
        return (head + "\n" + marker)[:max_chars]
    output = head + "\n" + marker + "\n" + "\n".join(tail)
    if len(output) > max_chars:
        output = output[:max_chars]
    return output


def first_user_prompt(events) -> str:
    for row in events:
        if str(_get(row, "kind", "") or "") == "user":
            text = clean_text(_get(row, "text", "") or "", 500)
            if text:
                return text
    return ""


def latest_user_prompt(events) -> str:
    latest = ""
    for row in events:
        if str(_get(row, "kind", "") or "") == "user":
            text = clean_text(_get(row, "text", "") or "", 500)
            if text:
                latest = text
    return latest


def latest_assistant_text(events) -> str:
    latest = ""
    for row in events:
        if str(_get(row, "kind", "") or "") == "assistant":
            text = clean_text(_get(row, "text", "") or "", 500)
            if text:
                latest = text
    return latest
