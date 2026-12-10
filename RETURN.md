# PASE v2 — the return model

The purpose is narrow: **make returning to unfinished work cheap.**

PASE is a cache of intent, not a session monitor and not a task manager. When
you come back after hours or days, it restores in under a minute:

1. **Why did I start this?**
2. **What is actually done?** (git/tests, not the agent's claim)
3. **What is the one next action?**

Then `pase resume` gives you a paste-ready continuation prompt and the tmux
jump. Success = recognise the right 3–5 things and resume one without reading a
transcript. If the inbox needs triage, it failed.

## The change

The current build creates a work item for every session and mines transcripts
after the fact. That is the noise. v2 flips it:

- **Only a deliberate checkpoint creates an item.** No checkpoint, no item.
- **The checkpoint is the primary input.** The user supplies the next action;
  the tool does not guess it from the last message.
- **The default view is a short return list**, at most 5 items.
- **Sessions are evidence**, attached to an item; they never create one.
- **Git is ground truth** for done/dirty. The LLM is optional polish, never the
  source of the next action.

## CLI

```
pase checkpoint "<next action>" [--why TEXT] [--done TEXT] [--remaining TEXT]
                                [--blocked] [--session REF] [--project PATH]
pase                      # return view: at most 5 checkpointed items
pase --all                # every active item, including legacy/session items
pase --json
pase show <id>
pase resume <id> [--copy]
pase done|dismiss|snooze|note ...
pase sync                 # attach/update sessions + cursors, no LLM by default
pase tui                  # optional interactive view
```

### `pase checkpoint`

- Required: one concrete next action.
- Attach, in order:
  1. `--session kind:id` / bare id when given;
  2. the session in `$TMUX_PANE` (via sessions-ls), if it is already attached to
     an item;
  3. the most recent active checkpointed item whose project/cwd matches;
  4. otherwise create a new item.
- `--why` replaces the item's Why & Goal. Without it, keep the existing why;
  for a new item infer the first user prompt if available, else mark `[unclear]`.
- `--done` / `--remaining` update those fields; omitted fields keep their
  previous value.
- `--blocked` marks the item as needing a decision.
- Always capture read-only git state (cwd, branch, dirty, diff stat) at
  checkpoint time.
- Write an append-only snapshot with `source = 'user'`. Never call the LLM.
- Print the item id, project, and the next action, plus `pase resume <id>`.

## Defaults and configuration

```
[inbox]
only_checkpointed = true   # hide items created by the old session auto-flow
max_rows = 5               # return view cap; --all overrides
hide_working = true

[sync]
auto_items = false         # sync never creates work items
auto_analyze = false       # explicit `pase sync` does not call the LLM
```

- Legacy items (created by the old auto-flow) stay in the DB but are hidden
  from the default view; `pase --all` shows them with a `[legacy]` badge.
- The LLM/analysis queue remains available for opt-in use
  (`analyze_on_invocation`, `pase sync --analyze`, or a future `pase polish`),
  but is not on the checkpoint path.
- `pase sync` still discovers sessions and ingests transcript deltas so
  `resume` can reference them; it just does not create items or analyze.

## Return view

At most 5 items, most recent user checkpoint first, then dirty, then activity.
Each item is compact:

```
w_ab12cd  all1        2h  ●  why: correr los tests del front
                            next: arreglar el mock de auth y volver a correr vitest
```

- Include `[blocked]`, `[unclear]`, `[legacy]`, `[stale]` badges only when true.
- Show a dirty/git marker when the repo has uncommitted changes.
- Empty state: "No checkpoints yet. Run `pase checkpoint '<next action>'` when
  you stop working." Do not fall back to session items.
- `pase --all` shows everything active, with the same compact format.

## TUI (visual language = sessions-ls)

The TUI must look like `sessions-ls`, not like a generic list. Reuse its visual
primitives and layout discipline:

- alternate screen, raw mode, hide cursor, width `width - 1`, `\x1b[K` per row;
- header: `pase   5 items · 2 dirty · 1 blocked        updated HH:MM:SS`;
- dim rule; status colours; selected row inverse; `NO_COLOR` disables colour
  and uses `>` as the marker;
- one-line list rows + a **preview pane** for the selected item:
  - row: hotkey, cursor, glyph, project, why (truncated), age, badges;
  - preview: why, verified done/git, remaining, next action, sessions,
    `pase resume <id>`;
- footer hints, `/` search (accent/case-insensitive, AND terms), `↑↓`/`jk`,
  `g/G`, `1`…`0`, `Enter` resume, `r` detail, `c` copy, `S` sync (no LLM),
  `R` refresh, `?` help, `q` quit;
- narrow terminals: drop badge/age columns first, then the preview; never wrap
  a list row or write the last column.

## Acceptance

- `pase checkpoint "next"` from a repo creates one item and it is the only row
  in the default view.
- A session that goes `awaiting` without a checkpoint never appears.
- The default view is capped at 5; `--all` shows legacy items.
- `resume` prints why, done, remaining, next action, git, sessions, prompt.
- TUI matches sessions-ls' header/colour/selection/footer language and has a
  preview pane.
- Existing readers/resume/sync tests keep passing; old auto-flow tests set the
  legacy config explicitly instead of being deleted.
- Full suite green under `tlock`, temp DBs only, no real state touched.
