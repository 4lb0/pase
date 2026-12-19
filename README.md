# PASE — Pending Agent Session Evaluation

PASE answers one question: **what unfinished agent work needs me, and what was I
trying to do?** It is a cache of intent, not a session monitor and not a task
manager.

PASE v2 is **checkpoint-first**. You write a checkpoint when you stop working:

```bash
pase checkpoint "arreglar el mock de auth" \
  --why "correr los tests del front" \
  --done "vitest instalado" --remaining "mock roto"
```

That deliberate checkpoint is the only thing that creates a work item.

`sl` (sessions-ls) is the navigator. **The default `pase` view is an expanded
`sl` list**: exactly the live sessions `sl` shows, in the same order and with
the same status/name/age, plus a conversation-only summary: a human title, one
line of What, and a close recommendation (`[close]` / `[keep]`). Sessions with
no summary yet show `[unsummarized]` and a deterministic What; `question` and
`approval` sessions are pinned first with `[needs you]`. `pase show <session>`
prints the full What / Story / Close / Next note. `pase returns` remains the
deliberately short checkpoint return list (at most five items) with the one next
action, so coming back after hours or days costs one glance, not a transcript
read.

Sessions are evidence, never the source of an item. `pase sync` discovers
Claude Code / OpenCode sessions and ingests transcript deltas so the live view,
`show` and `resume` have real refs; it does not create items and does not call
the model by default. Git is ground truth for done/dirty in the return model,
but **git is not shown as summary evidence**: summaries are written from the
user + assistant conversation only. The LLM remains optional polish
(`pase summarize` / its `pase analyze` alias, `pase sync --analyze`,
`analyze_on_invocation`), never on the checkpoint path.

The five-field snapshot is still what `resume` and `show <work-item>` render
(a live session's `show` renders the summary instead):

1. **Why & Goal** — original intent + objective
2. **Done** — verified progress (git, not the agent's claim)
3. **Decisions** — non-obvious choices
4. **Remaining** — unfinished or blocked work
5. **Next action** — one concrete resume step

It is local-first, CLI-only, passive, and read-only with respect to transcripts,
OpenCode databases and git repositories. It never launches agents, edits files,
commits, or marks work done on its own.

## Requirements

- Python 3.11+ (uses `tomllib`); standard library only, nothing to pip install.
- `sessions-ls` (`PASE_SESSIONS_LS` or `PATH`).
- Optional: a terminal for `pase tui`, `tmux` (for the jump command), `git`
  (ground truth), and a backend for opt-in LLM snapshots: Ollama or any
  OpenAI-compatible endpoint, the DeepSeek API, or the OpenCode CLI.

## Install

```bash
pipx install .                              # or: python3 -m pip install --user .
pase --help

mkdir -p ~/.config/pase
cp pase/contrib/config.toml.example ~/.config/pase/config.toml
```

Without installing, from the repository root:

```bash
ln -sf "$PWD/bin/pase" ~/bin/pase
python3 -m pase --help
```

State lives in `${PASE_DB:-~/.local/share/pase/state.db}`. For development and
experiments always point `PASE_DB` at a temporary file:

```bash
PASE_DB=/tmp/pase-dev.db python3 -m pase sync
```

## Commands

```
pase checkpoint "<next action>" [--why TEXT] [--done TEXT] [--remaining TEXT]
                                [--blocked] [--session REF] [--project PATH]
pase                       # live expanded list: exactly the sessions sl shows
pase --history             # live + the 20 most recent past conversations
pase --history 40          # live + the 40 most recent past conversations
pase --json                # the same live list as JSON
pase show <session-or-id>  # full summary (What/Story/Close/Next) or work item
pase returns               # checkpoint return view: at most five items
pase returns --all         # every active item, including legacy/analysis
pase returns --json        # the same return view as JSON
pase resume <id> [--copy]  # briefing + paste-ready continuation prompt
pase done <id>
pase dismiss <id>
pase snooze <id> [2h|1d|30m|1d2h]
pase note <id> "..." [--why "..."]
pase link <session> <id>
pase unlink <session>
pase merge <source> <target>
pase split <id> <session>
pase sync [--analyze] [--watch] [--interval N]
pase summarize [--backend ollama|deepseek|opencode|pi] [--model M] [--session REF]
               [--pending] [--all] [--json] [--timeout S]
pase analyze ...           # alias for `pase summarize` (kept for muscle memory)
pase tui                   # optional full-screen live/returns view (needs a TTY)
```

Global `--no-sync` skips the opportunistic reconciliation that normally runs
before a command. `--copy` copies only the continuation prompt (`pbcopy`,
`wl-copy`, `xclip`, or `xsel`; fails politely if none exists).

Session references are `kind:session_id` (`claude:uuid`,
`opencode:ses_...`). A bare session id works when unambiguous. If
`sessions-ls` is unavailable, `checkpoint` degrades to cwd/project matching.

### `checkpoint` semantics

- The next action is required. It is the primary input; PASE never guesses it
  from the agent's last message.
- Attachment order: explicit `--session`; the session in `$TMUX_PANE` via
  `sessions-ls` when it already owns an item; the most recent active
  checkpointed item with the same project/cwd; otherwise a new item.
- `--why` replaces Why & Goal. Without it the existing why is kept; a new item
  infers the session's first user prompt, else is marked `[unclear]`.
- `--done` / `--remaining` replace those fields; omitted fields keep the
  previous values. `--blocked` marks the item as needing a decision (and is not
  silently cleared by a later checkpoint).
- Every checkpoint captures read-only git state (cwd, branch, dirty, diffstat)
  and writes an append-only snapshot with `source = 'user'`. It never calls the
  LLM.

### Live expanded view (default `pase`)

`pase` calls `sessions-ls --json` and prints one compact block per live session,
in `sl`'s order and with its status/name/age. `question` and `approval`
sessions are pinned to the top with `[needs you]`; everything else keeps
`sessions-ls` order. If discovery fails it falls back to the DB's non-detached
sessions. Each block has:

```
claude    izar       awaiting  2m  Landing page deploy  [keep]
  what: You were turning the 22 landings into iz.ar apps with custom domains.
```

- **title** — the human title written by the summary; the original agent title
  is the fallback while a session is unsummarized.
- **what** — one line of the summary's What. While unsummarized, this is the
  deterministic first-user prompt (`why`).
- **close badge** — `[close]` (`safe_to_close`), `[keep]` (`keep_open`) or
  `[needs you]` (a blocked question/approval). `[unsummarized]` marks a live
  session with no cached summary; `[stale]` marks one whose stored events are
  newer than the summary (it is not regenerated automatically).
- The full **What / Story / Close / Next** note lives in `pase show <session>`.

Summaries are conversation-only: user + assistant prose, with tools, command
output, file contents, base64, ANSI and git excluded from both the digest and
the prompt. A summary never creates a work item and is never treated as
completion: it recommends a close, the user decides.

The view is read-only. New discovered sessions are upserted and their transcript
deltas ingested by the normal pre-command sync. `pase --json` emits the same
list (`source`, `count`, `sessions` with `title`, `what`, `story`,
`close_verdict`, `close_reason`, `next_action`, `summary`, `badges`, plus the
deterministic `why`/`last` fallback and git state for scripts).

### Return view (`pase returns`)

`pase returns` prints at most `[inbox] max_rows = 5` items with a user
checkpoint, most recent first, then dirty, then activity. Each item is two
compact lines:

```
w_ab12cd  all1*   2h  ●  why: correr los tests del front
                         next: arreglar el mock de auth y volver a correr vitest
```

Badges (`[blocked]`, `[unclear]`, `[legacy]`, `[analysis]`, `[stale]`) appear
only when true; `*` marks a dirty repo. With no checkpoints it prints exactly:

```
No checkpoints yet. Run `pase checkpoint '<next action>'` when you stop working.
```

It never falls back to session-created items. `pase returns --all` shows every
active item (legacy ones carry `[legacy]`); `pase returns --json` emits the same
views as structured JSON. `pase --all` still opens the old return view for
muscle memory, but the documented spelling is `pase returns --all`.

### Semantics worth knowing

- **`note <id> "text"`** appends a timestamped line to the item's notes.
  **`note <id> --why "..."`** replaces the Why & Goal shown for the item (stored
  on the work item, so it survives later analyses). Both can be combined.
- **`unlink <session>`** detaches the session (`work_item_id = NULL`). It
  disappears from the return view until `link`ed to another item.
- **`merge`** moves sessions, snapshots and queued work into the target and sets
  the source's `merged_into`; the source is hidden but kept.
- **`split`** requires at least two sessions on the item and creates a new item
  from one session.
- **`done`/`dismiss`/`snooze`** are user actions and are the only way work leaves
  the return view. The model can suggest `likely_complete`; it can never mark
  done.
- **Only a checkpoint creates an item** under the v2 defaults. Use `link`,
  `merge` and `split` to correct grouping; automatic LLM grouping is deferred.

## Interactive view (`pase tui`)

`pase tui` is a full-screen browser in the `sessions-ls` visual language:
alternate screen, raw mode, hidden cursor, a header with counts and a clock, a
dim rule, one-line rows, a preview pane for the selected row, and a footer with
the summary progress, the tokens spent and the `?` shortcut. It requires a
terminal on stdin and stdout; otherwise it prints a clear message and exits 2.
It runs a fast deterministic sync once on entry so a session just discovered by
`sessions-ls` has its rows and events for the detail view; press `S` for another
pass.

It opens on the **live** tab (the same sessions as `sl`), with a preview pane.
The first page completes **20 rows**: every live session first, then the most
recent past conversations (OpenCode, Claude Code and pi stores) until 20. Past
rows carry a `◇` glyph and an `[inactive]` badge; they are conversations that
are no longer attached to a tmux pane. `PgUp`/`PgDn` (or `[`/`]`, or
`Ctrl-B`/`Ctrl-F`) page through 20 older conversations at a time; paging back
shows only history and the live rows return on the first page. Filtering runs
across every live session and **every** history page, not just the page on
screen, and then pages the matching results; the catalogue is built once per
refresh so keystrokes re-filter it in memory without calling `sessions-ls`
again. `↑`/`↓` and `j`/`k` stay one-row cursor movement. `Enter` on a past row reopens that
conversation in its own agent (the same cwd) and closes PASE: inside tmux it
replaces PASE in its pane, outside tmux it takes over the terminal. Past
sessions are not summarized automatically; `r` reads the selected transcript
and summarizes it on demand.
`Tab` or `v` switches to **returns** (the checkpoint list); the same key comes
back. The live tab re-reads `sessions-ls` once per second, like the `sl` picker,
so status, name, age and pinned order move without pressing `R`. That tick
never regenerates a summary: summaries change only through the batch worker,
`r`, or a new cached summary. Git info is reused for ten seconds to keep the
tick cheap; `R` clears it and recollects everything. The layout is:

```
pase   live · 2 live · 15 past · p1/31 · 1 working · 1 awaiting                    updated 12:03:04
────────────────────────────────────────────────────────────────────
 1 ❯ ○ awaiting  claude   2m  izar     Landing page deploy       [keep]
 2   ⠋ working   opencode 3m  release  Write the release notes   [unsummarized]
────────────────────────────────────────────────────────────────────
  claude:abc  izar  awaiting  2m  [keep]
  what      You were turning the 22 landings into iz.ar apps.
  story     You rolled them out one by one, validated 21 over HTTPS,
            made ab.ar a redirect, and committed the report.
  close     Not yet — sw.ar is unconfirmed and the 22-domain check has
            not run.
  next      tail sw-ar.log, finish the sw.ar deploy, then curl https://sw.ar/
  key       claude:abc
  transcript /home/me/.claude/projects/…/abc.jsonl
  tmux      dev:2.0
────────────────────────────────────────────────────────────────────
  [1/2] · 12.3k tok · analyzing izar · login                              ? shortcuts
```

Live glyphs follow `sl`: `⠋` working, `○` awaiting, `?` question, `!`
approval. Past conversations use `◇` and the `[inactive]` badge. The returns
tab keeps PASE glyphs: `●` active with a next action,
`!` blocked/needs a decision, `○` stale (>3 days since the checkpoint), `?`
no checkpoint/legacy, `✓` done. Narrow terminals drop badge/age columns first
and then the preview; rows never wrap and the last terminal column is never
written. With `NO_COLOR` there is no ANSI colour and `>` marks the selection.

Colours: a live row/preview title uses the agent's colour (`opencode` cyan,
`claude` magenta), the project and age are dim, and the status keeps its status
colour. On the returns tab the preview/detail title is the neutral title colour,
section labels are dim, and the next action is green when it came from a user
checkpoint (normal for a summary). Close badges keep their own colours
(`[close]` green, `[keep]` yellow, `[needs you]` red, `[stale]` dim).
`NO_COLOR` and non-TTY output are ANSI-free and keep the same widths.

**Automatic summaries.** On start (after the first frame) the TUI launches a
daemon worker that summarizes the five least recently active live sessions with
no summary, using its own DB connection and the shared
`<state.db>.brief.lock`. Drawing and key handling are never blocked; the footer
shows the overall `[summarized/eligible]` count, the LLM tokens spent (in and out,
`~` when estimated for a CLI backend that does not report usage) and
`analyzing <project> · <title>` for the session in flight, while each row
refreshes in place as its summary lands. `question`/`approval` sessions are
never queued: they stay pinned first with `[needs you]`. Completed summaries are
not re-run; a newer event only adds `[stale]`, and `r` re-summarizes the
selected session. Reopening continues with the next batch. `[live]
auto_analyze` (default true) and `[live] summary_batch` (default 5) control this;
`pase summarize --pending` runs the same batch in the foreground. Automatic
summaries never create a work item.

The TUI is read-only with respect to work-item state: `done`, `dismiss` and
`snooze` stay in the plain CLI. It can copy (the expansion on live, the
continuation prompt on returns), run a deterministic `sync` (never the LLM),
re-summarize the selected session (`r`), jump to the tmux pane (`Enter`), and
close the selected live session's pane with `D`. Closing asks for a second `D`
within five seconds and never targets the pane PASE itself is running in. The
jump uses the same `switch-client` + `select-window` + `select-pane` sequence as
`sessions-ls` inside tmux, and `attach-session` outside, but it no longer quits:
inside tmux PASE keeps running in its own pane and is still there when you
switch back; outside tmux it steps out of the alternate screen for the attached
client and restores the TUI after detach. A session with no pane leaves the TUI
open with a status message.

| Key | Action |
| --- | --- |
| `Tab` / `v` | switch live ↔ returns |
| `↑`/`↓`, `j`/`k` | move the cursor |
| `g` / `G` | first / last row |
| `1`-`9`, `0` | jump to the first ten visible rows |
| `PgUp`/`PgDn`, `[`/`]`, `Ctrl-B`/`Ctrl-F` | live: previous / next page of 20 past conversations |
| `/` | filter: checks every live session and every past history page (terms are ANDed and matched against key/kind/name/project/why/last/next/status); accents and case are ignored (`Enter` applies, `Esc` cancels, `⌫` erases, `Ctrl-U` clears) |
| `Enter` | live active row: jump to the tmux pane · live past row (`◇`): reopen the conversation and close PASE · returns list: open the resume briefing |
| `→` / `l` | live/returns list: open the full detail |
| `←` / `h` | detail/resume: back to the list · live list: no-op · returns list: switch to live |
| `Esc` / `Backspace` | same as `←` in detail/resume (in the list, `Esc` quits) |
| `r` | live/history: re-summarize the selected session (a past row is read from its transcript first) · returns: full detail |
| `D` | live: close the selected session's tmux pane (press `D` again within 5 s to confirm; the PASE pane is never targeted) |
| `c` | copy the live summary, or the continuation prompt on returns (`pbcopy`/`wl-copy`/`xclip`/`xsel`) |
| `a` | returns tab: toggle `--all` (legacy/analysis items included) |
| `R` | refresh the live list + summaries (fresh `sessions-ls`), or the return view + git |
| `S` | run `sync` with `analyze=False`, then refresh, showing a status line |
| `?` | help overlay (`Esc`/`Enter` closes) |
| `q` / `Esc` | quit (from the list) |

The footer is the progress line rather than a key legend: it shows
`[summarized/eligible]`, the tokens the summarizer has spent, and the session
currently being analyzed, right-aligned `? shortcuts` (just `?` on narrow
terminals) opens the full key list. Session counts exclude `question`/`approval`
sessions, which are never summarized.

In detail and resume views, `↑`/`↓` scroll one line, `PgUp`/`PgDn` scroll a
page, `g`/`G` jump to the top/bottom, `c` copies, `Enter` jumps to a pane,
`←`/`h`/`Esc`/`Backspace` returns to the list, `→` is a no-op, and `q` still
quits. On the returns tab, `r` switches between detail and resume; the live
detail is the session expansion. Long document lines wrap at the terminal
width. The preview and detail/resume documents render once and are cached until
`R`, so moving around never shells out to git.

The screen enters the alternate buffer, hides the cursor and restores both on
every exit path (normal quit, `Ctrl-C`, exception, `SIGINT`/`SIGTERM`). Rows
never wrap or write the last terminal column, wide CJK glyphs count as two
cells, and narrow terminals degrade as described above. A broken item or render
is reported in the status line; it never takes the TUI down.

## How sync works

`sync` is the single, idempotent entry point (spec §9). Every run:

1. Takes a pid-aware lock (`<state.db>.lock`, `O_EXCL`, stale pid reclaimed).
2. Runs `sessions-ls --json` (subprocess, 20s timeout) and parses the extended
   contract: `kind`, `session_id`, `status`, `cwd`, `last_activity`, `tmux`,
   `confirmed`, `transcript`.
3. Upserts sessions. Under the v2 defaults a new session has **no work item**
   (`auto_items = false`); the transcript handle, cwd, project, pane target,
   status and `confirmed` flag are stored on the session row. Set
   `[sync] auto_items = true` only for the legacy session-created behaviour.
4. Ingests only new transcript bytes/rows (see below). Events are deduped by
   `(session_key, event_id)`, so truncation rescans are safe.
5. Detects triggers for sessions that are already attached to an open item:
   - status became `awaiting` (also `question`/`approval`, which are blocked),
   - or the session is still awaiting and new events arrived after the last
     analysis (`analyzed_upto`).
   A session that resumed (`awaiting → working`) is no longer abandoned; when it
   returns to awaiting the new delta is analyzed. On the checkpoint path there
   is nothing to analyze, so this work is skipped.
6. Opt-in only: with `--analyze` (or `auto_analyze = true`) enqueues analysis
   and writes deterministic snapshots for attached sessions. The model is never
   called by the default `pase sync`, the fast pre-command sync, or by
   `checkpoint`. Snapshots belong to the work item: Why & Goal comes from its
   earliest session (or `note --why`/the checkpoint), Remaining/Next action from
   the most recently active session, and the LLM prompt carries a bounded digest
   of every session in the item.
7. Sessions missing from `sessions-ls` are **kept** and marked `detached` with
   their last status and `last_seen`. `sync` never deletes tracked sessions.

Per-session read failures are recorded in `sessions.issue`, warned to stderr and
skipped; one broken adapter never aborts a sync. Interrupted/failed analyses
stay in `analysis_queue` and are retried on later syncs (5-minute backoff by
default). The backoff filter runs in SQL, so `LIMIT` counts *eligible* rows and
a backlog cannot starve the last session. After `llm_max_attempts` (default 5)
failures a row is dead-lettered (`status='failed'`) and no longer blocks the
queue; new events enqueue a fresh row. Only meaningful deltas/transitions invoke
the model.

A discovery failure (missing `sessions-ls`, non-zero exit, invalid JSON) keeps
tracked sessions untouched and makes `pase sync` exit non-zero. Invalid config
values and a state DB written by a newer schema print a clean error and exit 2
without a traceback.

`--watch` polls in the foreground (default 120s, `--interval`/config) and exits
cleanly on Ctrl-C.

## Transcript readers

The readers implement `iter_new_events(session, cursor) -> (events, cursor)`
and are opened read-only.

- **Claude Code JSONL** — byte-offset cursor per file in `session_cursors`.
  Inode change or size shrink resets the offset to 0; message uuids dedupe the
  rescan. Malformed lines and lines that are not valid UTF-8 are skipped with a
  warning (never stored as replacement characters). A trailing unterminated
  line is left for the next run. Extracts user text, assistant text, compact
  tool summaries (`Edit: src/auth.py`, `Bash: pytest -q`, `Read: pkg/api.py`)
  and compaction boundaries. `isMeta` harness traffic (e.g. `<agent-message>`
  injected by another session), user entries whose `origin.kind` is not
  `human` (task notifications, peer messages, auto-continuations) and
  `isSidechain` subagent entries are ignored; slash-command wrappers yield
  their `<command-args>`. Bookkeeping types
  (`mode`, `permission-mode`, `attachment`, `api-request*`,
  `file-history-snapshot`, `queue-operation`, `atis-latch`, `last-prompt`,
  `tools-used`, `cost-state`, `ai-title`, …) are ignored.
- **OpenCode SQLite** — opened as `file:...?mode=ro` with `PRAGMA query_only=1`.
  The cursor keeps the per-session message `seq` **and** the highest
  `time_updated` seen across messages and parts. Parts are written after their
  message and streamed text is updated in place, so any message whose row or
  part is newer is re-read, its events rebuilt and upserted by
  `(session_key, event_id)` — late/streamed assistant text is never lost and
  never duplicated. Supports the newest `session_part` layout (text/tool
  blocks) and older current-schema sessions with content embedded in
  `session_message.data.content`. Reasoning and idle rows are dropped. A
  missing database is recorded as a session issue. Pre-v2 `message`/`part`-only
  sessions are recorded as `skipped/unavailable`, never crash.
- **pi JSONL** — byte-offset cursor per file, same truncation/inode handling as
  Claude. Reads `message` entries with a `user` or `assistant` role: text
  blocks become prose, `toolCall` blocks become one-line tool summaries, and
  `thinking`/`toolResult` blocks are dropped. `compaction` and
  `branch_summary` entries become compact markers. This also fixes ingestion
  for live pi sessions, which previously went through the Claude reader.

Raw payloads, tool results, file contents, grep dumps, base64 and ANSI are never
stored as events and never reach the model.

## Storage, snapshots and views

Storage is SQLite without an ORM: `work_items`, append-only `snapshots`,
`sessions`, `session_cursors`, `analysis_queue`, `user_actions`,
`prompt_templates`, `events` (dedupe/digest input), `session_briefs` (legacy)
and `session_summaries` (the live view's conversation-only handoff note, one
row per session). The schema version lives in `meta`; init is idempotent.
Schema v2 added `origin`, `cwd`, `project`, `checkpoint_at` and `blocked` to
`work_items`; v3 added the legacy `session_briefs`; v4 adds
`session_summaries`. An existing DB is migrated in place and its items keep
`origin='session'` (legacy). A summary stores `title`, `what`, `story`,
`close_verdict` (`safe_to_close` / `keep_open` / `needs_user`),
`close_reason`, `next_action`, source, model, `upto_event_id`, `created_at`
and `updated_at`; it never creates a work item. Older `session_briefs` rows
stay readable but the live view no longer reads them.

A checkpoint always writes a snapshot with `source='user'`; it is never
overwritten by the model. If opt-in analysis is enabled and no model is
configured, unavailable, slow, or returns garbage, PASE still works: a
deterministic snapshot is built from the item's first user prompt (Why & Goal),
the latest prompt (Remaining) and a resume hint (Next action). A snapshot whose
motivation could not be inferred carries a visible `[unclear]` marker. The six
classifications are `awaiting_validation`, `incomplete`, `needs_decision`,
`exploratory`, `no_clear_next_step`, `likely_complete`.

Placeholder model output is rejected rather than stored: bare affirmatives
(`yes`, `done`), template echoes (`original motivation + objective`, `verified
progress`, field-name echoes) become empty, and ANSI/C0 control characters are
stripped from every value.

`pase returns` exclusions: `done`, `dismissed`, items inside their snooze window,
and by default items whose live sessions are all still `working` (config
`hide_working`) unless the item is blocked. Legacy items are hidden unless
`--all`. Order: most recent user checkpoint first, then dirty git, then most
recent activity. An item with no snapshot is only shown when a session is
actually awaiting/blocked, so a blank row can never be rendered. The live
`pase` view has none of these exclusions: it lists every session `sl` shows.

The state directory is created `0700` and the SQLite file `0600`, independent
of the process umask (existing shared parents such as `/tmp` are left alone).
Work item ids resolve by exact id or unique prefix only; an ambiguous prefix or
an arbitrary substring is an error, so `done`/`dismiss`/`snooze`/`merge`/
`note`/`split` never act on the wrong item.

`resume` prints Why & Goal, status + classification, verified git/done,
Decisions, Remaining, Next action, session refs (key, transcript path,
`tmux switch-client -t …`) and a plain continuation prompt. It works for a
checkpoint with no session attached. It never launches anything.

## Session summaries: `pase summarize`

`pase sync --analyze` works on the queued checkpoint path. `pase summarize`
writes the conversation-only handoff note for sessions that are *open right
now*; `pase analyze` is an alias:

```bash
pase summarize                        # 5 oldest pending live sessions
pase summarize --pending              # same explicit batch (default)
pase summarize --all                  # every pending session (no cap)
pase summarize --session claude:abc123  # one session, even if cached
pase summarize --json                 # machine-readable report
pase summarize --backend deepseek     # per-run backend override
pase summarize --backend pi           # ephemeral pi run (no session created)
pase summarize --backend opencode --model deepseek/deepseek-v4-pro
```

Selection is read from the state DB after the usual opportunistic sync:

- **Pending** means live (non-detached) and no `session_summaries` row. Order is
  least recent activity first (`COALESCE(last_activity, last_seen, 0) ASC`).
- `question` and `approval` sessions are never queued: they are interactive
  prompts. They can still be summarized by an explicit `--session`.
- The default/`--pending` batch is `[live] summary_batch` (default 5);
  `--all` is the explicit no-cap path. Reopening continues with the next batch.
- Completed summaries are not re-run. A newer event marks one `[stale]` but does
  not regenerate it; `--session` (or `r` in the TUI) refreshes exactly one.
- If the shared `<state.db>.brief.lock` is held the command exits 0 without
  doing anything.

For each session the digest is **user + assistant text only** (tools, tool
results, commands, file contents, base64, ANSI and repeated boilerplate are
dropped; the first user prompt and the recent tail are always kept). The budget
is 24k chars, larger than the 6k tool-aware analysis digest; longer
conversations are chunked at ~16k and map-reduced (chunk notes + the latest
messages), with a cap of six chunks and an explicit truncation note. The prompt
asks for strict JSON: `title`, `what`, `story`, `close_verdict`,
`close_reason`, `next_action`. Close is conservative: `safe_to_close` only
survives if the conversation clearly ended with a complete assistant conclusion;
otherwise it is `keep_open` with one next step. No tools and no git are in the
prompt or the evidence.

The result is always written to `session_summaries` (one row per session) and
the live view reads it immediately:

- **No work item is ever created** and no snapshot is written on this path.
- The human `title` replaces the agent title in the list, preview and detail.
- A summary does not mark work done; it only recommends `[close]`/`[keep]`.
- `--save` is accepted for compatibility and ignored (summaries are always
  cached).
- Failures are isolated per session (one unusable reply does not stop the
  batch); an unreachable backend stops the batch. The exit code is 1 only when
  every selected session failed or the backend is unavailable.

The TUI starts the same worker automatically after its first frame (see above)
and refreshes rows as summaries land; the locked-down equivalent for scripts is
`pase summarize --pending`. The plain `pase` command does not block on summaries
and only points at the hint while live sessions are still `[unsummarized]`.

## LLM backends

`analysis._chat` is the single entry point and dispatches on
`[llm] backend`:

| Backend | Transport | Default model | Key |
| --- | --- | --- | --- |
| `ollama` (default) | `POST {base_url}/chat/completions` | `gemma3:1b` | `[llm] api_key` / `PASE_LLM_API_KEY` (optional) |
| `deepseek` | `POST https://api.deepseek.com/chat/completions` | `deepseek-flash` (or `deepseek-v4-pro`) | `[llm] api_key` or `DEEPSEEK_API_KEY` |
| `opencode` | `opencode run --format json --archived --title pase summary --model …` | `opencode-go/deepseek-v4.1-flash` | OpenCode's own stored auth |
| `pi` | `pi -p --mode json --no-session --name pase summary --no-tools --model …` | `opencode-go/deepseek-v4.1-flash` | pi's own stored auth |

`PASE_LLM_BACKEND`, `PASE_LLM_MODEL`, `PASE_LLM_BASE_URL` and
`PASE_LLM_API_KEY` override the file. `pase summarize --backend/--model`
(and its `analyze` alias) override the config for that run only;
`pase sync --analyze` always uses the configured backend.

- **ollama** also covers llama.cpp, LM Studio and generic OpenAI-compatible
  endpoints. The request keeps the strict `json_schema` response format, with
  the existing one-shot relaxed retry for servers that reject it.
- **deepseek** is the hosted API. If no key is configured it raises
  `DEEPSEEK_API_KEY is not set (export it or set [llm] api_key)` before making
  a request. **Privacy:** the summary digest contains user + assistant prose
  only (no tools, file contents or git). The separate item-analysis path still
  sends one-line tool summaries and a compact git summary; `pase summarize`
  never does. Both go to `api.deepseek.com` when that backend is selected.
- **opencode** shells out, no SDK: `opencode run --format json --archived
  --title "pase summary" --model <model> <prompt>` with no shell, a timeout and
  `stdin` closed. The prompt is prefixed with `Do not use tools. Return only
  the requested JSON.` and the answer is the concatenation of the JSONL `text`
  parts. Other models that work on this machine: `deepseek/deepseek-v4-pro`
  (uses OpenCode's stored DeepSeek auth) and `opencode/deepseek-v4.1-flash`.
  Set `[llm] opencode_bin` if the binary is not on `PATH`. PASE never reads
  OpenCode's auth files or DB; **each run creates an archived OpenCode session**
  as a side effect. The explicit title plus the archived flag keep it out of
  PASE's and `sessions-ls`'s lists; older untagged runs are recognized by their
  first prompt too.
- **pi** shells out the same way: `pi -p --mode json --no-session --name "pase
  summary" --no-tools --no-mcp --no-skills --no-prompt-templates
  --no-context-files --model <model> <prompt>`. `--no-session` makes the run
  **ephemeral**: nothing is written to pi's session store, so PASE summaries
  never appear in the desktop or mobile session lists and no project files
  (`AGENTS.md`, skills, MCP servers, tools) leak into the prompt. Set
  `[llm] pi_bin` if the binary is not on `PATH`. When `[llm] backend =
  "opencode"` and `pi` is installed, PASE uses `pi` instead (this is the
  default; `prefer_pi = false` keeps OpenCode).

If `[llm] enabled = false` (or `PASE_NO_LLM=1`), `pase summarize` fails clearly
without calling anything and sync keeps writing deterministic snapshots. The
live view falls back to the deterministic conversation-only What for
unsummarized sessions.

### Ollama defaults

The OpenAI-compatible call goes to `POST {base_url}/chat/completions` with a
strict `response_format: json_schema` (the five fields as strings,
`classification` as the six-value enum, `unclear` boolean, all required,
`additionalProperties: false`). Plain `json_object` is not enough: small models
then return arrays and wrong keys.

Defaults match the local Ollama setup:

```toml
[llm]
backend = "ollama"
base_url = "http://127.0.0.1:11434/v1"
model = "gemma3:1b"
api_key = "ollama"          # optional for local Ollama
timeout = 60
max_digest_chars = 6000
enabled = true
```

DeepSeek and OpenCode are one block away. Replace the whole `[llm]` block
(leaving Ollama's `base_url`/`model` while switching backend would point the new
backend at the old endpoint):

```toml
[llm]
backend = "deepseek"
base_url = "https://api.deepseek.com"
model = "deepseek-flash"
api_key_env = "DEEPSEEK_API_KEY"
```

```toml
[llm]
backend = "opencode"
model = "opencode-go/deepseek-v4.1-flash"
opencode_bin = "opencode"
# Each run creates an archived OpenCode session...
# ...unless pi is installed: PASE prefers `pi` (ephemeral, no session).
# pi_bin = "pi"            # empty disables the preference
# prefer_pi = false        # force the opencode backend above
```

```toml
[llm]
backend = "pi"
model = "opencode-go/deepseek-v4.1-flash"
pi_bin = "pi"
# Ephemeral: `pi -p --no-session`, nothing shows up in session lists.
```

`pase/contrib/config.toml.example` is the full file with commented blocks for
all four backends, plus `[discovery]`, `[sync]` and `[inbox]`.

### The 2k-context constraint (important)

Ollama's default `num_ctx` is **2048 tokens**. The OpenAI-compatible endpoint
ignores `options.num_ctx`/`num_ctx`, so an oversized prompt is silently
truncated — usually losing the system prompt, after which the model returns the
wrong schema. That is why the item-analysis digest `max_digest_chars` defaults
to **6000** (≈1500 tokens) and that prompt includes only a compact git summary
and 150-char previous snapshot fields. Session summaries are a separate,
conversation-only path with a 24k budget (16k chunks, map-reduced) and their own
strict JSON schema; on a 2k-context local model, raise the context as below if
you want the larger summary digest to arrive intact.

If you want larger digests, raise Ollama's context:

```bash
OLLAMA_CONTEXT_LENGTH=8192 ollama serve
```

or create a model with a Modelfile:

```bash
cat > Modelfile <<'EOF'
FROM gemma3:1b
PARAMETER num_ctx 8192
EOF
ollama create gemma3-8k -f Modelfile
```

then set `model = "gemma3-8k"` and a larger `max_digest_chars`. PASE works with
the default 2k context; do not assume the model saw more than that.

Model output is normalized: arrays are joined with `; `, booleans and
placeholders (`None`, `N/A`, `Yes`, …) become empty, `done: "Yes"` never counts
as progress (the previous done is kept), invalid classifications fall back to
`no_clear_next_step`, and an empty next action falls back to the deterministic
resume hint. Malformed output is retried once with a stricter instruction; if it
still fails, the previous snapshot is kept and the queue row stays pending.

Environment overrides (win over the file): `PASE_LLM_BACKEND`,
`PASE_LLM_BASE_URL`, `PASE_LLM_MODEL`, `PASE_LLM_API_KEY`, `PASE_NO_LLM`,
`PASE_LLM_TIMEOUT`, `PASE_LLM_RETRY_SECONDS`, `PASE_LLM_MAX_ATTEMPTS`, `PASE_MAX_DIGEST_CHARS`,
`PASE_DB`, `PASE_CONFIG`, `PASE_SESSIONS_LS`,
`PASE_CLAUDE_DIR`, `PASE_OPENCODE_DB`, `PASE_WATCH_INTERVAL`,
`PASE_HIDE_WORKING`, `PASE_ONLY_CHECKPOINTED`, `PASE_MAX_ROWS`,
`PASE_SYNC_AUTO_ITEMS`, `PASE_SYNC_AUTO_ANALYZE`, `PASE_SYNC_ANALYZE`,
`PASE_LIVE_AUTO_ANALYZE`, `PASE_LIVE_AUTO_ANALYZE_WORKING`,
`PASE_LIVE_SUMMARY_BATCH`.
`NO_COLOR` is respected (output is plain text).

The live tab's automatic summaries are configured in their own table:

```toml
[discovery]
sessions_ls = "/path/to/sessions-ls"   # optional; PATH lookup is the fallback
claude_dir = "~/.claude/projects"
opencode_db = "~/.local/share/opencode/opencode.db"
pi_dir = "~/.pi/agent/sessions"          # past-session discovery only

[live]
auto_analyze = true          # summarize pending live sessions while the TUI is open
summary_batch = 5            # oldest-first sessions per open (TUI or summarize)
auto_analyze_working = true  # legacy key, accepted for compatibility
```

Set `auto_analyze = false` for an entirely read-only TUI. `summary_batch` also
caps `pase summarize --pending`; `pase summarize --all` ignores it.

## Scheduling (shipped, not installed)

PASE does not install anything. Snippets live in `pase/contrib/`:

- `cron.txt` — every 2 minutes
- `com.pase.sync.plist` — launchd LaunchAgent
- `pase-sync.service` + `pase-sync.timer` — systemd user units

Edit the absolute paths for your machine. Each one runs `pase sync`, which is
safe to overlap thanks to the lock (a second run exits immediately).

## Limitations

- `sessions-ls` only reports sessions in **live tmux panes**. The TUI's past
  pages read OpenCode's SQLite index, Claude Code's project transcripts and
  pi's session files to show conversations that already ended; they are
  metadata only and are not ingested or auto-summarized. A store PASE cannot
  read (for example legacy OpenCode `message`/`part` sessions) stays out of the
  past list.
- Legacy OpenCode (`message`/`part` tables) is skipped by design; those sessions
  are marked unavailable rather than parsed.
- No subagent transcript stitching: a subagent's transcript is not merged into
  its parent.
- Only a deliberate checkpoint creates an item under the default config. Grouping
  is manual (`link`, `merge`, `split`); automatic semantic grouping is deferred.
- Legacy items created by the old session auto-flow stay in the DB, hidden from
  `pase returns` until `--all` (or a checkpoint promotes one to
  `origin='checkpoint'`). The live `pase` view is session-based, so it shows a
  live session even when no checkpoint exists.
- No web UI, notifications, agent orchestration, or autonomous execution.
- Git state is a read-only snapshot (branch, short status, diffstat); full diffs
  never enter prompts. Summaries deliberately ignore git entirely.
- A summary is a model recommendation, not ground truth: `[close]` means the
  conversation looked finished, never that the work was verified. Files with no
  user/assistant prose cannot be summarized and stay `[unsummarized]`.
- `question`/`approval` sessions are never summarized automatically; they stay
  pinned first with `[needs you]`.

### Deliberately deferred (not in this pass)

Documented, not implemented: LLM-proposed work-item association/proposals in
the return view (SPEC §13.6), configurable inbox weights, divergent
`ahead/behind` ranking, git-state-shift-triggered analysis, full subagent
transcript stitching, and automatic LLM grouping / `tool review`.

## Tests

```bash
tlock python3 -m unittest discover -s pase/tests -v
```

`tlock` (a global exclusive lock for heavy suites) is used on this machine so
only one suite runs at a time; it is optional elsewhere:

```bash
python3 -m unittest discover -s pase/tests -v
```

The default run is offline: the LLM is mocked. An opt-in live smoke test talks to
Ollama and skips when it is unreachable:

```bash
tlock env PASE_LLM_LIVE=1 python3 -m unittest discover -s pase/tests -p 'test_llm.py' -v
```

Manual runs should always use a temporary state DB:

```bash
PASE_DB=$(mktemp) python3 -m pase --help
PASE_DB=/tmp/pase-dev.db python3 -m pase checkpoint "next action" --why "why"
PASE_DB=/tmp/pase-dev.db python3 -m pase
PASE_DB=/tmp/pase-dev.db python3 -m pase sync --analyze
```

### Future: respect tlock

Not implemented, deliberately deferred. A future sync/analysis path should check
`tlock --check` and defer LLM work while another heavy test suite holds the lock,
so PASE never competes for memory or CPU with a test run. No config key exists
for this yet and current behavior is unchanged.
