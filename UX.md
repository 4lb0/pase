# PASE live UX (next pass)

## Colours

- Session title in the live list and live preview: kind-specific bold colour
  (`opencode` cyan, `claude` magenta; neutral `TITLE_COLOR` otherwise).
- Project: dim. Status/glyph: existing status colour. Age: dim.
- Badges keep their own colours (`[analyzed]` cyan, `[unanalyzed]` yellow,
  `[checkpoint]` green, `[stale]`/`[legacy]` dim).
- Returns preview/detail titles: `TITLE_COLOR`; section labels dim; `next` value
  green when it comes from a checkpoint, normal otherwise.
- `NO_COLOR` and non-colour terminals: no ANSI, unchanged layout.

## Keys / navigation (live tab)

- The live list re-reads `sessions-ls` once per second (like the `sl` picker):
  status, name, age and order move on their own. This tick never regenerates a
  summary; only the batch worker, `r` or a cached summary change context. Git
  info is reused for ten seconds; `R` clears it.
- `Enter`: jump to the selected session's tmux pane, with the same
  `switch-client`, `select-window`, `select-pane` sequence as `sessions-ls`
  (attach if outside tmux). Do not quit PASE: inside tmux it keeps running in
  its own pane and is still there when you come back; outside tmux it steps out
  of the alternate screen only for the attached client, then restores the TUI.
  If the session has no pane, show a status message instead of exiting.
- `→` / `l`: open the detail (full expansion) for the selected session.
- `←` / `h`: go back. In detail/resume: back to the list. In the list: no-op
  (or switch to the live tab from returns).
- `Esc` / `backspace`: same as left in detail/resume.
- Detail: `Enter` also jumps like `sl`; `←`/`Esc` back; `q` quits.
- `D` (live list/detail): close the selected session's tmux pane. Confirm with
  a second `D` within 5 s; never target PASE's own pane. Refresh the live list
  afterwards. Returns tab: unavailable (status message).
- Returns tab: keep `Enter` = resume briefing for now; `→` opens detail;
  `←` switches to the live tab. Do not break the checkpoint flow.
- Update footer/help text accordingly.

## Automatic analysis

- New config `[live] auto_analyze = true` (default true) and
  `auto_analyze_working = true` for a session with no brief.
- Pending = live sessions with no `session_briefs` row, plus stale briefs
  (latest event > brief `upto_event_id`) whose status is not `working`.
  Do not re-analyze a working session whose brief is stale; wait until it
  stops. A working session with no brief may be analyzed once.
- On `pase tui` start, after the first refresh, kick off a background worker
  (thread with its own DB connection, or a detached `pase analyze --pending`
  process). It must not block drawing or key handling.
- The TUI shows `analyzing N/M` in the status line/header and refreshes the
  live view when a brief is written. `[unanalyzed]` disappears as briefs land.
- On `pase` CLI, do not block: either spawn the same detached worker or show
  the hint. The TUI is the primary automatic path.
- Add `pase analyze --pending`: process pending sessions now (same selection),
  sequential, no work items, with a lock.
- Lock: `<state.db>.brief.lock` (O_EXCL, pid, stale reclaim) shared by the TUI
  worker and `pase analyze`. Skip silently if another analyzer is running.
- Backend unavailable: stop the worker, leave briefs as-is, show a message; do
  not retry in a tight loop.
- Never create work items from automatic analysis.

## Acceptance

- Live list/preview titles are coloured by agent kind; NO_COLOR is clean.
- `Enter` in the live list/detail jumps to the tmux pane like `sl`; `→` enters
  detail; `←`/Esc goes back.
- Opening the TUI with unanalyzed live sessions starts background analysis,
  shows progress, and updates the list/preview without freezing.
- `pase analyze --pending` fills the same briefs and respects the lock.
- Existing 243 tests stay green; add tests for colours, jump/arrow keys,
  pending selection, lock, auto start and TUI refresh.
