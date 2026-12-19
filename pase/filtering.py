"""Accent-insensitive row filtering shared by the live view and the TUI."""

from __future__ import annotations

import unicodedata


def _value(mapping, key: str, default=None):
    try:
        return mapping[key]
    except (KeyError, IndexError, TypeError):
        return default


def fold_text(text: str) -> str:
    """Lowercase and strip diacritics, so ``sincronizacion`` finds
    ``Sincronización``."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return plain.casefold()


def view_search_text(view: dict) -> str:
    item = _value(view, "item", {}) or {}
    statuses = _value(view, "statuses", []) or []
    last = _value(view, "last", {}) or {}
    return fold_text(" ".join([
        str(_value(item, "id", "")),
        str(_value(view, "key", "")),
        str(_value(view, "kind", "")),
        str(_value(view, "name", "")),
        str(_value(view, "title", "")),
        str(_value(view, "status", "")),
        str(_value(view, "project", "")),
        str(_value(view, "why", "")),
        str(_value(view, "what", "")),
        str(_value(view, "story", "")),
        str(_value(view, "close_text", "")),
        str(_value(view, "next_action", "")),
        str(_value(view, "remaining", "")),
        str(_value(view, "classification", "")),
        str(_value(last, "label", "")),
        str(_value(last, "text", "")),
        " ".join(str(badge).strip("[]") for badge in _value(view, "badges", []) or []),
        " ".join(str(status) for status in statuses),
    ]))


def view_matches(view: dict, query: str) -> bool:
    """Every whitespace-separated term must appear somewhere in the row."""
    terms = fold_text(query).split()
    haystack = view_search_text(view)
    return all(term in haystack for term in terms)


def filter_views(views: list[dict], query: str) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return list(views)
    return [view for view in views if view_matches(view, query)]
