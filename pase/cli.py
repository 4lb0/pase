"""Command line interface for PASE."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time

from . import analysis, checkpoint, db, history, inbox, live, summaries, sync
from .config import ConfigError, load_config, override_backend
from .models import ITEM_ACTIVE, ITEM_DISMISSED, ITEM_DONE


def _log(message: str) -> None:
    print(f"pase: {message}", file=sys.stderr, flush=True)


def _warn(message: str) -> None:
    print(f"pase: warning: {message}", file=sys.stderr, flush=True)


def _common() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--no-sync", action="store_true",
        help="do not run the opportunistic reconciliation pass first",
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    common = _common()
    parser = argparse.ArgumentParser(
        prog="pase",
        description="Pending Agent Session Evaluation: an expanded reading layer "
                    "over the live sessions `sessions-ls` (sl) shows.",
        epilog="With no command, prints the live expanded list. Use `pase "
               "returns` for the checkpoint return list.",
    )
    parser.add_argument("--no-sync", action="store_true",
                        help="skip the opportunistic sync before this command")
    parser.add_argument("--all", action="store_true",
                        help="compatibility: with no command, show the return "
                             "view including legacy/analysis items")
    parser.add_argument("--json", action="store_true",
                        help="print the live expanded list as JSON")
    parser.add_argument(
        "--history", nargs="?", const=20, type=int, default=None,
        metavar="N",
        help="also show the N most recent past sessions (default 20)",
    )
    parser.add_argument("--version", action="version", version="pase 0.1.0")
    sub = parser.add_subparsers(dest="command", metavar="command")

    p = sub.add_parser(
        "checkpoint", parents=[common],
        help="record why / done / remaining and one next action (no LLM)",
    )
    p.add_argument("next_action", help="the one concrete action to resume with")
    p.add_argument("--why", default=None, help="replace Why & Goal")
    p.add_argument("--done", default=None, help="replace verified done")
    p.add_argument("--remaining", default=None, help="replace remaining work")
    p.add_argument("--blocked", action="store_true",
                   help="mark the item as needing a decision")
    p.add_argument("--session", default=None,
                   help="attach a session (kind:id, id, or unique prefix)")
    p.add_argument("--project", default=None,
                   help="project path (default: current directory)")

    p = sub.add_parser(
        "returns", parents=[common],
        help="the checkpoint return list (at most five items)",
    )
    p.add_argument("--all", action="store_true",
                   help="every active item, including legacy/analysis items")
    p.add_argument("--json", action="store_true",
                   help="print the return list as JSON")

    p = sub.add_parser(
        "show", parents=[common],
        help="full summary for a live session or full expansion for a work item",
    )
    p.add_argument("id")

    p = sub.add_parser("resume", parents=[common],
                      help="briefing plus a ready-to-paste continuation prompt")
    p.add_argument("id")
    p.add_argument("--copy", action="store_true", help="copy the prompt to the clipboard")

    p = sub.add_parser("done", parents=[common], help="mark a work item done")
    p.add_argument("id")

    p = sub.add_parser("dismiss", parents=[common], help="hide a work item")
    p.add_argument("id")

    p = sub.add_parser("snooze", parents=[common], help="hide until a duration elapses")
    p.add_argument("id")
    p.add_argument("duration", nargs="?", default="2h",
                   help="30m, 2h, 1d, 1d2h (default 2h)")

    p = sub.add_parser("note", parents=[common], help="append a note or edit Why & Goal")
    p.add_argument("id")
    p.add_argument("text", nargs="?", default="", help="freeform note text")
    p.add_argument("--why", dest="why", default=None,
                   help="replace the Why & Goal shown for this item")

    p = sub.add_parser("link", parents=[common], help="attach a session to a work item")
    p.add_argument("session")
    p.add_argument("id")

    p = sub.add_parser("unlink", parents=[common], help="detach a session (it leaves the inbox)")
    p.add_argument("session")

    p = sub.add_parser("merge", parents=[common], help="merge one item into another")
    p.add_argument("source")
    p.add_argument("target")

    p = sub.add_parser("split", parents=[common], help="move one session into a new item")
    p.add_argument("id")
    p.add_argument("session")

    p = sub.add_parser("sync", parents=[common],
                       help="discover and ingest sessions (no items or LLM)")
    p.add_argument("--watch", action="store_true", help="foreground poller")
    p.add_argument("--interval", type=float, default=None,
                   help="seconds between passes (default 120, minimum 0.5)")
    p.add_argument("--analyze", action="store_true",
                   help="also run the opt-in LLM analysis queue")

    def summary_args(parser) -> None:
        parser.add_argument(
            "--backend", choices=("ollama", "deepseek", "opencode", "pi"),
            default=None, help="override [llm] backend for this run")
        parser.add_argument("--model", default=None,
                            help="override the model for this run")
        parser.add_argument(
            "--session", default=None,
            help="summarize (or refresh) one tracked session (kind:id or id)")
        parser.add_argument(
            "--pending", action="store_true",
            help="summarize the oldest pending live sessions "
                 "([live] summary_batch, default 5); this is the default")
        parser.add_argument(
            "--all", action="store_true",
            help="summarize every pending session (explicit; no batch cap)")
        parser.add_argument(
            "--json", action="store_true", help="emit the report as JSON")
        parser.add_argument(
            "--timeout", type=float, default=None,
            help="per-call timeout in seconds (default [llm] timeout)")

    p = sub.add_parser(
        "summarize", parents=[common],
        help="write conversation-only session summaries (explicit, opt-in)",
        description="Summarize live sessions from user/assistant conversation "
                    "only. Sends a bounded digest to the configured backend: "
                    "api.deepseek.com with --backend deepseek, the pi CLI with "
                    "--backend pi (ephemeral, no session), the OpenCode CLI "
                    "with --backend opencode (each run creates an archived "
                    "session), or local Ollama by default. When pi is installed "
                    "it stands in for the opencode backend. Never creates work "
                    "items.",
    )
    summary_args(p)

    p = sub.add_parser(
        "analyze", parents=[common],
        help="alias for `pase summarize` (kept for muscle memory)",
        description="Alias for `pase summarize`: conversation-only session "
                    "summaries, no work items.",
    )
    summary_args(p)
    p.add_argument("--save", action="store_true",
                   help="compatibility: summaries are always cached")

    sub.add_parser(
        "tui", parents=[common],
        help="interactive full-screen live/returns view (requires a TTY)",
        description="Interactive full-screen view. Opens on the live expanded "
                    "list (like `sl`, with a preview pane); Tab/v switches to "
                    "the checkpoint return list. Enter jumps to the tmux pane, "
                    "→ opens the detail and ← goes back. Missing briefs are "
                    "analyzed in the background. Requires a terminal on stdin "
                    "and stdout; the plain views stay scriptable.",
    )
    return parser


def _strip_global(argv: list[str]) -> tuple[list[str], bool]:
    cleaned: list[str] = []
    no_sync = False
    for arg in argv:
        if arg == "--no-sync":
            no_sync = True
        else:
            cleaned.append(arg)
    return cleaned, no_sync


def _auto_sync(cfg) -> None:
    analyze = cfg.sync_analyze_on_invocation
    try:
        report = sync.run(cfg, analyze=analyze, log=_warn)
    except sync.LockHeld:
        return
    except Exception as exc:  # never block the command on sync
        _warn(f"sync failed: {exc}")
        return
    if analyze and report.get("analysis", {}).get("failed"):
        _warn("some analyses were deferred; they remain queued")


def _print_sync(report: dict) -> None:
    bits = [
        f"{report.get('discovered', 0)} live",
        f"{report.get('new', 0)} new",
        f"{report.get('new_items', 0)} items",
        f"{report.get('events', 0)} events",
        f"{report.get('queued', 0)} queued",
        f"{report.get('detached', 0)} detached",
    ]
    print("sync: " + ", ".join(bits))
    analysis_report = report.get("analysis") or {}
    if analysis_report:
        print(
            "analysis: "
            f"{analysis_report.get('done', 0)} done, "
            f"{analysis_report.get('failed', 0)} deferred, "
            f"{analysis_report.get('skipped', 0)} skipped"
        )


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    raw, no_sync = _strip_global(raw)
    parser = build_parser()
    args = parser.parse_args(raw)
    # `pase` (no command) is the live expanded list. Keep `pase --all` as a
    # compatibility door to the old return list; the documented spelling is
    # `pase returns --all`.
    command = args.command or (
        "returns_all" if getattr(args, "all", False) else "live"
    )

    if command == "tui":
        from . import tui

        if not tui.is_interactive():
            print(f"pase: {tui.TTY_MESSAGE}", file=sys.stderr)
            return 2

    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"pase: error: {exc}", file=sys.stderr)
        return 2

    # Per-run overrides must also apply to the opportunistic sync that runs
    # before `pase analyze`, not only to the explicit pass.
    if command in ("analyze", "summarize"):
        try:
            override_backend(
                cfg, getattr(args, "backend", None),
                getattr(args, "model", None),
            )
        except ConfigError as exc:
            _warn(str(exc))
            return 2
        if getattr(args, "timeout", None) is not None:
            cfg.llm_timeout = max(0.1, float(args.timeout))

    if command not in ("sync", "tui") and not no_sync:
        _auto_sync(cfg)

    try:
        conn = db.open_db(cfg.db_path)
    except db.SchemaError as exc:
        print(f"pase: error: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        _warn(f"cannot open state DB {cfg.db_path}: {exc}")
        return 1

    try:
        if command == "live":
            history_limit = getattr(args, "history", None)
            if history_limit is not None:
                try:
                    past = history.discover(cfg)
                except Exception:
                    past = []
                views = live.build(
                    conn, cfg, past=past, history_page=0,
                    history_page_size=max(1, int(history_limit)),
                    history_fill=False,
                )
            else:
                views = live.build(conn, cfg)
            if getattr(args, "json", False):
                print(json.dumps(
                    live.views_json(views), indent=2, ensure_ascii=False,
                ))
            else:
                print(live.render(views))
            return 0
        if command in ("returns", "returns_all"):
            show_all = bool(
                getattr(args, "all", False) or command == "returns_all"
            )
            if getattr(args, "json", False):
                print(json.dumps(
                    inbox.views_json(conn, cfg, show_all=show_all),
                    indent=2, ensure_ascii=False,
                ))
            else:
                print(inbox.render_inbox(conn, cfg, show_all=show_all))
            return 0
        if command == "checkpoint":
            return _checkpoint(conn, cfg, args)
        if command == "show":
            session = db.resolve_session(conn, args.id)
            if session is not None:
                text = live.render_session_show(conn, cfg, session)
                print(live.colour_session_document(
                    text, color=live.stdout_color()
                ))
                return 0
            if db.resolve_item(conn, args.id) is None:
                _warn(f"no such live session or work item: {args.id}")
                return 1
            print(inbox.render_show(conn, args.id, cfg))
            return 0
        if command == "resume":
            item = db.resolve_item(conn, args.id)
            if item is None:
                _warn(f"no such work item: {args.id}")
                return 1
            print(inbox.render_resume(conn, args.id, cfg))
            if args.copy:
                view = inbox.build_view(conn, item, time.time())
                if view is not None:
                    ok, message = inbox.copy_text(inbox.continuation_prompt(view))
                    print(f"pase: {message}", file=sys.stderr)
                    if not ok:
                        return 1
            return 0
        if command == "done":
            return _set_status(conn, args.id, ITEM_DONE, "done")
        if command == "dismiss":
            return _set_status(conn, args.id, ITEM_DISMISSED, "dismissed")
        if command == "snooze":
            return _snooze(conn, args.id, args.duration)
        if command == "note":
            return _note(conn, args.id, args.text, args.why)
        if command == "link":
            return _link(conn, cfg, args.session, args.id)
        if command == "unlink":
            return _unlink(conn, cfg, args.session)
        if command == "merge":
            return _merge(conn, cfg, args.source, args.target)
        if command == "split":
            return _split(conn, cfg, args.id, args.session)
        if command == "sync":
            analyze = bool(
                args.analyze or getattr(cfg, "sync_auto_analyze", False)
            )
            return _sync(cfg, args.watch, args.interval, analyze=analyze)
        if command in ("analyze", "summarize"):
            return _summarize(conn, cfg, args)
        if command == "tui":
            from . import tui

            return tui.run(cfg, conn)
        parser.error(f"unknown command: {command}")
        return 2
    finally:
        conn.close()


def _checkpoint(conn, cfg, args) -> int:
    try:
        result = checkpoint.record(
            conn,
            cfg,
            args.next_action,
            why=args.why,
            done=args.done,
            remaining=args.remaining,
            blocked=args.blocked,
            session_ref=args.session,
            project_path=args.project,
        )
    except checkpoint.CheckpointError as exc:
        _warn(str(exc))
        return 2
    except Exception as exc:
        _warn(f"checkpoint failed: {exc}")
        return 1
    if args.session and result["session"] is None:
        _warn(f"session not found: {args.session}")
    print(checkpoint.format_result(result))
    return 0


def _set_status(conn, item_id: str, status: str, verb: str) -> int:
    item = db.resolve_item(conn, item_id)
    if item is None:
        _warn(f"no such work item: {item_id}")
        return 1
    conn.execute(
        "UPDATE work_items SET status=?, snoozed_until=NULL, updated_at=? WHERE id=?",
        (status, db.now(), item["id"]),
    )
    conn.execute(
        "UPDATE analysis_queue SET status='skipped', last_error='item closed', "
        "updated_at=? WHERE work_item_id=? AND status='pending'",
        (db.now(), item["id"]),
    )
    db.log_action(conn, verb, item["id"])
    conn.commit()
    print(f"{item['id']} {verb}")
    return 0


def _snooze(conn, item_id: str, duration: str) -> int:
    item = db.resolve_item(conn, item_id)
    if item is None:
        _warn(f"no such work item: {item_id}")
        return 1
    try:
        seconds = inbox.parse_duration(duration)
    except ValueError as exc:
        _warn(str(exc))
        return 2
    until = db.now() + seconds
    conn.execute(
        "UPDATE work_items SET snoozed_until=?, updated_at=? WHERE id=?",
        (until, db.now(), item["id"]),
    )
    db.log_action(conn, "snoozed", item["id"], detail=duration)
    conn.commit()
    print(
        f"{item['id']} snoozed until "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}"
    )
    return 0


def _note(conn, item_id: str, text: str, why: str | None) -> int:
    item = db.resolve_item(conn, item_id)
    if item is None:
        _warn(f"no such work item: {item_id}")
        return 1
    if not text and why is None:
        _warn("nothing to do: pass a note, --why, or both")
        return 2
    changed = False
    if text:
        stamp = time.strftime("%Y-%m-%d %H:%M")
        line = f"{stamp} {text.strip()}"
        note = (item["note"] or "").strip()
        note = f"{note}\n{line}" if note else line
        conn.execute(
            "UPDATE work_items SET note=?, updated_at=? WHERE id=?",
            (note, db.now(), item["id"]),
        )
        db.log_action(conn, "note", item["id"], detail=text.strip()[:500])
        changed = True
    if why is not None:
        conn.execute(
            "UPDATE work_items SET why_goal=?, updated_at=? WHERE id=?",
            (why.strip(), db.now(), item["id"]),
        )
        db.log_action(conn, "why_goal", item["id"], detail=why.strip()[:500])
        changed = True
    conn.commit()
    if changed:
        print(f"{item['id']} updated")
    return 0


def _session_max_event(conn, session_key: str) -> int:
    row = conn.execute(
        "SELECT MAX(id) AS m FROM events WHERE session_key=?", (session_key,)
    ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def _link(conn, cfg, session_ref: str, item_id: str) -> int:
    session = db.resolve_session(conn, session_ref)
    if session is None:
        _warn(f"no such session: {session_ref}")
        return 1
    item = db.resolve_item(conn, item_id)
    if item is None:
        _warn(f"no such work item: {item_id}")
        return 1
    if item["status"] != ITEM_ACTIVE or item["merged_into"]:
        _warn(f"{item['id']} is {item['status']}; cannot link into it")
        return 1
    conn.execute(
        "UPDATE sessions SET work_item_id=?, updated_at=? WHERE key=?",
        (item["id"], db.now(), session["key"]),
    )
    conn.execute(
        "UPDATE analysis_queue SET work_item_id=? WHERE session_key=? AND status='pending'",
        (item["id"], session["key"]),
    )
    db.touch_item(conn, item["id"])
    db.log_action(conn, "linked", item["id"], session["key"])
    conn.commit()

    upto = _session_max_event(conn, session["key"])
    analysis.enqueue(conn, session["key"], item["id"], "link", upto)
    analysis.ensure_deterministic_snapshot(
        conn, cfg, session["key"], item["id"], upto
    )
    print(f"{session['key']} linked to {item['id']}")
    return 0


def _unlink(conn, cfg, session_ref: str) -> int:
    session = db.resolve_session(conn, session_ref)
    if session is None:
        _warn(f"no such session: {session_ref}")
        return 1
    old_item = session["work_item_id"]
    conn.execute(
        "UPDATE sessions SET work_item_id=NULL, updated_at=? WHERE key=?",
        (db.now(), session["key"]),
    )
    conn.execute(
        "UPDATE analysis_queue SET status='skipped', last_error='session unlinked', "
        "updated_at=? WHERE session_key=? AND status='pending'",
        (db.now(), session["key"]),
    )
    db.log_action(conn, "unlinked", old_item, session["key"])
    conn.commit()

    # The item's snapshot must be rebuilt without the detached session. Queue
    # whichever remaining session still belongs to it (analysis is per session).
    if old_item:
        remaining = conn.execute(
            "SELECT key FROM sessions WHERE work_item_id=? "
            "ORDER BY COALESCE(last_activity, last_seen, 0) DESC LIMIT 1",
            (old_item,),
        ).fetchone()
        if remaining is not None:
            upto = _session_max_event(conn, remaining["key"])
            analysis.enqueue(conn, remaining["key"], old_item, "unlink", upto)
    print(f"{session['key']} unlinked" + (f" from {old_item}" if old_item else ""))
    return 0


def _merge(conn, cfg, source_ref: str, target_ref: str) -> int:
    source = db.resolve_item(conn, source_ref)
    target = db.resolve_item(conn, target_ref)
    if source is None or target is None:
        _warn("both work items must exist")
        return 1
    if source["id"] == target["id"]:
        _warn("cannot merge an item into itself")
        return 2
    if target["status"] != ITEM_ACTIVE or target["merged_into"]:
        _warn(f"{target['id']} is not an active item")
        return 1
    # Remember where the target came from before its history is mixed with the
    # source. This is the item's original intent and must survive the merge.
    target_why = (target["why_goal"] or "").strip()
    if not target_why:
        target_snap = db.latest_snapshot(conn, target["id"])
        if target_snap is not None:
            target_why = (target_snap["why_goal"] or "").strip()
    sessions = conn.execute(
        "SELECT key, COALESCE(last_activity, last_seen, 0) AS activity "
        "FROM sessions WHERE work_item_id=? ORDER BY activity DESC",
        (source["id"],),
    ).fetchall()
    conn.execute(
        "UPDATE sessions SET work_item_id=? WHERE work_item_id=?",
        (target["id"], source["id"]),
    )
    conn.execute(
        "UPDATE snapshots SET work_item_id=? WHERE work_item_id=?",
        (target["id"], source["id"]),
    )
    conn.execute(
        "UPDATE analysis_queue SET work_item_id=? WHERE work_item_id=?",
        (target["id"], source["id"]),
    )
    if target_why and not (target["why_goal"] or "").strip():
        conn.execute(
            "UPDATE work_items SET why_goal=?, updated_at=? WHERE id=?",
            (target_why, db.now(), target["id"]),
        )
    conn.execute(
        "UPDATE work_items SET merged_into=?, snoozed_until=NULL, updated_at=? WHERE id=?",
        (target["id"], db.now(), source["id"]),
    )
    db.touch_item(conn, target["id"])
    db.log_action(conn, "merged", target["id"], source["id"])
    conn.commit()

    # Rebuild the item-level snapshot now: the target must keep its own
    # original Why & Goal, not inherit the last session that was merged in.
    newest = sessions[0]["key"] if sessions else None
    upto = 0
    for session in sessions:
        key = session["key"]
        key_upto = _session_max_event(conn, key)
        upto = max(upto, key_upto)
        analysis.enqueue(conn, key, target["id"], "merge", key_upto)
    if newest is not None:
        analysis.ensure_deterministic_snapshot(
            conn, cfg, newest, target["id"], upto, force=True
        )
    print(f"{source['id']} merged into {target['id']} ({len(sessions)} sessions moved)")
    return 0


def _split(conn, cfg, item_id: str, session_ref: str) -> int:
    item = db.resolve_item(conn, item_id)
    if item is None:
        _warn(f"no such work item: {item_id}")
        return 1
    session = db.resolve_session(conn, session_ref)
    if session is None:
        _warn(f"no such session: {session_ref}")
        return 1
    if session["work_item_id"] != item["id"]:
        _warn(f"{session['key']} is not attached to {item['id']}")
        return 1
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE work_item_id=?", (item["id"],)
    ).fetchone()["n"]
    if int(count) < 2:
        _warn(f"{item['id']} has only one session; nothing to split")
        return 1
    new_item = db.create_work_item(conn)
    conn.execute(
        "UPDATE sessions SET work_item_id=?, updated_at=? WHERE key=?",
        (new_item, db.now(), session["key"]),
    )
    conn.execute(
        "UPDATE analysis_queue SET work_item_id=? WHERE session_key=? AND status='pending'",
        (new_item, session["key"]),
    )
    db.touch_item(conn, item["id"])
    db.log_action(conn, "split", new_item, f"{item['id']}:{session['key']}")
    conn.commit()

    latest = conn.execute(
        "SELECT MAX(id) AS m FROM events WHERE session_key=?", (session["key"],)
    ).fetchone()
    upto = int(latest["m"] or 0) if latest is not None else 0
    analysis.ensure_deterministic_snapshot(conn, cfg, session["key"], new_item, upto)
    print(f"{session['key']} split from {item['id']} into {new_item}")
    return 0


def _summary_json(cfg, payloads: list[dict], total: int, failed: int,
                  stopped: bool) -> None:
    try:
        backend = analysis.effective_backend(cfg)
    except analysis.LLMUnavailable:
        backend = cfg.llm_backend
    print(json.dumps({
        "backend": backend,
        "model": cfg.llm_model,
        "pending": total,
        "count": sum(1 for payload in payloads if not payload.get("error")),
        "failed": failed,
        "stopped": stopped,
        "sessions": payloads,
    }, indent=2, ensure_ascii=False))


def _summarize(conn, cfg, args) -> int:
    """Write conversation-only summaries; ``pase analyze`` is an alias.

    Every path takes the shared ``<state.db>.brief.lock`` so the CLI and the
    TUI worker never overlap. Nothing here creates a work item or a snapshot.
    """
    as_json = bool(getattr(args, "json", False))
    session_ref = getattr(args, "session", None)

    if session_ref:
        row = db.resolve_session(conn, session_ref)
        if row is None:
            _warn(f"no such session: {session_ref}")
            return 1
        if not (row["session_id"] or "").strip():
            _warn(f"skipping {row['key']}: session has no session_id")
            return 1
        try:
            with live.BriefLock(cfg):
                analysis.preflight(cfg)
                summary = summaries.summarize_session(conn, cfg, row)
                live.cache_summary(conn, row, summary)
        except sync.LockHeld:
            # The TUI worker owns the lock: do nothing, like --pending.
            return 0
        except (analysis.LLMUnavailable, analysis.LLMInvalid) as exc:
            payload = live.summary_payload(row, error=str(exc))
            if as_json:
                _summary_json(cfg, [payload], 1, 1, False)
            else:
                print(live.render_result(payload))
            _warn(f"{row['key']}: {exc}")
            return 1
        except Exception as exc:
            payload = live.summary_payload(
                row, error=f"unexpected: {exc}"
            )
            if as_json:
                _summary_json(cfg, [payload], 1, 1, False)
            else:
                print(live.render_result(payload))
            _warn(f"{row['key']}: summary failed: {exc}")
            return 1
        payload = live.summary_payload(row, summary, cached=True)
        if as_json:
            _summary_json(cfg, [payload], 1, 0, False)
        else:
            print(live.render_result(payload))
        return 0

    # ``--all`` is the explicit no-cap path; the default and ``--pending`` are
    # the same oldest-first batch of ``[live] summary_batch`` sessions.
    limit = 0 if bool(getattr(args, "all", False)) else None
    try:
        report = live.summarize_pending(conn, cfg, limit=limit)
    except sync.LockHeld:
        return 0

    results = report.get("results") or []
    payloads: list[dict] = []
    failures = 0
    stopped = bool(
        report.get("backend_unavailable") or report.get("stopped")
    )
    for result in results:
        session = result["session"]
        error = result.get("error")
        if error is not None:
            failures += 1
            payload = live.summary_payload(session, error=error)
            payloads.append(payload)
            if not as_json:
                print(live.render_result(payload))
            _warn(f"{session['key']}: {error}")
            continue
        payload = live.summary_payload(
            session, result["summary"], cached=True
        )
        payloads.append(payload)
        if not as_json:
            print(live.render_result(payload))

    if report.get("error") and not payloads:
        _warn(str(report["error"]))
    elif report.get("backend_unavailable"):
        _warn(str(report.get("error") or "backend unavailable"))

    if as_json:
        _summary_json(
            cfg, payloads, int(report.get("total") or 0), failures, stopped
        )
    elif not results:
        print("No pending sessions to summarize.")

    if report.get("backend_unavailable"):
        return 1
    return 1 if results and failures == len(results) else 0


def _sync(cfg, watch: bool, interval: int | None,
          analyze: bool = False) -> int:
    interval = max(0.5, float(interval if interval is not None
                               else cfg.watch_interval))
    if not watch:
        try:
            report = sync.run(cfg, analyze=analyze, log=_warn)
        except sync.LockHeld as exc:
            _warn(str(exc))
            return 1
        _print_sync(report)
        if report.get("discovery_failed"):
            for error in report["errors"]:
                _warn(error)
            return 1
        return 0

    print(f"pase: watching every {interval:g}s (Ctrl-C to stop)", file=sys.stderr)
    try:
        while True:
            try:
                report = sync.run(cfg, analyze=analyze, log=_warn)
                _print_sync(report)
            except sync.LockHeld:
                print("sync: another pass is running, skipping", flush=True)
            except Exception as exc:
                _warn(f"sync failed: {exc}")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("", file=sys.stderr)
        return 0
