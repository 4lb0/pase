# PASE expands sl

`sl` (sessions-ls) is the navigator: it lists the live panes and jumps to them.
PASE is the **reading layer on top of exactly that list**. It must not invent a
parallel list, and it must not hide live sessions because they have no
checkpoint.

The interactive view adds one deliberate extension: after the live rows it
completes a page of 20 with **past conversations** read from the agents' own
stores (OpenCode SQLite, Claude Code JSONL, pi JSONL). Those rows carry
`[inactive]` and a different glyph, are never auto-summarized, and `Enter`
reopens one in its agent and closes PASE. The plain `pase` output stays exactly
the live list unless `--history` is passed.

## Default `pase`

1. Get the live list from `sessions-ls --json` (same sessions, same order and
   status as `sl`). If sessions-ls is unavailable, fall back to the PASE DB's
   non-detached sessions.
2. Ensure transcript deltas are ingested for those sessions (deterministic
   sync; no LLM).
3. Print one expanded block per live session:

```
opencode  izar         awaiting  2m   22 dominios en iz.ar
  why:  Lee el contexto en resources/ y nube/ ... transformar cada landing ...
  last: assistant: Noche cerrada. 22 dominios, 21 apps publicadas ...
  next: finish sw.ar and curl https://sw.ar/            [checkpoint]
```

- `why`: first user prompt (clean, truncated).
- `last`: latest assistant natural-language text, else latest tool summary,
  with `assistant:` / `tool:` label and age.
- `next`: the latest user checkpoint's next action for this session, else the
  latest cached LLM brief's next action, else `-` + `[unanalyzed]`.
- `git`: dirty/branch marker when available.
- Badges: `[checkpoint]` when a user checkpoint owns the session,
  `[analyzed]` / `[unanalyzed]` / `[stale]` for the LLM brief.
- `pase --json` emits the same data.

Do not auto-create work items from this view. It is read-only.

## Other views

- `pase returns` — the existing checkpoint return list (max 5). This is the
  "what did I deliberately leave for later" view.
- `pase returns --all` — all active checkpoint/legacy items.
- `pase show <session-or-item>` — full expansion: why, last N events,
  checkpoint/snapshot, git, session refs.
- `pase checkpoint "<next>"` — annotate a live session with a next action; it
  then appears as `[checkpoint]` in the live view and in `pase returns`.
- `pase analyze [--session REF | --all]` — enrich the live view with the
  configured backend (opencode/deepseek/ollama); cache per session, do not
  create work items.

## Session brief cache

Add `session_briefs` (one row per session key) with the five snapshot fields,
classification, unclear, source, upto_event_id, git_json, updated_at. `pase
analyze` upserts it. The live view reads it. A user checkpoint still wins for
`next` (checkpoints are authoritative); the brief fills why/done/remaining when
there is no checkpoint.

`pase analyze --save` becomes "cache the brief" (no analysis work items). Do not
create analysis items for the live view.

## TUI

- Default tab is **live**, using the sessions-ls list. It looks like `sl` with
  a preview pane: rows show status glyph, kind, project, title, age; preview
  shows why, last, next, git, key/transcript, and the last few events.
- `Tab` (or `v`) toggles to **returns** (checkpoints), which keeps the current
  return view.
- `r` analyzes the selected live session (LLM) and refreshes its preview.
- `R` refreshes the live list + briefs; `/` filters; `q` quits; `Enter` opens
  the full expansion.
- `sl` remains the jump tool. Do not duplicate its navigation in PASE.

## Acceptance

- `pase` lists exactly the sessions in `sessions-ls --json`, in the same order,
  with status/name/age and the three expansion lines.
- A live session with no checkpoint still appears, with deterministic why/last
  and `[unanalyzed]` next.
- A session with a checkpoint shows the checkpoint's next action and
  `[checkpoint]`; `pase returns` still shows the checkpoint list.
- `pase analyze --session` writes a cached brief, creates no work item, and the
  live view shows it.
- TUI defaults to live, previews the selected session, and toggles to returns.
- Existing readers/resume/sync/checkpoint tests keep passing; update the tests
  that assumed `pase` defaulted to the return list to call `pase returns`.
- Full suite green under `tlock`, temp DBs only, no real state touched.
