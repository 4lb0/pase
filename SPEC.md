# Tool Specification: AI Agent Work Continuity (Consolidated)

## Objective

Build a lightweight, local-first CLI that preserves work continuity across concurrent AI coding sessions (Claude Code, OpenCode). The tool answers one question: *what unfinished work needs my attention, and what was I trying to do?*

It is **not** a session monitor. `sessions-ls` already reports running/blocked/awaiting. The real failure modes this tool targets:

- Agents stop; I forget to return.
- I lose the *intent* behind a task.
- Multitasking causes me to silently abandon earlier sessions.
- Reconstructing context from a raw transcript is expensive.

## Core Principles

- **Local-first** — all data and analysis run on-device.
- **Lightweight** — no services, containers, ORMs, or heavy SDKs.
- **CLI-first** — terminal is the primary (and only) interface.
- **Passive by default** — never interrupt active work; never auto-execute.
- **Action-oriented** — surface unfinished work and next steps, not activity logs.
- **Session-agnostic** — a work item is the primary unit; sessions attach to it.
- **Incremental** — re-parse only new transcript data.
- **Persistent** — context survives closures, reboots, and days of inactivity.
- **Read-only** — never modify source transcripts, repos, or launch agents.

## Prerequisites & Known Risks

**`sessions-ls --json` contract.** This tool consumes `sessions-ls` as the sole source of session discovery and status. Before building, verify that `sessions-ls --json` exposes at minimum: `session_id`, `status`, `cwd`/project, `last_activity`, and a resolvable path (or identifier) to the underlying transcript. If it only reports tmux pane metadata, either (a) upstream `sessions-ls` to add these fields, or (b) accept a small, isolated heuristic layer that maps pane → transcript, kept strictly separate from the rest of the app. Do not silently reimplement `sessions-ls`'s matching logic inside the core application.

**Tech stack ceiling.** Python 3, standard library preferred. Permitted third-party deps: `sqlite3` (stdlib), `httpx` or `urllib` for the LLM HTTP call, `click` or `argparse` for the CLI. No Node, Docker, ORMs, agent frameworks, or vendor SDKs.

## 1. Session Discovery

- Primary source: `sessions-ls` (invoked as a subprocess, parsed from `--json`).
- The tool must identify: session id, status, project/cwd, timestamps, and any transcript handle the source exposes.
- All source-specific parsing is isolated behind a small adapter interface (`discover()`, `iter_new_events(cursor)`).

## 2. Transcript Ingestion

**Source-specific readers (isolated):**

- **Claude Code** — JSONL under `~/.claude/projects/`. Read incrementally by **byte offset per file**. On compaction or truncation (detected when file size shrinks or inode changes), reset the cursor and re-scan from zero, deduplicating by message id.
- **OpenCode** — SQLite. Read incrementally by **`message_id` / `updated_at` watermark** per session. Handle current schema (`session_v2` in `opencode.db`). Legacy schemas are out of MVP scope.

**Deterministic pre-processor (required before any LLM call):**
- Keep: user prompts, assistant natural-language text, compact tool summaries (`Edit: src/auth.py`, `Bash: pytest -q`, `Read: pkg/api.py`).
- Drop: full tool payloads, file contents, grep dumps, base64, ANSI, repeated boilerplate.
- Emit a bounded digest (target ≤ a few thousand tokens per analysis, configurable). Raw history is never sent to the model.

**Read-only guarantee:** source files and DBs are opened read-only; no writes, no migrations.

## 3. Work Tracking

A **work item** is the unit of continuity. One work item may own many sessions.

**Snapshot schema — collapsed to 5 fields** (small local models fill these reliably; more fields invite filler):

1. **Why & Goal** — motivation + objective, merged. Preserve original intent from the *first* user prompt.
2. **Done** — verified progress (corroborated by transcript + git, not the agent's claims).
3. **Decisions** — only non-obvious choices.
4. **Remaining** — what's unfinished or blocked.
5. **Next action** — one concrete step to resume.

**Metadata retained separately (not LLM-generated):** associated sessions, project/repo, last activity, status (`active | awaiting | snoozed | done | dismissed`), snooze-until, `[unclear]` flag on motivation.

Avoid project-management artifacts: no hierarchies, categories, estimates, or workflows.

## 4. Awaiting Analysis

Triggered when a tracked session transitions to `awaiting` (via sync). Steps:

1. Assemble the pruned digest of new events since last analysis, plus the current snapshot.
2. Gather **read-only git ground truth** in the session's `cwd`:
   - `git branch --show-current`
   - `git status --short`
   - `git diff --stat` (and `--stat` vs. upstream if cheap)
   - Skip gracefully if not a repo or git is unavailable.
3. Ask the local LLM to produce/update the 5-field snapshot and classify the item.

**Classification** (one of): `awaiting_validation`, `incomplete`, `needs_decision`, `exploratory`, `no_clear_next_step`, `likely_complete`.

**Rules:**
- Never trust the agent's final message. Compare against objective, transcript evidence, and git state.
- Never auto-mark `done`. Completion requires user action (`tool done`) or an explicit confirmation.
- If the session appears to belong to an existing work item, attach; otherwise propose a new item. Proposals are shown in the inbox for the user to confirm/reject/merge.

## 5. Persistent Return Inbox

A prioritized list of work items requiring attention. Prioritization weights (configurable, sensible defaults):

- Incomplete / needs_decision > awaiting_validation > exploratory > no_clear_next_step.
- Recently active > stale (but stale items resurface — see snooze).
- Repos with uncommitted or divergent state rank higher.

**Exclusions:** `done`, `dismissed`, and items currently inside their snooze window.

Each entry shows: id, Why & Goal (truncated), project, last activity, status badge (`[unanalyzed]` if the LLM was unavailable), and a one-line next action when known.

The inbox must never become "every session ever."

## 6. CLI

Tightened surface area (Python `argparse` or `click`):

```
tool                       # default: prioritized inbox
tool show <id>              # full snapshot + session refs + git status
tool resume <id>            # briefing + ready-to-paste continuation prompt
                            #   (also: exact `tmux switch-client -t <pane>` command,
                            #    and optional --copy to clipboard)
tool done <id>
tool dismiss <id>
tool snooze <id> [duration] # e.g. 2h, 1d; resurfacing handled by sync
tool note <id> "..."        # edit Why & Goal / freeform note
tool link <session> <id>    # manually attach a session to a work item
tool unlink <session>       # detach a session (drifted into another task)
tool merge <id> <id>        # combine two work items
tool split <id> <session>   # new work item from one session of an item
tool sync                   # manual reconciliation (also `--watch`)
```

Output: short, scannable, plain text. No color required; respect `NO_COLOR`.

`tool resume` prioritizes reconstructed context over opening a raw transcript, and never auto-launches an agent.

## 7. Resume Workflow

`tool resume <id>` prints:

- Why & Goal
- Current status + classification
- Done
- Decisions
- Remaining
- Recommended next action
- Session references (ids, transcript paths, and `tmux switch-client -t <pane>` if available)
- A **ready-to-paste continuation prompt** (plain block, `--copy` supported) containing the snapshot and a directive to continue from the next action.

The tool never launches agents, edits files, or makes commits.

## 8. Local AI Analyst

- **Interface:** OpenAI-compatible `POST /v1/chat/completions`. Configurable `base_url` and `model` in a small config file (`~/.config/agent-continuity/config.toml` or similar). Works with Ollama, llama.cpp server, LM Studio, or a remote endpoint — no vendor SDK.
- **Prompts:** template-driven, versioned. Structured JSON output required; validate with a schema; on malformed output, retain the previous snapshot and retry once with a stricter instruction.
- **Triggered only by events** — session transition to `awaiting`, resumed-session reconciliation discrepancy, or explicit `tool review`. Never continuously running.

**Graceful degradation:** if the LLM is unreachable, slow (timeout), or returns unusable output:
- Queue the session for later analysis.
- Still surface the awaiting session in the inbox with `[unanalyzed]` and whatever deterministic context is available (last user prompt, git status, transcript tail).
- The user is never blocked on the model.

## 9. Execution Model (concrete)

The spec's "no background services" and "detect transitions" requirements are reconciled by making sync the single, idempotent entry point:

- **`tool sync`** — runs discovery → incremental ingest → awaiting detection → analysis → inbox update. Safe to run anytime; a lock file prevents overlap.
- **On-demand (MVP default):** every CLI invocation opportunistically runs a fast `sync` (skippable with `--no-sync`).
- **`tool sync --watch`** — foreground poller (default 2 min) for users who want liveness.
- **Scheduled (documented, not enforced):** a one-line `cron` / `launchd` / `systemd --user` timer running `tool sync` every 1–5 minutes. The tool ships with the snippet; it does not install itself.

No daemon, no socket, no broker.

## 10. Periodic Reconciliation

`tool sync` performs a cheap diff against `sessions-ls` and stored state to ensure:

- No awaiting sessions were missed.
- Snapshots match current session state.
- Resumed sessions are no longer treated as abandoned.
- Completed work isn't stuck active.

LLM is invoked only when a meaningful discrepancy is detected (new awaiting, resumed session with new events, git state shift).

## 11. Feedback & Manual Overrides (MVP-minimal)

Persist only: `done`, `dismissed`, `snoozed_until`, `note`, `merged_into`, `linked`, `split`. These are stored as plain rows and consulted when grouping sessions and prioritizing the inbox.

**Deferred past MVP:** model training, fine-tuning, feeding historical decisions into prompts, recommendation scoring. These add token bloat and complexity for negligible early value.

## 12. Storage & Architecture

- **SQLite** at a single local path (`~/.local/share/agent-continuity/state.db` by default).
- Tables: `work_items`, `snapshots` (append-only history), `sessions`, `session_cursors`, `analysis_queue`, `user_actions`, `prompt_templates`.
- Clear module boundaries:
  1. Session discovery adapter (`sessions-ls`)
  2. Transcript ingestion (per-source readers + cursors)
  3. Pre-processor (deterministic prune)
  4. Git ground-truth collector
  5. Work tracking
  6. Snapshot generation (LLM + prompt templates)
  7. Inbox prioritization
  8. CLI
- Robustness: malformed transcripts are skipped with a warning and a stored cursor; source format changes fail one adapter without crashing the run; interrupted analysis is retried via `analysis_queue`.

## 13. MVP Scope

In:

1. Discover sessions via `sessions-ls --json` (with verified contract).
2. Read Claude Code JSONL and OpenCode SQLite incrementally.
3. Deterministic pre-processor (prune tool payloads).
4. Detect `awaiting` transitions on `sync`.
5. Generate/persist 5-field snapshots via an OpenAI-compatible local LLM.
6. Associate sessions with work items (LLM proposes; user can link/unlink/merge/split).
7. Read-only git ground-truth in `cwd`.
8. Prioritized inbox with `[unanalyzed]` fallback.
9. CLI: `tool`, `show`, `resume`, `done`, `dismiss`, `snooze`, `note`, `link`/`unlink`/`merge`/`split`, `sync [--watch]`.
10. `resume` emits a ready-to-paste prompt and, when applicable, a `tmux switch-client` command; `--copy` to clipboard.
11. Lightweight reconciliation during `sync`.
12. Ship (don't install) a cron/launchd/systemd snippet.

Out (explicitly deferred):

- Web UI, dashboards, notifications, agent orchestration, autonomous execution.
- Legacy OpenCode schemas; subagent transcript stitching.
- Learning/recommendation system.
- Clarification prompts to the user (motivation is inferred; `[unclear]` + `tool note` cover the gap).

## Expected Outcome

I can run many concurrent AI coding sessions without losing track of what I was doing, why I started, or what remains. When agents stop, the tool preserves the context that matters, surfaces only work that needs me, and makes returning nearly effortless — via a snapshot, a next action, and a paste-ready continuation prompt.

The goal is not to manage agents. It is to stop losing work, intent, and momentum.
