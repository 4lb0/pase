"""Read-only git ground truth for a session's working directory.

Only cheap metadata is collected: branch, short status and diffstat. Full diffs
never enter a prompt. ``GIT_OPTIONAL_LOCKS=0`` keeps git from refreshing the
index, so PASE does not write to the repository even indirectly.
"""

from __future__ import annotations

import json
import os
import re
import subprocess

TIMEOUT = 3
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


GIT_ENV_OVERRIDES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def _git(cwd: str, *args: str) -> str:
    env = dict(os.environ)
    # An inherited GIT_DIR/GIT_WORK_TREE would point every query at the wrong
    # repository (or at one PASE must not inspect).
    for key in GIT_ENV_OVERRIDES:
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return ANSI_RE.sub("", proc.stdout)


def collect(cwd: str | None) -> dict:
    """Return a JSON-friendly snapshot. Never raises."""
    base = {
        "available": False,
        "branch": "",
        "status_short": "",
        "diff_stat": "",
        "dirty": False,
        "upstream": "",
        "ahead": 0,
        "behind": 0,
        "reason": "",
    }
    if not cwd or not os.path.isdir(cwd):
        base["reason"] = "working directory not available"
        return base

    inside = _git(cwd, "rev-parse", "--is-inside-work-tree").strip()
    if inside != "true":
        base["reason"] = "not a git repository"
        return base

    branch = _git(cwd, "branch", "--show-current").strip()
    status = _git(cwd, "status", "--short", "--untracked-files=normal")
    diffstat = _git(cwd, "diff", "--stat")
    upstream = _git(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").strip()
    ahead = behind = 0
    if upstream:
        counts = _git(cwd, "rev-list", "--left-right", "--count", f"HEAD...{upstream}").split()
        if len(counts) == 2:
            try:
                ahead, behind = int(counts[0]), int(counts[1])
            except ValueError:
                ahead = behind = 0

    base.update({
        "available": True,
        "branch": branch,
        "status_short": _clip(status, 2000, 40),
        "diff_stat": _clip(diffstat, 1500, 20),
        "dirty": bool(status.strip()),
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
    })
    return base


def _clip(text: str, max_chars: int, max_lines: int) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
        truncated = True
    elif truncated:
        text += "\n…"
    return text


def for_prompt(info: dict, max_chars: int = 700) -> dict:
    """A context-limit-friendly subset of ``collect`` for the LLM prompt."""
    out = {
        "available": bool(info.get("available")),
        "branch": info.get("branch", ""),
        "dirty": bool(info.get("dirty")),
        "ahead": info.get("ahead", 0),
        "behind": info.get("behind", 0),
        "status_short": (info.get("status_short") or "")[:400],
        "diff_stat": (info.get("diff_stat") or "")[:220],
    }
    while len(json.dumps(out, ensure_ascii=False)) > max_chars and out["diff_stat"]:
        out["diff_stat"] = out["diff_stat"][:-40]
    return out


def summary_line(info: dict) -> str:
    if not info.get("available"):
        return "no git repo" + (
            f" ({info['reason']})" if info.get("reason") else ""
        )
    bits = [info.get("branch") or "(detached)"]
    if info.get("dirty"):
        count = len(info.get("status_short", "").splitlines())
        bits.append(f"{count} changed")
    if info.get("ahead"):
        bits.append(f"↑{info['ahead']}")
    if info.get("behind"):
        bits.append(f"↓{info['behind']}")
    return " ".join(bits)
