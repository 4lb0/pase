# PASE session summaries

A summary is a handoff note for a live session, written from the **conversation
only** (user + assistant text). It answers:

1. **What was I doing?**
2. **Can I close this?** (a recommendation, not just evidence)
3. **If not, what is the next step?**

Tools, command output, file contents and git state are excluded from the
summary and from the prompt. Git is not shown as close evidence.

## Output shape

```
opencode  izar        awaiting  2h   22 domains → iz.ar apps          [keep]
What:  You were turning the 22 nginx landings into iz.ar apps with custom domains.
Story: You rolled them out one by one, validated 21 over HTTPS, made ab.ar a
       redirect, committed the report, and revoked the temporary token. sw.ar
       was still building when the session stopped.
Close: Not yet — sw.ar is unconfirmed and the final 22-domain check has not run.
Next:  tail sw-ar.log, finish the sw.ar deploy, then curl https://sw.ar/.
```

- 6–10 lines for a short conversation, 10–15 for a long one.
- The **title** replaces the agent-generated title in the live list and detail.
- The list shows the human title + `[close]` / `[keep]` / `[needs you]`; the
  preview/detail shows the full What/Story/Close/Next.
- `What` is 2–3 sentences, `Story` 4–8 sentences, `Close` one sentence,
  `Next` one concrete step (empty when safe to close).

## Blocked sessions

`question` and `approval` sessions are pinned to the top of the live list with
`[needs you]`; they are **not** summarized automatically. Summaries must never
hide or delay an interactive prompt.

## Queue / cache

- Only live sessions with **no summary** are queued. Exclude blocked sessions.
- Order: **least recent activity first** (`last_activity` ascending).
- Process at most **5** per TUI/CLI open (`[live] summary_batch = 5`); save each
  and continue the rest on the next open.
- Show progress in the header/status line: `summarizing 3/5 · <project> ·
  <title>`; refresh the row when its summary lands.
- Summaries are cached in `session_summaries`; a newer event marks the summary
  `[stale]` but does not auto-regenerate it. `r` re-summarizes the selected
  session.
- `pase summarize --pending` runs the same batch from the CLI. `pase analyze`
  remains as an alias.

## Storage

New table `session_summaries`:

```
session_key TEXT PRIMARY KEY,
title TEXT,
what TEXT,
story TEXT,
close_verdict TEXT,   -- safe_to_close | keep_open | needs_user
close_reason TEXT,
next_action TEXT,
source TEXT,          -- llm
model TEXT,
upto_event_id INTEGER,
created_at INTEGER,
updated_at INTEGER
```

Older `session_briefs` rows are legacy; the live view reads summaries only
(fallback to the deterministic why/last while unsummarized).

## Prompt / digest

- Build a conversation-only digest from events with `kind in (user, assistant)`;
  drop tools, tool results, commands, file contents, base64, ANSI and repeated
  boilerplate. Keep the first user prompt and the recent tail.
- Use a larger summary budget than the 6k tool-heavy digest (e.g. 24k chars).
  For longer conversations, chunk the conversation and map-reduce: summarize
  each chunk, then produce the final JSON from the chunk summaries + latest
  messages. Cap the number of chunks sensibly and note truncation.
- Prompt asks for strict JSON:
  `title`, `what`, `story`, `close_verdict`, `close_reason`, `next_action`.
- Close must be conservative: `safe_to_close` only if the conversation clearly
  ended and the assistant's last conclusion is complete; otherwise `keep_open`
  and a next step. Never claim close based on tools or git.
- Reuse the existing backend selector (opencode / deepseek / ollama), preflight,
  retry-once, coercion and placeholder rejection. No work items.

## UI

- Live list: human title, close badge, status/age/project/kind; blocked pinned
  first with `[needs you]`.
- Preview/detail: What / Story / Close / Next + session key/transcript/tmux.
  Remove `Last events` tool dumps and `Git` from the human-facing detail; the
  summary is conversation-only.
- The plain `pase` CLI shows a compact one-line `What` + close badge under the
  row; `pase show <session>` prints the full summary.
- `NO_COLOR` and non-TTY behavior unchanged.

## Acceptance

- Open PASE with 19 live sessions, no summaries: the 5 least recently active
  (excluding question/approval) are summarized sequentially, progress visible,
  each row updates in place, and the rest remain queued.
- A blocked session is at the top with `[needs you]` and no summary call.
- Reopening PASE continues with the next 5; completed summaries are not re-run.
- `pase show <session>` prints title/What/Story/Close/Next, no tools/git.
- `r` refreshes one summary; stale summaries are marked but not auto-rerun.
- No work items created; cache only.
- Full suite green under `tlock`, temp DBs only.
