# PASE — verification findings to fix

Source: independent verification on 2026-11-30 (temp DBs, real `sessions-ls`,
real Claude/OpenCode data, adversarial fixtures). `SPEC.md` is authoritative.
Fix in this order. Do not weaken existing tests.

## Blockers / majors

### 1. OpenCode late parts / streamed text are lost
- Files: `pase/readers/opencode.py` (cursor query, part fetch), `pase/sync.py` (`INSERT OR IGNORE`).
- Repro: insert an `assistant` `session_message` row with no parts, read once
  (cursor advances), then insert a `text` part; read again -> `[]`. Same when an
  existing text part is updated.
- Why it matters: in the live DB all text parts are created after their
  `session_message` row and 860/1079 are updated later, so a sync during
  streaming loses the assistant text.
- Required: per-session cursor must include message/part `time_updated`; re-read
  affected messages; merge `session_part` text; upsert events (`ON CONFLICT
  (session_key,event_id) DO UPDATE`) instead of `INSERT OR IGNORE`. Add tests
  for (a) part inserted after first read, (b) part text updated.

### 2. Claude `isMeta` harness messages become user prompts
- File: `pase/readers/claude.py` (`_extract`).
- Repro: real session `claude:fe23cf00-...`; last user event is an `isMeta`
  `<agent-message>`; deterministic next action becomes "Continue with: Another
  Claude session sent a message…". 597 `isMeta` entries across 93/101 real
  transcripts.
- Required: skip `isMeta: true` user entries (and `isSidechain: true`, since
  subagent stitching is out of scope). For slash-command wrappers, extract
  `<command-args>` rather than keeping `<command-message>`. Add tests.

### 3. Merged/multi-session items lose the other session's snapshot
- Files: `pase/analysis.py` (`ensure_deterministic_snapshot`, digest builder).
- Repro: A ("fix login") + B ("add docs"), merge B into A, append event to B,
  sync -> `why_goal` becomes B's. A is only in an old snapshot row.
- Required: snapshot is per work item. Preserve the item's original
  `why_goal` (earliest session / explicit `note --why`), take `remaining` from
  the latest session, and include a bounded digest of all sessions in the item
  in the LLM call. Add a regression test.

### 4. Detached/unknown sessions with no snapshot become blank inbox rows
- Files: `pase/sync.py` (analysis trigger/detach), `pase/inbox.py`.
- Repro: sync a `working` session; sync again with discovery `[]`; `pase` shows
  `why: (no goal captured yet)`, `Next action (unknown)`.
- Required: any session with events gets a deterministic snapshot even if it
  never hit `awaiting` (or the item is omitted if no snapshot and not
  awaiting). A detached session is unfinished and should show real context.
  Add a test asserting no blank row.

### 5. Analysis queue starvation
- File: `pase/analysis.py` (`LIMIT 5` before backoff filter).
- Repro: 6 awaiting sessions + endpoint down; S0–S4 fail, S5 has 0 attempts
  and is never considered on the next sync.
- Required: filter backoff in SQL, select up to `limit` eligible rows; add a
  max-attempts/dead-letter (e.g. `status='failed'` after N) so a permanently
  bad row cannot block the queue. Add a test with 6 sessions.

## Minors worth fixing now

- **Placeholder LLM values** (`pase/analysis.py`): `done: "done"`, `"yes"`,
  `"original motivation + objective"`, `"verified progress"`, template echoes
  must not be stored as real content. Extend `PLACEHOLDER_VALUES`, strip
  ANSI/control chars, keep previous value on a bare affirmative. Tests.
- **Config type errors** (`pase/config.py`, `pase/cli.py`): wrong-typed TOML
  (`timeout = "abc"`) must print a clean error and exit 2, not traceback.
- **Newer schema** (`pase/db.py`, `pase/cli.py`): uncaught `RuntimeError` when
  `meta.schema_version` is newer; catch and print a clean error, exit 2.
- **Discovery failure exit code** (`pase/cli.py`): `pase sync` must return
  non-zero when `sessions-ls` fails or returns invalid JSON.
- **OSC ANSI / invalid UTF-8** (`pase/readers/base.py`,
  `pase/readers/claude.py`): strip OSC (`ESC ] … BEL`/ST) and C0 controls; skip
  JSONL lines that are invalid UTF-8 with a warning instead of storing
  replacement characters.
- **Missing uuid collision** (`pase/readers/claude.py`): include the line
  number/offset in the fallback event id.
- **Fuzzy ids** (`pase/db.py`, `pase/cli.py`): destructive commands
  (`done`, `dismiss`, `snooze`, `merge`, `note`, `split`) must require an exact
  id or unique prefix; no `%substring%` match. Ambiguous -> error.
- **`link` re-analysis** (`pase/cli.py`): enqueue analysis after link/unlink.
- **Permissions** (`pase/db.py`): create state dir `0700`, DB `0600`.
- **Missing OpenCode DB** (`pase/readers/opencode.py`, `pase/sync.py`): record
  an issue/warning instead of silence.
- **Git/HTTP hygiene** (`pase/gitinfo.py`, `pase/analysis.py`, `pase/cli.py`):
  strip `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`, `stdin=DEVNULL`; close
  `HTTPError`; clamp `--interval` to >= 0.5s.
- **`[unclear]` display** (`pase/inbox.py`, `pase/cli.py`): show it in the
  inbox/show/resume when set.
- **Test hygiene**: fix `python3 -m unittest pase.tests.test_llm` (module import
  of `helpers`) and close the `HTTPError` causing the ResourceWarning.

## Deferred (document, do not implement in this pass)

- LLM-proposed work-item association / proposals in the inbox (SPEC §13.6).
- Configurable inbox weights.
- Divergent `ahead/behind` ranking.
- Git-state-shift-triggered analysis.
- Full subagent transcript stitching.
- Automatic LLM grouping and `tool review`.

## Acceptance

- `tlock python3 -m unittest discover -s pase/tests -v` green, no warnings.
- New regression tests for every item above.
- `PASE_NO_LLM=1` sync on a temp DB against real `./sessions-ls` still works.
- One live Ollama sync on a temp DB still works.
- Read-only guarantee unchanged (no writes to transcripts/OpenCode DB/git).
- Do not modify `sessions-ls`, `tlock`, `tlock-monitor`, or tests outside
  `pase/`.
