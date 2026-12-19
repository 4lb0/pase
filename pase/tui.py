"""Optional interactive, full-screen return view for PASE.

The visual language deliberately mirrors ``sessions-ls``: alternate screen, raw
mode, hidden cursor, a header with live counts and a clock, a dim rule, one-line
rows with a hotkey and glyph, a dim rule, a preview pane for the selected item,
and a footer with the summary progress ([done/total]), the tokens spent and the
session being summarized (`?` opens the shortcut help). Narrow terminals drop
the badge/age columns and then the preview; rows never wrap and the last column
is never written.

The TUI is read-only with respect to work-item state. It can copy the
continuation prompt, jump to or close a live tmux pane, and run a deterministic
``sync`` (never the LLM) on explicit request; ``done``/``dismiss``/``snooze``
stay in the plain CLI.

The first live page completes 20 rows with past conversations read from the
agents' own stores (OpenCode, Claude Code and pi). Past rows are marked
``[inactive]``; ``PgUp``/``PgDn`` page through 20 older ones, and ``Enter``
reopens a past row in its agent and closes PASE.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
import unicodedata

from . import analysis, db, history, inbox, live, summaries, sync
from .filtering import filter_views, fold_text, view_matches, view_search_text

MIN_WIDTH = 40
MIN_HEIGHT = 10
HOTKEYS = "1234567890"
LIVE_REFRESH_SECONDS = 1.0

TTY_MESSAGE = (
    "tui requires an interactive terminal (stdin and stdout must be a TTY); "
    "run `pase` for the plain return view"
)

# ANSI building blocks.
ALT_ON = "\x1b[?1049h"
ALT_OFF = "\x1b[?1049l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"
WRAP_OFF = "\x1b[?7l"
WRAP_ON = "\x1b[?7h"
CLEAR = "\x1b[2J"
HOME = "\x1b[H"
CLEAR_BELOW = "\x1b[J"
CLEAR_LINE_END = "\x1b[K"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REVERSE = "\x1b[7m"
RESET = "\x1b[0m"

STATUS_COLORS = {
    "working": "\x1b[32m",
    "awaiting": "\x1b[33m",
    "question": "\x1b[36m",
    "approval": "\x1b[1;31m",
    "unknown": "\x1b[2m",
    # PASE glyph semantics.
    "active": "\x1b[32m",
    "blocked": "\x1b[1;31m",
    "stale": "\x1b[2m",
    "legacy": "\x1b[2m",
    "inactive": "\x1b[2m",
    "done": "\x1b[32m",
}
BADGE_COLORS = {
    "[blocked]": "\x1b[1;31m",
    "[unclear]": "\x1b[33m",
    "[legacy]": "\x1b[2m",
    "[analysis]": "\x1b[36m",
    "[stale]": "\x1b[2m",
    "[inactive]": "\x1b[2m",
    "[checkpoint]": "\x1b[32m",
    "[close]": "\x1b[32m",
    "[keep]": "\x1b[33m",
    "[needs you]": "\x1b[1;31m",
    "[unsummarized]": "\x1b[33m",
    "[analyzed]": "\x1b[36m",
    "[unanalyzed]": "\x1b[33m",
}

# Title colours: agent-specific so opencode and claude are distinguishable at
# a glance. Checkpoint/detail titles fall back to the neutral title colour.
TITLE_COLOR = "\x1b[1;36m"
KIND_COLORS = {
    "opencode": "\x1b[1;36m",   # bold cyan
    "claude": "\x1b[1;35m",     # bold magenta
}


def _kind_color(kind) -> str:
    return KIND_COLORS.get(str(kind or "").lower(), TITLE_COLOR)

# sessions-ls status glyphs (the spinner is static here: the TUI redraws on
# input/refresh, not on a one-second animation tick).
STATUS_GLYPHS = {
    "working": "⠋",
    "awaiting": "○",
    "question": "?",
    "approval": "!",
    "unknown": "?",
    "inactive": "◇",
}

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

SEQUENCES = {
    "[A": "up",
    "[B": "down",
    "[C": "right",
    "[D": "left",
    "OA": "up",
    "OB": "down",
    "OC": "right",
    "OD": "left",
    "[H": "home",
    "[F": "end",
    "OH": "home",
    "OF": "end",
    "[1~": "home",
    "[4~": "end",
    "[5~": "pgup",
    "[6~": "pgdown",
    "[2~": "insert",
    "[3~": "delete",
}


class TTYError(RuntimeError):
    """The terminal cannot host the TUI."""


# ---------------------------------------------------------------------------
# display width (CJK counts 2, combining marks 0, accents 1)
# ---------------------------------------------------------------------------

def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def cell_width(text: str) -> int:
    """Display width in terminal cells."""
    return sum(char_width(ch) for ch in text)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def one_line(text: str) -> str:
    return " ".join((text or "").split())


def truncate(text: str, width: int) -> str:
    """Truncate to *width* cells without splitting a wide glyph; adds ``…``."""
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def truncate_left(text: str, width: int) -> str:
    """Keep the tail of *text*, prefixing an ellipsis when needed."""
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "…" + "".join(reversed(out))


def pad(text: str, width: int) -> str:
    """Pad ANSI-free *text* with spaces up to *width* cells."""
    return text + " " * max(0, width - cell_width(text))


def format_tokens(total: int, estimated: bool = False) -> str:
    """Compact human token count: ``940 tok``, ``12.3k tok``, ``1.2M tok``."""
    try:
        total = max(0, int(total or 0))
    except (TypeError, ValueError):
        total = 0
    if total < 1000:
        text = f"{total} tok"
    elif total < 1_000_000:
        text = f"{total / 1000:.1f}k tok"
    else:
        text = f"{total / 1_000_000:.1f}M tok"
    return ("~" + text) if estimated else text


def wrap_text(text: str, width: int) -> list[str]:
    """Hard-wrap *text* to *width* cells, keeping wide glyphs intact."""
    width = max(1, width)
    if not text:
        return [""]
    lines: list[str] = []
    for raw in text.split("\n"):
        if cell_width(raw) <= width:
            lines.append(raw)
            continue
        current = ""
        used = 0
        for ch in raw:
            w = char_width(ch)
            if used + w > width:
                lines.append(current)
                current = ""
                used = 0
            current += ch
            used += w
        lines.append(current)
    return lines


def _value(mapping, key: str, default=None):
    try:
        return mapping[key]
    except (KeyError, IndexError, TypeError):
        return default


# ---------------------------------------------------------------------------
# filtering and badges
# ---------------------------------------------------------------------------

def view_badges(view: dict) -> list[str]:
    badges = _value(view, "badges", None)
    if badges is not None:
        return list(badges)
    result: list[str] = []
    if _value(view, "blocked", False):
        result.append("[blocked]")
    if _value(view, "unclear", False):
        result.append("[unclear]")
    if _value(view, "origin", "") == "analysis":
        result.append("[analysis]")
    if _value(view, "legacy", False):
        result.append("[legacy]")
    if _value(view, "stale", False):
        result.append("[stale]")
    return result


def view_glyph(view: dict) -> tuple[str, str]:
    glyph = _value(view, "glyph", None)
    kind = _value(view, "glyph_kind", None)
    if glyph:
        return str(glyph), str(kind or "active")
    if _value(view, "blocked", False):
        return "!", "blocked"
    if not _value(view, "checkpoint_at", 0):
        return "?", "legacy"
    if _value(view, "stale", False):
        return "○", "stale"
    return "●", "active"


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color else text


def _take_cells(text: str, width: int) -> tuple[str, int]:
    """Prefix of *text* no wider than *width* cells (no ellipsis)."""
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out), used


def paint_segments(segments, budget: int, color: bool) -> str:
    """Render ``[(text, ansi_code), …]`` to at most *budget* visible cells.

    Width is computed on the visible text only, so composing coloured pieces
    can never overflow the terminal. Without colour the plain concatenation is
    returned (truncated with ``…`` when needed).
    """
    plain = "".join(text for text, _ in segments)
    if not color:
        return truncate(plain, budget)
    if cell_width(plain) <= budget:
        return "".join(
            _paint(text, code, True) if code else text
            for text, code in segments if text
        )
    room = max(0, budget - 1)
    out: list[str] = []
    used = 0
    for text, code in segments:
        if used >= room:
            break
        piece, taken = _take_cells(text, room - used)
        if piece:
            out.append(_paint(piece, code, True) if code else piece)
        used += taken
    return "".join(out) + "…"


def fit_line(line: str, budget: int) -> str:
    """Truncate only when the *visible* text is too wide (keeps ANSI intact)."""
    visible = strip_ansi(line)
    if cell_width(visible) <= budget:
        return line
    return truncate(visible, budget)


# ---------------------------------------------------------------------------
# one line per item
# ---------------------------------------------------------------------------

def render_row(view: dict, width: int, selected: bool = False,
               color: bool = False, now: float | None = None,
               index: int = 0) -> str:
    """Render one item as a single, non-wrapping, width-aware line."""
    budget = max(1, int(width) - 1)
    now = time.time() if now is None else now
    item = _value(view, "item", {}) or {}
    item_id = str(_value(item, "id", "")) or "?"
    project = one_line(str(_value(view, "project", "") or "")) or "-"
    why = one_line(str(_value(view, "why", "") or ""))
    glyph, glyph_kind = view_glyph(view)
    badges = view_badges(view)
    age = str(_value(view, "age", "") or "")
    hot = HOTKEYS[index] if 0 <= index < len(HOTKEYS) else " "
    mark = ("❯" if color else ">") if selected else " "

    show_age = budget >= 56
    show_badges = budget >= 72
    tail_plain = ""
    if show_age and age:
        tail_plain += f"  {age:>4}"
    if show_badges and badges:
        tail_plain += "  " + " ".join(badges)

    prefix_plain = f" {hot} {mark} {glyph} {pad(truncate(item_id, 8), 8)}  "
    room = budget - cell_width(prefix_plain) - cell_width(tail_plain) - 1
    if room < 12:
        tail_plain = ""
        room = budget - cell_width(prefix_plain) - 1
    project_w = 0
    if room >= 28:
        project_w = min(16, max(6, room // 3))
    why_w = max(0, room - (project_w + 2 if project_w else 0))
    body = ""
    if project_w:
        body += pad(truncate(project, project_w), project_w) + "  "
    body += truncate(why or "(unclear)", why_w)

    line = prefix_plain + body + tail_plain
    line = truncate(line, budget).rstrip()
    if color and selected:
        # Inverse over the whole padded row, so no stale background survives.
        return REVERSE + pad(strip_ansi(line), budget) + RESET
    if color:
        coloured_prefix = (
            f" {hot} {mark} {_paint(glyph, STATUS_COLORS.get(glyph_kind, DIM), True)}"
            f" {pad(truncate(item_id, 8), 8)}  "
        )
        coloured_tail = ""
        if show_age and age:
            coloured_tail += f"  {age:>4}"
        if show_badges and badges:
            coloured_badges = "  ".join(
                _paint(badge, BADGE_COLORS.get(badge, DIM), True)
                for badge in badges
            )
            coloured_tail += "  " + coloured_badges
        line = coloured_prefix + body + coloured_tail
        line = line.rstrip()
    return line


def _next_from_checkpoint(view: dict) -> bool:
    """Whether the shown next action is a deliberate user checkpoint."""
    return str(_value(view, "source", "") or "") == "user"


def render_preview(view: dict | None, width: int, color: bool = False,
                   max_lines: int = 10) -> list[str]:
    """The panel under the list: why, verified state, next action, resume."""
    budget = max(1, int(width) - 1)
    if view is None:
        return []
    item = _value(view, "item", {}) or {}
    item_id = str(_value(item, "id", "")) or "?"
    project = one_line(str(_value(view, "project", "") or "")) or "-"
    badges = view_badges(view)
    lines: list[str] = []

    title_segments = [
        ("  ", None),
        (f"{item_id}  {project}", TITLE_COLOR),
    ]
    for badge in badges:
        title_segments.append(("  ", None))
        title_segments.append((badge, BADGE_COLORS.get(badge, DIM)))
    lines.append(paint_segments(title_segments, budget, color))

    def field(label: str, value: str) -> None:
        text = one_line(value)
        lines.append(
            _paint(f"  {label:<7}", DIM, color) + truncate(text, max(1, budget - 9))
        )

    why = one_line(str(_value(view, "why", "") or ""))
    field("why", why or "(unclear — add --why)")
    field("done", one_line(str(_value(view, "done", "") or "")) or
          "(no verified progress)")
    git = _value(view, "git", {}) or {}
    branch = _value(git, "branch", "") or "(detached)"
    if _value(git, "available", False):
        git_line = str(branch)
        if _value(git, "dirty", False):
            changed = len((_value(git, "status_short", "") or "").splitlines())
            git_line += f" · {changed} changed"
        if _value(git, "ahead", 0):
            git_line += f" · ↑{_value(git, 'ahead')}"
        if _value(git, "behind", 0):
            git_line += f" · ↓{_value(git, 'behind')}"
    else:
        git_line = "no git repo" + (
            f" ({_value(git, 'reason')})" if _value(git, "reason") else ""
        )
    field("git", git_line)
    field("remain", one_line(str(_value(view, "remaining", "") or "")) or "(unknown)")
    next_action = one_line(str(_value(view, "next_action", "") or ""))
    next_line = truncate(next_action or "(no next action)", max(1, budget - 9))
    if color and _next_from_checkpoint(view):
        next_line = _paint(next_line, STATUS_COLORS["working"], True)
    lines.append(_paint("  next   ", DIM, color) + next_line)

    sessions = _value(view, "sessions", []) or []
    if sessions:
        rendered = []
        for session in sessions[:3]:
            key = str(_value(session, "key", ""))
            status = str(_value(session, "status", "") or "unknown")
            target = str(_value(session, "tmux_target", "") or "")
            rendered.append(" ".join(bit for bit in (key, status, target) if bit))
        field("sess", " · ".join(rendered))
    else:
        field("sess", "(checkpoint only — no session attached)")
    field("resume", f"pase resume {item_id}")
    return lines[:max_lines]


# ---------------------------------------------------------------------------
# live tab rows (sessions-ls visual language + PASE expansion)
# ---------------------------------------------------------------------------

def live_glyph(view: dict) -> tuple[str, str]:
    status = str(_value(view, "status", "") or "unknown")
    return STATUS_GLYPHS.get(status, "?"), status


def render_live_row(view: dict, width: int, selected: bool = False,
                    color: bool = False, now: float | None = None,
                    index: int = 0) -> str:
    """One live session as a single, non-wrapping, width-aware line."""
    budget = max(1, int(width) - 1)
    status = str(_value(view, "status", "") or "unknown")
    glyph, glyph_kind = live_glyph(view)
    kind = one_line(str(_value(view, "kind", "") or "-"))
    project = one_line(str(_value(view, "project", "") or "-"))
    title = one_line(str(_value(view, "title", "") or _value(view, "name", "")))
    age = str(_value(view, "age", "") or "")
    badges = [str(b) for b in (_value(view, "badges", []) or [])]
    hot = HOTKEYS[index] if 0 <= index < len(HOTKEYS) else " "
    mark = ("❯" if color else ">") if selected else " "

    show_status = budget >= 52
    show_kind = budget >= 44
    show_age = budget >= 40
    # Close badges are the primary summary signal; show them before the very
    # widest layout kicks in.
    show_badges = budget >= 80

    prefix_plain = f" {hot} {mark} {glyph} "
    if show_status:
        prefix_plain += pad(truncate(status, 9), 9) + " "
    if show_kind:
        prefix_plain += pad(truncate(kind, 8), 8) + " "
    if show_age and age:
        prefix_plain += f"{age:>4}  "
    tail_plain = ""
    if show_badges and badges:
        tail_plain = "  " + " ".join(badges)

    project_w = 0
    if budget >= 66:
        project_w = min(16, max(6, budget // 7))
    room = budget - cell_width(prefix_plain) - cell_width(tail_plain)
    project_text = (
        pad(truncate(project, project_w), project_w) if project_w else ""
    )
    room_for_title = max(
        0, room - (cell_width(project_text) + 2 if project_w else 0)
    )
    title_text = truncate(title or "(untitled)", room_for_title)
    body = (project_text + "  " if project_w else "") + title_text
    line = prefix_plain + body + tail_plain
    line = truncate(line, budget).rstrip()

    if color and selected:
        return REVERSE + pad(strip_ansi(line), budget) + RESET
    if color:
        coloured_prefix = (
            f" {hot} {mark} "
            f"{_paint(glyph, STATUS_COLORS.get(glyph_kind, DIM), True)} "
        )
        if show_status:
            coloured_prefix += pad(
                _paint(truncate(status, 9), STATUS_COLORS.get(glyph_kind, DIM),
                       True), 9
            ) + " "
        if show_kind:
            coloured_prefix += pad(truncate(kind, 8), 8) + " "
        if show_age and age:
            coloured_prefix += _paint(f"{age:>4}", DIM, True) + "  "
        coloured_tail = ""
        if show_badges and badges:
            coloured_tail = "  " + "  ".join(
                _paint(badge, BADGE_COLORS.get(badge, DIM), True)
                for badge in badges
            )
        coloured_body = ""
        if project_w:
            coloured_body += _paint(project_text, DIM, True) + "  "
        coloured_body += _paint(title_text, _kind_color(kind), True)
        # Widths were computed on the plain prefix/body/tail; truncating the
        # coloured string would count escape bytes as visible cells.
        coloured = coloured_prefix + coloured_body + coloured_tail
        plain = strip_ansi(coloured)
        if cell_width(plain) > budget:
            return truncate(plain, budget)
        return coloured.rstrip()
    return line


def render_live_preview(view: dict | None, width: int, color: bool = False,
                        max_lines: int = 24) -> list[str]:
    """The preview pane: What / Story / Close / Next plus session refs.

    Conversation-only by design: there are no tool dumps, event tails or git
    lines here. Long story paragraphs wrap; the pane may be taller than the
    terminal and the detail view (as well as the preview list) scrolls.
    """
    budget = max(1, int(width) - 1)
    if view is None:
        return []
    key = str(_value(view, "key", "") or "")
    kind = str(_value(view, "kind", "") or "")
    project = one_line(str(_value(view, "project", "") or "")) or "-"
    status = str(_value(view, "status", "") or "unknown")
    age = str(_value(view, "age", "") or "")
    badges = [str(b) for b in (_value(view, "badges", []) or [])]
    summarized = bool(_value(view, "summarized", False))
    lines: list[str] = []

    title_segments = [
        ("  ", None),
        (key, _kind_color(kind)),
        ("  ", None),
        (project, DIM),
        ("  ", None),
        (status, STATUS_COLORS.get(status, DIM)),
    ]
    if age:
        title_segments.extend([("  ", None), (age, DIM)])
    for badge in badges:
        title_segments.append(("  ", None))
        title_segments.append((badge, BADGE_COLORS.get(badge, DIM)))
    lines.append(paint_segments(title_segments, budget, color))

    def block(label: str, value: str, limit: int = 10) -> None:
        text = one_line(value)
        prefix = f"  {label:<8}"
        indent = " " * cell_width(prefix)
        wrapped = wrap_text(text, max(1, budget - cell_width(prefix)))
        if not wrapped:
            wrapped = [""]
        lines.append(_paint(prefix, DIM, color) + wrapped[0])
        for extra in wrapped[1:limit]:
            lines.append(indent + extra)
        if len(wrapped) > limit:
            lines.append(indent + "…")

    what = str(_value(view, "what", "") or _value(view, "why", "") or "")
    block("what", what or "(no stored conversation)", limit=5)
    block("story", str(_value(view, "story", "") or "") or "(unsummarized)",
          limit=9)
    close = str(_value(view, "close_text", "") or "") if summarized else "unknown"
    block("close", close, limit=2)
    next_action = str(_value(view, "next_action", "") or "")
    inactive = bool(_value(view, "inactive", False))
    if not next_action:
        if inactive:
            next_action = "Enter reopens this session in its agent (PASE closes)"
        elif not summarized and status in ("question", "approval"):
            next_action = "answer the pending question (Enter jumps)"
        elif not summarized:
            next_action = f"run `pase summarize --session {key}`"
        elif str(_value(view, "close_verdict", "")) == "safe_to_close":
            next_action = "(nothing — safe to close)"
        else:
            next_action = "-"
    block("next", next_action, limit=3)
    block("key", key, limit=2)
    transcript = str(_value(view, "transcript_path", "") or "")
    block("transcript", transcript or "(none)", limit=2)
    tmux = str(_value(view, "tmux_target", "") or "")
    if tmux:
        block("tmux", tmux, limit=2)
    return lines[:max_lines]


# ---------------------------------------------------------------------------
# returns detail/resume colours (applied by the TUI, not the CLI renderer)
# ---------------------------------------------------------------------------

RETURN_SECTION_LABELS = {
    "Why", "Why & Goal", "Status", "Verified state", "Done", "Decisions",
    "Remaining", "Next action", "Sessions", "Git", "Notes", "Checkpoint",
    "Brief", "Last events", "Session", "Continuation prompt",
}


def colour_return_document(
    lines: list[str], color: bool = True, next_is_checkpoint: bool = False
) -> list[str]:
    """Colour the returns detail/resume document lines for the TUI.

    The first non-empty line (the title) uses ``TITLE_COLOR``; section labels
    are dim; the value under ``Next action`` is green when it came from a user
    checkpoint and normal otherwise. The plain CLI output is untouched.
    """
    if not color:
        return list(lines)
    out: list[str] = []
    seen_title = False
    next_value = False
    for line in lines:
        stripped = line.strip()
        if not seen_title and stripped:
            out.append(_paint(line, TITLE_COLOR, True))
            seen_title = True
            continue
        if line == stripped and stripped in RETURN_SECTION_LABELS:
            out.append(_paint(line, DIM, True))
            next_value = stripped == "Next action"
            continue
        if next_value and line.startswith("  ") and stripped:
            if next_is_checkpoint:
                out.append(_paint(line, STATUS_COLORS["working"], True))
            else:
                out.append(line)
            next_value = False
            continue
        out.append(line)
    return out


# ---------------------------------------------------------------------------
# key parsing
# ---------------------------------------------------------------------------

def parse_keys(data: str) -> list[str]:
    """Turn decoded terminal input into logical key names."""
    keys: list[str] = []
    i = 0
    while i < len(data):
        ch = data[i]
        if ch == "\x1b":
            rest = data[i + 1:]
            matched = None
            for sequence, key in SEQUENCES.items():
                if rest.startswith(sequence):
                    matched = (sequence, key)
                    break
            if matched is not None:
                keys.append(matched[1])
                i += 1 + len(matched[0])
            elif rest.startswith("["):
                end = i + 2
                while end < len(data) and not ("@" <= data[end] <= "~"):
                    end += 1
                keys.append("unknown")
                i = end + 1 if end < len(data) else len(data)
            elif rest.startswith("O") and len(rest) >= 2:
                keys.append("unknown")
                i += 3
            else:
                keys.append("esc")
                i += 1
            continue
        if ch in "\r\n":
            keys.append("enter")
        elif ch == "\x03":
            keys.append("quit")
        elif ch in ("\x7f", "\x08"):
            keys.append("backspace")
        elif ch == "\x15":
            keys.append("clear")
        elif ch == "\x02":
            keys.append("pgup")
        elif ch == "\x06":
            keys.append("pgdown")
        elif ch == "\t":
            keys.append("tab")
        else:
            keys.append(ch)
        i += 1
    return keys


def read_keys(fd: int, timeout: float) -> list[str]:
    """Read and decode available keys. A lone ESC waits for a split sequence."""
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        return []
    if not ready:
        return []
    try:
        data = os.read(fd, 1024)
    except OSError:
        return []
    if not data:
        return []
    text = data.decode("utf-8", "replace")
    if text == "\x1b":
        try:
            ready, _, _ = select.select([fd], [], [], 0.02)
        except (OSError, ValueError):
            ready = []
        if ready:
            try:
                text += os.read(fd, 1024).decode("utf-8", "replace")
            except OSError:
                pass
    return parse_keys(text)


# ---------------------------------------------------------------------------
# state machine (no terminal I/O; unit-testable)
# ---------------------------------------------------------------------------

def _view_id(view: dict | None) -> str:
    if not view:
        return ""
    return str(_value(_value(view, "item", {}) or {}, "id", ""))


class TuiState:
    """Selection, filter and preview/document cache for the TUI."""

    def __init__(self) -> None:
        self.all_views: list[dict] = []
        self.views: list[dict] = []
        self.query = ""
        self.cursor = 0
        self.mode = "list"          # list | detail | resume | help
        self.scroll = 0
        self.message = ""
        self.editing_filter = False
        self.filter_before = ""
        self.show_all = False
        self.detail_cache: dict[tuple[str, str], str] = {}
        self.preview_cache: dict[tuple[str, int], list[str]] = {}

    # -- selection -----------------------------------------------------
    def selected_view(self) -> dict | None:
        if 0 <= self.cursor < len(self.views):
            return self.views[self.cursor]
        return None

    def selected_id(self) -> str:
        return _view_id(self.selected_view())

    def _restore(self, keep_id: str) -> None:
        if keep_id:
            for index, view in enumerate(self.views):
                if _view_id(view) == keep_id:
                    self.cursor = index
                    return
        if not self.views:
            self.cursor = 0
        else:
            self.cursor = max(0, min(self.cursor, len(self.views) - 1))

    def _apply(self, query: str, keep_id: str) -> None:
        self.views = filter_views(self.all_views, query)
        self._restore(keep_id)

    def set_views(self, views: list[dict]) -> None:
        keep = self.selected_id()
        self.all_views = list(views)
        self._apply(self.query, keep)

    def set_query(self, query: str) -> None:
        keep = self.selected_id()
        self.query = query
        self._apply(query, keep)

    def move(self, delta: int) -> None:
        if not self.views:
            return
        self.cursor = max(0, min(len(self.views) - 1, self.cursor + delta))

    def top(self) -> None:
        self.cursor = 0

    def bottom(self) -> None:
        self.cursor = max(0, len(self.views) - 1)

    def jump(self, index: int) -> None:
        if 0 <= index < len(self.views):
            self.cursor = index

    # -- filter editing ------------------------------------------------
    def start_filter(self) -> None:
        self.filter_before = self.query
        self.editing_filter = True

    def cancel_filter(self) -> None:
        self.editing_filter = False
        keep = self.selected_id()
        self.query = self.filter_before
        self._apply(self.query, keep)

    def accept_filter(self) -> None:
        self.editing_filter = False

    def clear_filter(self) -> None:
        self.set_query("")

    # -- data ----------------------------------------------------------
    def refresh(self, conn, cfg, now: float | None = None) -> bool:
        keep = self.selected_id()
        try:
            limit = None if self.show_all else int(
                getattr(cfg, "max_rows", 5) or 0
            )
            views = inbox.list_views(
                conn, cfg, time.time() if now is None else now,
                show_all=self.show_all, limit=limit,
            )
        except Exception as exc:  # a bad row must not kill the screen
            self.message = f"refresh failed: {exc}"
            return False
        self.all_views = views
        self._apply(self.query, keep)
        self.clear_cache()
        return True

    def toggle_all(self) -> None:
        self.show_all = not self.show_all

    def clear_cache(self) -> None:
        self.detail_cache.clear()
        self.preview_cache.clear()

    def preview(self, view: dict | None, width: int, color: bool,
                max_lines: int) -> list[str]:
        """Cached preview lines; never runs live git on a keypress."""
        item_id = _view_id(view)
        if not item_id:
            return []
        key = (item_id, width)
        if key not in self.preview_cache:
            self.preview_cache[key] = render_preview(
                view, width, color=color, max_lines=10
            )
        return self.preview_cache[key][:max_lines]

    # -- detail / resume ----------------------------------------------
    def document(self, conn, cfg, item_id: str, kind: str) -> str:
        """Cached ``render_show``/``render_resume`` text.

        Live git is collected once when the view is opened (or after R), never
        on every keypress. A render failure is cached as text and surfaced in
        the status line, so the TUI keeps running.
        """
        key = (kind, item_id)
        if key in self.detail_cache:
            return self.detail_cache[key]
        try:
            if kind == "detail":
                text = inbox.render_show(conn, item_id, cfg, live_git=True)
            else:
                text = inbox.render_resume(conn, item_id, cfg)
        except Exception as exc:  # a broken item must not kill the TUI
            text = f"{kind} render failed: {exc}"
            self.message = f"render failed: {exc}"
        self.detail_cache[key] = text
        return text

    def current_document(self, conn, cfg) -> str:
        if self.mode not in ("detail", "resume"):
            return ""
        item_id = self.selected_id()
        if not item_id:
            return ""
        return self.document(conn, cfg, item_id, self.mode)

    def open_detail(self, conn, cfg) -> None:
        view = self.selected_view()
        if view is None:
            self.message = "nothing selected"
            return
        self.mode = "detail"
        self.scroll = 0
        self.document(conn, cfg, _view_id(view), "detail")

    def open_resume(self, conn, cfg) -> None:
        view = self.selected_view()
        if view is None:
            self.message = "nothing selected"
            return
        self.mode = "resume"
        self.scroll = 0
        self.document(conn, cfg, _view_id(view), "resume")

    def back_to_list(self) -> None:
        self.mode = "list"
        self.scroll = 0

    # -- actions -------------------------------------------------------
    def copy_selected(self) -> bool:
        view = self.selected_view()
        if view is None:
            self.message = "nothing to copy"
            return False
        try:
            ok, message = inbox.copy_text(inbox.continuation_prompt(view))
        except Exception as exc:
            self.message = f"copy failed: {exc}"
            return False
        self.message = message if ok else f"copy failed: {message}"
        return ok


class LiveState(TuiState):
    """Selection/filter/cache for the live tab.

    Rows are the same dicts ``live.build`` produces; they carry ``item.id`` so
    the base selection machinery (preserve by id, filter, cursor) works
    unchanged. Only refresh/preview/document differ.
    """

    def __init__(self) -> None:
        super().__init__()
        self.source = "sessions-ls"
        # Git is the expensive part of a build. The TUI re-reads the live list
        # every second, so reuse git info for a few seconds unless the user
        # explicitly refreshes (R clears this).
        self.git_cache: dict = {}
        self.git_ttl = 10.0
        self.history = history.HistoryIndex()
        self.history_page = 0
        self.history_pages = 1
        self.history_total = 0
        self.history_has_older = False
        self.history_has_newer = False
        self.history_page_size = live.HISTORY_PAGE_SIZE
        self.active_total = 0
        self.active_matches = 0
        self.history_matches = 0
        # Full unfiltered catalogue from the last refresh so filter keystrokes
        # never re-run discovery or heavy per-session work.
        self._catalog_ready = False
        self._catalog_live: list[dict] = []
        self._catalog_past: list[dict] = []
        self._catalog_now = 0.0
        self._catalog_source = "sessions-ls"

    def _apply_doc(self, doc: dict, keep: str) -> None:
        self.all_views = list(doc.get("sessions") or [])
        self.source = str(doc.get("source") or "")
        self.history_page = int(doc.get("history_page") or 0)
        self.history_pages = max(1, int(doc.get("history_pages") or 1))
        self.history_total = int(doc.get("history_total") or 0)
        self.history_has_older = bool(doc.get("history_has_older", False))
        self.history_has_newer = bool(doc.get("history_has_newer", False))
        self.active_total = int(doc.get("active_count") or 0)
        self.active_matches = int(
            doc.get("active_matches", self.active_total) or 0
        )
        self.history_matches = int(
            doc.get("history_matches", self.history_total) or 0
        )
        self._apply(self.query, keep)
        self.clear_cache()

    def refresh(self, conn, cfg, now: float | None = None) -> bool:
        keep = self.selected_id()
        now = time.time() if now is None else now
        try:
            past = self.history.sessions(cfg, now=now)
        except Exception:
            # Past history is a bonus: a broken store must not hide live rows.
            past = []
        catalog: dict = {}
        try:
            doc = live.build(
                conn, cfg, now=now,
                git_cache=self.git_cache,
                git_ttl=self.git_ttl,
                past=past,
                history_page=self.history_page,
                history_page_size=self.history_page_size,
                query=self.query,
                catalog=catalog,
            )
        except Exception as exc:  # a broken discovery must not kill the screen
            self.message = f"live refresh failed: {exc}"
            return False
        self._catalog_ready = True
        self._catalog_live = list(catalog.get("live_views") or [])
        self._catalog_past = list(catalog.get("past_views") or [])
        self._catalog_now = float(catalog.get("now") or now)
        self._catalog_source = str(catalog.get("source") or doc.get("source") or "")
        self._apply_doc(doc, keep)
        return True

    def set_query(self, query: str) -> None:
        """Filter the whole catalogue, not just the page currently loaded."""
        keep = self.selected_id()
        self.query = query
        if not self._catalog_ready:
            self._apply(query, keep)
            return
        doc = live.compose_history_doc(
            self._catalog_live, self._catalog_past, self._catalog_now,
            source=self._catalog_source, page=0,
            page_size=self.history_page_size, fill=True, query=query,
        )
        self._apply_doc(doc, keep)

    def cancel_filter(self) -> None:
        self.editing_filter = False
        self.set_query(self.filter_before)

    def clear_history(self) -> None:
        self.history.clear()

    def older_page(self) -> bool:
        """Load the next page of past conversations (older)."""
        if not self.history_has_older:
            return False
        self.history_page += 1
        self.cursor = 0
        return True

    def newer_page(self) -> bool:
        """Go back to the previous page (newer conversations)."""
        if self.history_page <= 0 or not self.history_has_newer:
            return False
        self.history_page -= 1
        self.cursor = 0
        return True

    def preview(self, view: dict | None, width: int, color: bool,
                max_lines: int) -> list[str]:
        item_id = _view_id(view)
        if not item_id:
            return []
        key = (item_id, width)
        if key not in self.preview_cache:
            self.preview_cache[key] = render_live_preview(
                view, width, color=color, max_lines=24
            )
        return self.preview_cache[key][:max_lines]

    def document(self, conn, cfg, item_id: str, kind: str) -> str:
        cache_key = ("live", item_id)
        if cache_key in self.detail_cache:
            return self.detail_cache[cache_key]
        try:
            session = db.resolve_session(conn, item_id)
            if session is not None:
                text = live.render_session_show(conn, cfg, session)
            else:
                view = next(
                    (row for row in self.all_views
                     if _view_id(row) == item_id),
                    None,
                )
                if view is not None and _value(view, "inactive", False):
                    text = live.render_past_session_show(view)
                else:
                    text = f"no such session: {item_id}"
        except Exception as exc:
            text = f"session render failed: {exc}"
            self.message = f"render failed: {exc}"
        self.detail_cache[cache_key] = text
        return text

    def copy_selected(self) -> bool:
        view = self.selected_view()
        if view is None:
            self.message = "nothing to copy"
            return False
        key = _view_id(view)
        parts = [
            f"session: {key}",
            f"title: {_value(view, 'title', '') or '-'}",
            f"what: {_value(view, 'what', '') or '-'}",
            f"story: {_value(view, 'story', '') or '-'}",
            f"close: {_value(view, 'close_text', '') or 'unknown'}",
            f"next: {_value(view, 'next_action', '') or '-'}",
        ]
        try:
            ok, message = inbox.copy_text("\n".join(parts))
        except Exception as exc:
            self.message = f"copy failed: {exc}"
            return False
        self.message = message if ok else f"copy failed: {message}"
        return ok


# ---------------------------------------------------------------------------
# terminal handling
# ---------------------------------------------------------------------------

def is_interactive() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def color_enabled(cfg) -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    if not bool(getattr(cfg, "color", True)):
        return False
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def terminal_size() -> tuple[int, int]:
    try:
        size = shutil.get_terminal_size((100, 30))
    except (OSError, ValueError):
        return 100, 30
    return max(1, size.columns), max(1, size.lines)


class Terminal:
    """Raw mode + alternate screen, restored on every exit path."""

    def __init__(self) -> None:
        self.infd: int | None = None
        self.saved: list | None = None
        self.active = False

    def enter(self) -> None:
        if not is_interactive():
            raise TTYError(TTY_MESSAGE)
        try:
            self.infd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.infd)
            tty.setraw(self.infd)
        except (OSError, ValueError, termios.error) as exc:
            raise TTYError(f"cannot put the terminal in raw mode: {exc}") from None
        self.active = True
        self.write(ALT_ON + CURSOR_HIDE + WRAP_OFF + CLEAR)

    def write(self, text: str) -> None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except (OSError, ValueError):
            pass

    def leave(self) -> None:
        if not self.active:
            return
        self.active = False
        self.write(WRAP_ON + CURSOR_SHOW + ALT_OFF)
        if self.infd is not None and self.saved is not None:
            try:
                termios.tcsetattr(self.infd, termios.TCSADRAIN, self.saved)
            except (OSError, ValueError, termios.error):
                pass


# ---------------------------------------------------------------------------
# tmux jump (same navigation as sessions-ls, but the TUI stays open)
# ---------------------------------------------------------------------------

def tmux_parts(target: str) -> tuple[str, str]:
    """Split ``session:window.index`` into ``(session, window)``.

    tmux forbids ``:`` and ``.`` in session names, so the split is safe. A
    missing/odd target yields empty strings and the caller skips that step.
    """
    target = (target or "").strip()
    if not target:
        return "", ""
    if ":" in target:
        session, rest = target.rsplit(":", 1)
    else:
        session, rest = target, ""
    window = rest.split(".", 1)[0]
    return session, window


def view_pane(view: dict) -> str:
    """The tmux pane id for a live row/session, flat or nested from sl JSON."""
    pane = str(_value(view, "tmux_pane", "") or "").strip()
    if pane:
        return pane
    tmux = _value(view, "tmux", {}) or {}
    return str(_value(tmux, "pane", "") or "").strip()


def inside_tmux(env: dict | None = None) -> bool:
    """True when the TUI itself is running inside a tmux client."""
    environ = os.environ if env is None else env
    return bool(environ.get("TMUX"))


def jump_commands(view: dict, env: dict | None = None) -> list[list[str]]:
    """The tmux command list ``sessions-ls`` uses for this session.

    Inside tmux: ``switch-client`` + ``select-window`` + ``select-pane``.
    Outside tmux: ``attach-session``. Returns ``[]`` when there is no pane.
    """
    pane = view_pane(view)
    target = str(_value(view, "tmux_target", "") or "").strip()
    if not target:
        tmux = _value(view, "tmux", {}) or {}
        target = str(_value(tmux, "target", "") or "").strip()
    if not pane:
        return []
    session, window = tmux_parts(target)
    if inside_tmux(env):
        commands = [["tmux", "switch-client", "-t", pane]]
        if session and window:
            commands.append(
                ["tmux", "select-window", "-t", f"{session}:{window}"]
            )
        commands.append(["tmux", "select-pane", "-t", pane])
        return commands
    if not session:
        return []
    return [["tmux", "attach-session", "-t", session]]


def perform_jump(view: dict, run=None) -> bool:
    """Run the tmux jump for *view*, returning whether it succeeded.

    Inside tmux this only switches the client, so it is safe to run while the
    TUI keeps the alternate screen. Outside tmux it attaches a client and owns
    the terminal until detach; the caller restores the screen afterwards.
    """
    commands = jump_commands(view)
    if not commands:
        return False
    run = run or subprocess.run
    try:
        for command in commands:
            run(command)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def session_open_command(view: dict, cfg=None) -> list[str]:
    """The agent command that reopens one past session in its own TUI."""
    kind = str(_value(view, "kind", "") or "").strip().lower()
    session_id = str(_value(view, "session_id", "") or "").strip()
    if not kind or not session_id:
        return []
    if kind == "opencode":
        binary = str(
            getattr(cfg, "opencode_bin", "") or "opencode"
        ).strip() or "opencode"
        return [binary, "--session", session_id]
    if kind == "claude":
        return ["claude", "--resume", session_id]
    if kind == "pi":
        binary = str(getattr(cfg, "pi_bin", "") or "pi").strip() or "pi"
        target = str(
            _value(view, "transcript_path", "") or session_id
        ).strip()
        return [binary, "--session", target]
    return []


def perform_open(view: dict, cfg=None, exec_fn=None, chdir_fn=None) -> bool:
    """Replace PASE with the agent, reopening *view*'s session.

    On success this never returns: the process is replaced, so the TUI is gone
    and the agent owns the terminal. ``False`` means the command could not be
    started and the caller must restore the screen.
    """
    command = session_open_command(view, cfg)
    if not command:
        return False
    exec_fn = exec_fn or os.execvp
    chdir_fn = chdir_fn or os.chdir
    cwd = str(_value(view, "cwd", "") or "").strip()
    try:
        if cwd and os.path.isdir(cwd):
            chdir_fn(cwd)
        exec_fn(command[0], command)
    except OSError:
        return False
    return True


CLOSE_CONFIRM_SECONDS = 5.0


def own_pane(env: dict | None = None) -> str:
    """The tmux pane hosting PASE, so it can refuse to close itself."""
    environ = os.environ if env is None else env
    return str(environ.get("TMUX_PANE") or "").strip()


def close_commands(view: dict, env: dict | None = None) -> list[list[str]]:
    """The tmux command that closes the pane behind *view*, if any."""
    pane = view_pane(view)
    if not pane or pane == own_pane(env):
        return []
    return [["tmux", "kill-pane", "-t", pane]]


def perform_close(view: dict, run=None) -> bool:
    """Kill the tmux pane behind *view*. Returns whether it was attempted."""
    commands = close_commands(view)
    if not commands:
        return False
    run = run or _run_quiet
    try:
        for command in commands:
            run(command)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _run_quiet(command: list[str]) -> None:
    subprocess.run(
        command, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


# ---------------------------------------------------------------------------
# application
# ---------------------------------------------------------------------------

HELP_HINTS = ("  esc/⏎ close   q quit",)

HELP_LINES = (
    "pase · keys",
    "",
    "  Tab / v        switch live <-> returns",
    "  ↑ ↓ / j k      move the cursor",
    "  g / G          first / last item",
    "  1-9, 0         jump to the first ten visible rows",
    "  /              filter all live + past pages (ANDed, accents ignored)",
    "  PgUp / PgDn    live: previous / next page of 20 past sessions",
    "  [ / ]          same as PgUp / PgDn (Ctrl-B / Ctrl-F work too)",
    "  Enter          live: jump to the tmux pane (PASE stays open)",
    "                 past row (◇): reopen it and close PASE",
    "                 returns list: resume briefing",
    "  → / l          live/returns list: open the full detail",
    "  ← / h          detail/resume: back to the list",
    "                 live list: no-op · returns list: switch to live",
    "  Esc / ⌫        same as ← in detail/resume (Esc quits in the list)",
    "  r              live/history: re-summarize the selected session",
    "                 returns: open the full detail",
    "  D              live: close the selected tmux pane (D again confirms)",
    "  c              copy the continuation prompt (or the live expansion)",
    "  a              returns tab: toggle --all (legacy/analysis items)",
    "  R              refresh the live list + briefs / return view + git",
    "  S              run a deterministic sync (never the LLM)",
    "  ?              this help",
    "  q / Esc        quit",
    "",
    "Live glyphs (sl): ⠋ working   ○ awaiting   ? question   ! approval",
    "Past rows: ◇ inactive (not running in a pane) · [inactive] badge",
    "Returns glyphs: ● next action   ! blocked   ○ stale   ? legacy   ✓ done",
    "Live sessions without a summary are summarized in the background at start.",
    "Summaries use the conversation only (no tools, commands, files or git).",
    "Footer: sessions summarized [done/total] and LLM tokens used.",
    "Read-only: done / dismiss / snooze stay in the plain CLI.",
)


class PaseTui:
    def __init__(self, conn, cfg, state: TuiState | None = None,
                 tick: float = 0.25, analyzer=None, jump_fn=None,
                 auto_analyze: bool | None = None, summarizer=None,
                 close_fn=None, open_fn=None) -> None:
        self.conn = conn
        self.cfg = cfg
        # `state` stays the checkpoint return view for compatibility; the live
        # expanded list is its own state and is the default tab.
        self.state = state or TuiState()
        self.live = LiveState()
        self.tab = "live"
        self.terminal = Terminal()
        self.color = color_enabled(cfg)
        self.running = True
        self.resized = False
        self.tick = tick
        self.analyzer = analyzer
        self.summarizer = summarizer or analyzer
        self.jump_fn = jump_fn or perform_jump
        self.close_fn = close_fn or perform_close
        self.open_fn = open_fn or (lambda view: perform_open(view, cfg))
        self.auto_analyze = auto_analyze
        self.worker: live.SummaryWorker | None = None
        self.pending_close: tuple[str, float] | None = None
        self._worker_snapshot: dict | None = None
        self._worker_written = 0
        self._last_live_refresh = 0.0
        self._handlers: dict[int, object] = {}

    def active_state(self) -> TuiState:
        return self.live if self.tab == "live" else self.state

    def _set_message(self, text: str) -> None:
        # Keep both states in sync so existing status handling (and tests that
        # inspect app.state.message) keeps working regardless of the tab.
        self.live.message = text
        self.state.message = text

    # -- background analysis ------------------------------------------
    def start_auto_analysis(self):
        """Start the pending-brief worker once the first frame is drawn."""
        enabled = (self.auto_analyze
                   if self.auto_analyze is not None
                   else bool(getattr(self.cfg, "live_auto_analyze", True)))
        if not enabled or getattr(self.cfg, "no_llm", False):
            return None
        if self.worker is not None or self.conn is None:
            return None
        try:
            if not live.pending_summaries(self.conn, self.cfg):
                return None
        except Exception:
            # A broken query must never stop the TUI from opening.
            return None
        worker = live.SummaryWorker(
            self.cfg, summarizer=self.summarizer,
            progress=self._on_summary_progress,
        )
        self.worker = worker
        self._worker_snapshot = worker.snapshot()
        self._worker_written = 0
        worker.start()
        return worker

    def _on_summary_progress(self, done: int, total: int, key: str,
                             written: bool = False, session=None) -> None:
        # Called from the worker thread: do not touch the terminal here.
        pass

    # Backwards-compatible name for tests/plugins that wired the old worker.
    _on_analysis_progress = _on_summary_progress

    def _poll_worker(self) -> bool:
        """Refresh/draw when the worker advances. Runs on the main thread."""
        worker = self.worker
        if worker is None:
            return False
        snap = worker.snapshot()
        changed = snap != self._worker_snapshot
        self._worker_snapshot = snap
        refreshed = False

        if snap["written"] > self._worker_written:
            self._worker_written = snap["written"]
            # A brief landed: rebuild the live rows (badges/next change).
            self.live.clear_cache()
            self.live.refresh(self.conn, self.cfg)
            refreshed = True
            changed = True

        if snap["state"] in ("done", "error", "locked"):
            if snap["state"] == "done":
                self._set_message(
                    f"summarized {snap['done']}/{snap['total']} session"
                    f"{'' if snap['total'] == 1 else 's'}"
                )
            elif snap["state"] == "locked":
                self._set_message(
                    "summaries skipped: another summarizer is running"
                )
            else:
                self._set_message(f"summaries stopped: {snap['error']}")
            self.worker = None
            if not refreshed:
                self._live_refresh_after_worker()
            changed = True
        return changed

    def _live_refresh_after_worker(self) -> None:
        try:
            self.live.clear_cache()
            self.live.refresh(self.conn, self.cfg)
        except Exception:
            pass

    def _stop_worker(self) -> None:
        if self.worker is not None:
            self.worker.stop()

    def analysis_note(self) -> str:
        if self.worker is None:
            return ""
        return self.worker.short_status()

    def tick_live(self) -> bool:
        """Refresh the live list on a timer, like the ``sessions-ls`` picker.

        Summaries are never regenerated here: this only re-reads discovery so
        status, name and age move while the list sits open. The one-second
        redraw also keeps the header clock live, exactly like ``sl``. Git info
        is reused for a few seconds (``LiveState.git_ttl``); ``R`` clears it.
        """
        if self.conn is None:
            return False
        now = time.monotonic()
        if now - self._last_live_refresh < LIVE_REFRESH_SECONDS:
            return False
        self._last_live_refresh = now
        if not self.live.refresh(self.conn, self.cfg):
            return True
        if self.live.message.startswith("live refresh failed"):
            self._set_message("")
        return True

    # -- tmux jump -----------------------------------------------------
    def _jump_view(self) -> dict | None:
        """The row/view holding the pane to jump to, if any."""
        view = self.active_state().selected_view()
        if view is None:
            return None
        if self.tab == "live":
            return view
        sessions = _value(view, "sessions", []) or []
        for session in sessions:
            if _value(session, "detached", False):
                continue
            if view_pane(session):
                return session
        return sessions[0] if sessions else None

    def jump_selected(self) -> bool:
        view = self._jump_view()
        selected = self.active_state().selected_view()
        candidate_key = (
            _value(view, "key", "") if view is not None else ""
        )
        key = str(candidate_key or _view_id(selected) or "session")
        if view is None or not view_pane(view):
            self._set_message(f"no tmux pane for {key} (detached?)")
            return False
        self._jump(dict(view))
        return True

    def _jump(self, view: dict) -> None:
        """Go to *view*'s pane without quitting PASE.

        Inside tmux ``switch-client`` leaves this terminal untouched, so the
        TUI simply keeps running in its own pane and is still there when the
        user switches back. Outside tmux ``attach-session`` takes over the
        terminal until detach: step out of the alternate screen for it and
        restore the TUI afterwards.
        """
        inside = inside_tmux()
        if not inside:
            self.terminal.leave()
        try:
            ok = self.jump_fn(view)
        finally:
            if not inside:
                try:
                    self.terminal.enter()
                except TTYError:
                    self.running = False
        if not ok:
            self._set_message("tmux jump failed")

    # -- opening a past session ----------------------------------------
    def open_or_jump_selected(self) -> bool:
        """Enter on a live row: jump. Enter on a past row: reopen and quit."""
        view = self.live.selected_view()
        if view is None:
            self._set_message("nothing selected")
            return False
        if _value(view, "inactive", False):
            return self.open_selected()
        return self.jump_selected()

    def open_selected(self) -> bool:
        """Reopen the selected past session, replacing PASE with its agent."""
        if self.tab != "live":
            self._set_message("opening a past session is available on the live tab")
            return False
        view = self.live.selected_view()
        if view is None:
            self._set_message("nothing selected")
            return False
        key = str(_value(view, "key", "") or _view_id(view) or "session")
        if not session_open_command(view, self.cfg):
            self._set_message(f"no reopen command for {key}")
            return False
        self._set_message(f"opening {key}…")
        self.draw()
        self.running = False
        return self._open(view)

    def _open(self, view: dict) -> bool:
        """Step out of the alternate screen and exec the agent."""
        self.terminal.leave()
        key = str(_value(view, "key", "") or _view_id(view) or "session")
        previous_cwd = None
        try:
            previous_cwd = os.getcwd()
        except OSError:
            pass
        try:
            ok = self.open_fn(view)
        except Exception as exc:
            self._set_message(f"could not open {key}: {exc}")
            ok = False
        if not ok:
            if previous_cwd is not None:
                try:
                    os.chdir(previous_cwd)
                except OSError:
                    pass
            try:
                self.terminal.enter()
            except TTYError:
                self.running = False
                return False
            self.running = True
            self._set_message(f"could not open {key}")
            return False
        return True

    # -- closing a session ---------------------------------------------
    def close_selected(self) -> bool:
        """Close the selected live session's tmux pane, with a D/D confirm."""
        if self.tab != "live":
            self._set_message("close is available on the live tab")
            return False
        view = self.live.selected_view()
        key = str(_value(view, "key", "") or _view_id(view) or "session")
        pane = view_pane(view) if view is not None else ""
        if not pane:
            self._set_message(f"no tmux pane for {key} (already closed?)")
            return False
        if pane == own_pane():
            self._set_message("refusing to close the PASE pane")
            return False

        now = time.monotonic()
        pending = self.pending_close
        if (pending is not None and pending[0] == key
                and now - pending[1] <= CLOSE_CONFIRM_SECONDS):
            self.pending_close = None
            if not self.close_fn(view):
                self._set_message(f"could not close {key}")
                return False
            failed = False
            if self.conn is not None:
                failed = not self.live.refresh(self.conn, self.cfg)
            self._set_message(
                f"closed {key}" + (" (refresh failed)" if failed else "")
            )
            return True
        self.pending_close = (key, now)
        self._set_message(f"close {key}? press D again to confirm")
        return True

    # -- lifecycle -----------------------------------------------------
    def run(self) -> int:
        self.terminal.enter()
        try:
            self._install_signals()
            if self.conn is not None:
                # The live list comes from sessions-ls, but detail/briefs need
                # the session rows and events. Ingest once on entry so a pane
                # discovered just now is not "no such session" in detail.
                try:
                    sync.run(self.cfg, analyze=False, log=lambda *_: None)
                except sync.LockHeld:
                    pass
                except Exception:
                    pass
            self.refresh_all(clear_cache=True, announce=False)
            self.draw()
            self.start_auto_analysis()
            while self.running:
                keys = read_keys(self.terminal.infd, self.tick)
                if not keys:
                    changed = self._poll_worker()
                    if self.tick_live():
                        changed = True
                    if self.resized:
                        self.resized = False
                        changed = True
                    if changed:
                        self.draw()
                    continue
                for key in keys:
                    self.handle(key)
                    if not self.running:
                        break
                if self.running:
                    self.draw()
        finally:
            self._restore_signals()
            self._stop_worker()
            self.terminal.leave()
        return 0

    def _install_signals(self) -> None:
        def stop(signum, frame):
            self.running = False

        def resize(signum, frame):
            self.resized = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, stop)
            except (ValueError, OSError):
                pass
        winch = getattr(signal, "SIGWINCH", None)
        if winch is not None:
            try:
                self._handlers[winch] = signal.getsignal(winch)
                signal.signal(winch, resize)
            except (ValueError, OSError):
                pass

    def _restore_signals(self) -> None:
        for sig, handler in self._handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        self._handlers.clear()

    # -- key handling --------------------------------------------------
    def handle(self, key: str) -> None:
        try:
            self._handle(key)
        except Exception as exc:  # never let one key kill the screen
            self._set_message(f"{type(exc).__name__}: {exc}")

    def toggle_tab(self) -> None:
        self.tab = "returns" if self.tab == "live" else "live"
        for state in (self.live, self.state):
            state.mode = "list"
            state.scroll = 0
        self._set_message("")

    def _handle(self, key: str) -> None:
        state = self.active_state()
        if state.mode == "help":
            if key in ("esc", "enter", "?"):
                state.mode = "list"
            elif key in ("q", "quit"):
                self.running = False
            return
        if not state.editing_filter and key in ("tab", "v"):
            self.toggle_tab()
            return
        if state.mode == "detail":
            self._handle_document(key, pause_key=None)
            return
        if state.mode == "resume":
            self._handle_document(key, pause_key="r", alternate="detail")
            return

        if state.editing_filter:
            self._handle_filter(key)
            return

        if key in ("q", "esc", "quit"):
            self.running = False
            return
        if key == "?":
            state.mode = "help"
            return
        if key == "/":
            state.start_filter()
            return
        if key in ("up", "k"):
            state.move(-1)
        elif key in ("down", "j"):
            state.move(1)
        elif key in ("home", "g"):
            state.top()
        elif key == "end" or key == "G":
            state.bottom()
        elif key == "pgup":
            if self.tab == "live":
                self._history_page(-1)
            else:
                state.move(-10)
        elif key == "pgdown":
            if self.tab == "live":
                self._history_page(1)
            else:
                state.move(10)
        elif key == "[" and self.tab == "live":
            self._history_page(-1)
        elif key == "]" and self.tab == "live":
            self._history_page(1)
        elif len(key) == 1 and key.isdigit():
            state.jump(9 if key == "0" else int(key) - 1)
        elif key in ("right", "l"):
            state.open_detail(self.conn, self.cfg)
        elif key in ("left", "h"):
            if self.tab == "returns":
                self.toggle_tab()
            # On the live tab there is nothing to the left: no-op.
        elif key == "enter":
            if self.tab == "live":
                self.open_or_jump_selected()
            else:
                state.open_resume(self.conn, self.cfg)
        elif key == "r":
            if self.tab == "live":
                self.summarize_selected()
            else:
                state.open_detail(self.conn, self.cfg)
        elif key == "D":
            self.close_selected()
        elif key == "c":
            state.copy_selected()
        elif key == "a":
            if self.tab == "returns":
                state.toggle_all()
                self.refresh(clear_cache=True)
        elif key == "R":
            self.refresh_all(clear_cache=True)
        elif key == "S":
            self.sync_now()

    def _history_page(self, delta: int) -> bool:
        """Move one page of past sessions back (-1) or forward (1)."""
        moved = (
            self.live.newer_page() if delta < 0 else self.live.older_page()
        )
        if not moved:
            if delta > 0:
                self._set_message("no older sessions")
            else:
                self._set_message("already at the newest sessions")
            return False
        self.live.clear_cache()
        ok = self.live.refresh(self.conn, self.cfg)
        self._last_live_refresh = time.monotonic()
        if not ok:
            return False
        self._set_message(
            f"history page {self.live.history_page + 1}/"
            f"{self.live.history_pages}"
        )
        return True

    def _handle_filter(self, key: str) -> None:
        state = self.active_state()
        if key == "esc":
            state.cancel_filter()
        elif key == "enter":
            state.accept_filter()
        elif key == "backspace":
            state.set_query(state.query[:-1])
        elif key == "clear":
            state.clear_filter()
        elif key in ("up", "down"):
            state.move(-1 if key == "up" else 1)
        elif key == "pgup":
            state.move(-10)
        elif key == "pgdown":
            state.move(10)
        elif key == "quit":
            self.running = False
        elif len(key) == 1 and key >= " ":
            state.set_query(state.query + key)

    def _handle_document(self, key: str, pause_key: str | None,
                         alternate: str | None = None) -> None:
        state = self.active_state()
        if key in ("q", "quit"):
            self.running = False
        elif key in ("esc", "backspace", "left", "h"):
            state.back_to_list()
        elif key == "enter":
            if self.tab == "live":
                self.open_or_jump_selected()
            else:
                self.jump_selected()
        elif key == "D":
            self.close_selected()
        elif key == "right":
            pass  # already at the deepest view
        elif key in ("up", "k"):
            self.scroll_by(-1)
        elif key in ("down", "j"):
            self.scroll_by(1)
        elif key in ("home", "g"):
            state.scroll = 0
        elif key == "end" or key == "G":
            state.scroll = self.max_scroll()
        elif key == "pgup":
            self.scroll_by(-self.page())
        elif key == "pgdown":
            self.scroll_by(self.page())
        elif key == "c":
            state.copy_selected()
        elif key == "R":
            if self.tab == "live":
                self.refresh_all(clear_cache=True)
            else:
                self.refresh(clear_cache=True)
        elif key == "r" and self.tab == "live" and pause_key is None:
            # Re-summarize from the live detail, keeping the detail open.
            self.summarize_selected()
        elif pause_key is not None and key == pause_key:
            if alternate == "detail":
                state.open_detail(self.conn, self.cfg)
            else:
                state.open_resume(self.conn, self.cfg)

    # -- actions -------------------------------------------------------
    def _refresh_state(self, state: TuiState) -> bool:
        before_id = state.selected_id()
        mode = state.mode
        if not state.refresh(self.conn, self.cfg):
            return False
        if state.selected_id() != before_id or state.selected_view() is None:
            if mode in ("detail", "resume"):
                state.back_to_list()
                return True
        if mode in ("detail", "resume") and state.selected_id():
            state.document(
                self.conn, self.cfg, state.selected_id(),
                "detail" if mode == "detail" else "resume",
            )
        return True

    def refresh(self, clear_cache: bool = True) -> None:
        """Refresh the checkpoint return view (kept for compatibility)."""
        if clear_cache:
            self.state.clear_cache()
        if self._refresh_state(self.state):
            self._set_message("refreshed")

    def refresh_all(self, clear_cache: bool = True,
                    announce: bool = True) -> None:
        """Re-read the live list (fresh sessions-ls), briefs and returns."""
        if clear_cache:
            self.live.clear_cache()
            self.live.git_cache.clear()
            self.live.clear_history()
            self.state.clear_cache()
        ok_live = self._refresh_state(self.live)
        ok_returns = self._refresh_state(self.state)
        if ok_live:
            self._last_live_refresh = time.monotonic()
        if announce:
            self._set_message("refreshed" if ok_live and ok_returns
                              else "refresh failed")

    def summarize_selected(self) -> bool:
        """Re-summarize the selected live or past session and refresh its row."""
        view = self.live.selected_view()
        if view is None:
            self._set_message("nothing selected")
            return False
        key = _view_id(view)
        inactive = _value(view, "inactive", False)
        if inactive:
            if self.conn is None:
                self._set_message(f"no state DB for {key}")
                return False
            self._set_message(f"reading {key}…")
            self.draw()
            try:
                session = live.ensure_past_session(self.conn, self.cfg, view)
            except Exception as exc:
                self._set_message(f"{key}: could not read transcript: {exc}")
                return False
            if session is None:
                self._set_message(f"no transcript handle for {key}")
                return False
        else:
            session = (
                db.resolve_session(self.conn, key)
                if self.conn is not None else None
            )
            if session is None:
                self._set_message(f"no such session: {key}")
                return False
        self._set_message(f"summarizing {key}…")
        self.draw()
        try:
            analysis.preflight(self.cfg)
            summary = summaries.summarize_session(
                self.conn, self.cfg, session
            )
            live.cache_summary(self.conn, session, summary)
        except (analysis.LLMUnavailable, analysis.LLMInvalid) as exc:
            self._set_message(f"{key}: {exc}")
            return False
        except Exception as exc:
            self._set_message(f"{key}: summary failed: {exc}")
            return False
        self.live.clear_cache()
        self.state.clear_cache()
        self.live.refresh(self.conn, self.cfg)
        self._set_message(f"summarized {key} · summary cached")
        return True

    # Kept for callers/tests written against the brief-era name.
    def analyze_selected(self) -> bool:
        return self.summarize_selected()

    def sync_now(self) -> None:
        self._set_message("syncing…")
        self.draw()
        try:
            report = sync.run(self.cfg, analyze=False, log=lambda *_: None)
        except sync.LockHeld as exc:
            self._set_message(f"sync skipped: {exc}")
            return
        except Exception as exc:
            self._set_message(f"sync failed: {exc}")
            return
        self.refresh_all(clear_cache=True, announce=False)
        if report.get("discovery_failed"):
            errors = report.get("errors") or ["discovery failed"]
            self._set_message(f"sync: {errors[0]}")
            return
        self._set_message(
            f"sync: {report.get('discovered', 0)} live, "
            f"{report.get('new', 0)} new, "
            f"{report.get('events', 0)} events, "
            f"{report.get('new_items', 0)} items"
        )

    # -- scrolling -----------------------------------------------------
    def page(self) -> int:
        return max(1, self.body_height() - 1)

    def document_lines(self) -> list[str]:
        state = self.active_state()
        text = state.current_document(self.conn, self.cfg)
        width, _ = terminal_size()
        lines = wrap_text(text, max(1, width - 1))
        if self.color and self.tab == "live" and state.mode == "detail":
            lines = live.colour_session_document(
                "\n".join(lines), True
            ).splitlines()
        elif (self.color and self.tab == "returns"
                and state.mode in ("detail", "resume")):
            view = state.selected_view() or {}
            lines = colour_return_document(
                lines, True, _next_from_checkpoint(view)
            )
        return lines

    def max_scroll(self) -> int:
        return max(0, len(self.document_lines()) - self.body_height())

    def scroll_by(self, delta: int) -> None:
        state = self.active_state()
        state.scroll = max(0, min(self.max_scroll(), state.scroll + delta))

    # -- drawing -------------------------------------------------------
    def status_visible(self) -> bool:
        state = self.active_state()
        return bool(state.message and not state.editing_filter)

    def body_height(self) -> int:
        _, height = terminal_size()
        extra = 1 if self.status_visible() else 0
        return max(1, height - 4 - extra)

    def draw(self) -> None:
        width, height = terminal_size()
        budget = max(1, width - 1)
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            lines = self._too_small(width, height)
        else:
            lines = [self._header(budget), self._rule(budget)]
            body_h = self.body_height()
            body = self._body(budget, body_h)
            body = body[:body_h]
            body += [""] * max(0, body_h - len(body))
            lines += body
            if self.status_visible():
                lines.append(self._status(budget))
            lines.append(self._rule(budget))
            lines.append(self._footer(budget))
        lines = lines[:max(1, height)]

        rendered: list[str] = []
        for line in lines:
            visible = strip_ansi(line)
            if cell_width(visible) > budget:
                line = truncate(visible, budget)
                visible = line
            rendered.append(
                line + " " * max(0, budget - cell_width(visible)) + CLEAR_LINE_END
            )
        self.terminal.write(HOME + "\r\n".join(rendered) + CLEAR_BELOW)

    def _paint(self, text: str, code: str) -> str:
        return f"{code}{text}{RESET}" if self.color else text

    def _header(self, budget: int) -> str:
        if self.tab == "live":
            state = self.live
            count = len(state.views)
            active = sum(
                1 for view in state.views
                if not _value(view, "inactive", False)
            )
            past = count - active
            working = sum(
                1 for view in state.views
                if _value(view, "status", "") == "working"
            )
            awaiting = sum(
                1 for view in state.views
                if _value(view, "status", "") in ("awaiting", "question", "approval")
            )
            bits = ["live" if state.history_page == 0 else "history"]
            if state.query:
                matches = state.active_matches + state.history_matches
                available = state.active_total + state.history_total
                if available:
                    bits.append(f"{matches}/{available} sessions")
                else:
                    bits.append(f"{count}/{len(state.all_views)} sessions")
            elif state.history_page > 0:
                bits.append(f"{past} past")
            else:
                bits.append(f"{active} live")
                if past:
                    bits.append(f"{past} past")
            if state.history_total:
                bits.append(
                    f"p{state.history_page + 1}/{state.history_pages}"
                )
            if working:
                bits.append(f"{working} working")
            if awaiting:
                bits.append(f"{awaiting} awaiting")
        else:
            state = self.state
            count = len(state.views)
            dirty = sum(1 for view in state.views if _value(view, "dirty", False))
            blocked = sum(1 for view in state.views if _value(view, "blocked", False))
            bits = ["returns"]
            bits.append(f"{count} item" + ("" if count == 1 else "s"))
            if dirty:
                bits.append(f"{dirty} dirty")
            if blocked:
                bits.append(f"{blocked} blocked")
            if state.show_all:
                bits.append("all")
            if state.query:
                bits.append(f"/{state.query}")
        summary = "  ·  ".join(bits)
        clock = f"updated {time.strftime('%H:%M:%S')}"
        title = self._paint("pase", BOLD)
        left_plain = f"  pase   {summary}"
        left = f"  {title}   {summary}"
        if cell_width(left_plain) + cell_width(clock) + 2 > budget:
            return truncate(left_plain, budget)
        gap = max(1, budget - cell_width(left_plain) - cell_width(clock) - 1)
        return left + " " * gap + self._paint(clock, DIM)

    def _rule(self, budget: int) -> str:
        return self._paint("─" * budget, DIM)

    def _status(self, budget: int) -> str:
        return truncate(f"pase: {self.active_state().message}", budget)

    def _footer(self, budget: int) -> str:
        state = self.active_state()
        if state.editing_filter:
            cursor = "▏"
            label = "  /" + truncate_left(
                state.query, max(1, budget - 3)
            ) + cursor
            hint = "  ⏎ apply  esc cancel  ⌫ erase  ^U clear"
            if cell_width(label) + cell_width(hint) <= budget:
                return label + hint
            return truncate(label, budget)
        if state.mode == "help":
            line = next((hint for hint in HELP_HINTS
                         if cell_width(hint) <= budget), HELP_HINTS[-1])
            return truncate(line, budget)
        notes = self._footer_notes()
        for suffix in ("? shortcuts", "? keys", "?"):
            room = budget - cell_width(suffix) - 2
            if room < 1:
                continue
            note = next((item for item in notes if cell_width(item) <= room), "")
            if note:
                gap = max(1, budget - cell_width(note) - cell_width(suffix) - 1)
                return note + " " * gap + self._paint(suffix, DIM)
        if notes:
            return truncate(notes[-1], budget)
        return self._paint("  ?", DIM)

    def _summary_snapshot(self) -> dict | None:
        if self.worker is None:
            return None
        try:
            return self.worker.snapshot()
        except Exception:
            return None

    def summary_counts(self) -> tuple[int, int]:
        """(summarized, eligible) live sessions, excluding blocked prompts."""
        total = done = 0
        for view in self.live.all_views:
            if _value(view, "inactive", False):
                continue
            if str(_value(view, "status", "")) in ("question", "approval"):
                continue
            total += 1
            if "[unsummarized]" not in view_badges(view):
                done += 1
        return done, total

    def _footer_notes(self) -> list[str]:
        """Footer variants, richest first: counts, tokens, current analysis."""
        usage = analysis.USAGE.snapshot()
        token = format_tokens(usage["total"], usage.get("estimated", False))
        detail = token
        if usage.get("calls"):
            detail = (
                f"{token} ({format_tokens(usage['input'])} in · "
                f"{format_tokens(usage['output'])} out)"
            )
        bits = []
        if self.tab == "live":
            done, total = self.summary_counts()
            if total:
                bits.append(f"[{done}/{total}]")
        core = " · ".join(bits + [token])
        rich = " · ".join(bits + [detail])

        snap = self._summary_snapshot() or {}
        current = " · ".join(
            str(snap.get(key) or "").strip()
            for key in ("current_project", "current_title")
            if str(snap.get(key) or "").strip()
        )
        running = snap.get("state") == "running"
        notes = []
        if running and current:
            notes.append(f"  {rich} · analyzing {current}")
        notes.append(f"  {core}")
        if running and current:
            notes.append(f"  analyzing {current} · {token}")
        notes.append(f"  {token}")
        return notes

    def _body(self, budget: int, body_h: int) -> list[str]:
        state = self.active_state()
        if state.mode == "help":
            return [truncate(line, budget) for line in HELP_LINES]
        if state.mode in ("detail", "resume"):
            return self._document_body(budget, body_h)
        return self._list_body(budget, body_h)

    def _list_body(self, budget: int, body_h: int) -> list[str]:
        state = self.active_state()
        if not state.views:
            if state.query:
                return [
                    "",
                    truncate(f"  no matches for /{state.query}", budget),
                    "",
                    truncate("  esc clears the filter · q quits", budget),
                ]
            if self.tab == "live":
                return [
                    "",
                    truncate("  No live sessions right now.", budget),
                    "",
                    truncate(
                        "  start an agent · S syncs · Tab shows returns · q quits",
                        budget,
                    ),
                ]
            return [
                "",
                truncate("  " + inbox.RETURN_EMPTY, budget),
                "",
                truncate(
                    "  `pase checkpoint '<next action>'` · a toggles --all · "
                    "Tab shows live · S syncs · q quits",
                    budget,
                ),
            ]

        preview = state.selected_view() is not None and budget >= 60 and body_h >= 8
        if preview:
            list_h = min(len(state.views), max(2, (body_h - 1) // 2))
            preview_h = body_h - 1 - list_h
            if preview_h < 3:
                preview = False
        if not preview:
            list_h = body_h

        total = len(state.views)
        start = 0
        if total > list_h:
            start = max(0, min(state.cursor - list_h // 2, total - list_h))
        lines: list[str] = []
        render = render_live_row if self.tab == "live" else render_row
        for index in range(start, min(total, start + list_h)):
            view = state.views[index]
            try:
                lines.append(render(
                    view, budget, selected=index == state.cursor,
                    color=self.color, index=index,
                ))
            except Exception as exc:
                lines.append(truncate(f"  ! row error: {exc}", budget))
        lines += [""] * max(0, list_h - len(lines))
        if not preview:
            return lines

        lines.append(self._rule(budget))
        view = state.selected_view()
        preview_lines = state.preview(
            view, budget, self.color, max_lines=max(0, preview_h)
        )
        lines.extend(fit_line(line, budget) for line in preview_lines)
        lines += [""] * max(0, preview_h - len(preview_lines))
        return lines

    def _document_body(self, budget: int, body_h: int) -> list[str]:
        state = self.active_state()
        lines = self.document_lines()
        max_scroll = max(0, len(lines) - body_h)
        state.scroll = max(0, min(state.scroll, max_scroll))
        window = lines[state.scroll:state.scroll + body_h]
        return [fit_line(line, budget) for line in window]

    def _too_small(self, width: int, height: int) -> list[str]:
        budget = max(1, width - 1)
        return [
            "",
            truncate("  pase", budget),
            truncate("  terminal too small", budget),
            truncate(
                f"  need at least {MIN_WIDTH}x{MIN_HEIGHT}, have {width}x{height}",
                budget,
            ),
            "",
            truncate("  q quits", budget),
        ]


# ---------------------------------------------------------------------------
# entry point used by ``pase tui``
# ---------------------------------------------------------------------------

def run(cfg, conn=None) -> int:
    if not is_interactive():
        print(f"pase: {TTY_MESSAGE}", file=sys.stderr)
        return 2
    owned = False
    if conn is None:
        conn = db.open_db(cfg.db_path)
        owned = True
    try:
        return PaseTui(conn, cfg).run()
    except TTYError as exc:
        print(f"pase: {exc}", file=sys.stderr)
        return 2
    finally:
        if owned:
            conn.close()
