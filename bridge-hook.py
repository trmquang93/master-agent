#!/usr/bin/env python3
"""Harness hooks for master sessions: the bookkeeping the master used to do from memory.

Usage (installed by `bridge.py hooks install`): bridge-hook.py <event>, the hook JSON on stdin.
  session-start   SessionStart: heartbeat, then the focus state and the next steps as context
  prompt          UserPromptSubmit: a stale-watch warning and a one-line memory reminder
  pre-tool        PreToolUse: guards (start_session brief, master edits, git commit/push, builds)
  post-tool       PostToolUse: start_session -> own the worker; list_sessions -> cache, prune,
                  record PRs and worktrees, READ lines; get_session -> worktree, branch, PR;
                  archive_session -> retire the worker and its claims
  wait            Stop with asyncRewake: background waiter; exits 2 with the lines to act on
                  (wakes the idle master), 0 when there is nothing to watch

Isolation (every event): only a session listed in <bridge home>/masters.json that still holds its
focus gets any output. Every other session, a missing host id, BRIDGE_HOOKS=off, the file
<bridge home>/hooks-off, a busy lock or any error: exit 0 and print nothing. Never `allow`/`ask`,
never `continue: false`; Bash input is never rewritten.
"""
import json
import os
import sys

HOST = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
REGISTRY = os.environ.get("BRIDGE_REGISTRY") or os.path.expanduser("~/.claude/session-bridge/bridges.json")
HOME = os.path.dirname(REGISTRY)


def master_notes():
    """Gate 1, before any bridge import: the notes folder when this session is a listed master."""
    if not HOST or os.environ.get("BRIDGE_HOOKS") == "off" or os.path.exists(os.path.join(HOME, "hooks-off")):
        return None
    try:
        with open(os.path.join(HOME, "masters.json")) as f:
            notes = json.load(f).get(HOST)
    except (OSError, ValueError, AttributeError):
        return None
    return notes if isinstance(notes, str) and notes else None


NOTES = master_notes()
if not NOTES:
    sys.exit(0)

import contextlib  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import reports  # noqa: E402

LOCK_WAIT_S = 2
SESSION_ID = re.compile(r"\blocal_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
TOOLS = {
    "start": "mcp__ccd_session__start_session",
    "list": "mcp__ccd_session_mgmt__list_sessions",
    "get": "mcp__ccd_session_mgmt__get_session",
    "archive": "mcp__ccd_session_mgmt__archive_session",
}


# -- helpers -------------------------------------------------------------------
def text_of(response):
    """MCP results arrive as a list of content blocks; plain strings and dicts are accepted too."""
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "\n".join(b.get("text", "") for b in response if isinstance(b, dict))
    if isinstance(response, dict):
        return response.get("text") if isinstance(response.get("text"), str) else json.dumps(response)
    return ""


def json_of(response):
    try:
        return json.loads(text_of(response))
    except (TypeError, ValueError):
        return None


@contextlib.contextmanager
def my_focus():
    """(records, my record) under the focus lock; gate 2: None when this session no longer holds it."""
    with common.locked(os.path.join(NOTES, "state", "focus.lock"), timeout=LOCK_WAIT_S):
        records = focus.load_all(NOTES)
        yield records, focus.held_by(records, HOST)


def quietly(func, *args):
    """Run a focus.py helper that prints; return its lines instead."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        func(*args)
    return [line for line in buffer.getvalue().splitlines() if line]


def worker_of(mine, sid):
    return next((w for w in mine["workers"] if w["id"] == sid), None)


def note_row(mine, row):
    """Record what a session row says about an owned worker: worktree, branch, PR. True if changed."""
    worker = worker_of(mine, row.get("sessionId"))
    if not worker:
        return False
    before = json.dumps(worker, sort_keys=True)
    tree = row.get("worktreePath") or ""
    if not tree and row.get("branch") and row.get("cwd"):
        cwd = os.path.realpath(row["cwd"])
        if cwd != os.path.realpath(common.ensure_config(NOTES)["repo"]):
            tree = cwd
    if tree:
        worker["worktree"] = tree
    if row.get("branch"):
        worker["branch"] = row["branch"]
    if isinstance(row.get("prNumber"), int) and row["prNumber"] not in worker["prs"]:
        worker["prs"] = sorted(worker["prs"] + [row["prNumber"]])
    return json.dumps(worker, sort_keys=True) != before


# -- post-tool -----------------------------------------------------------------
def after_start(payload):
    found = SESSION_ID.findall(text_of(payload.get("tool_response")))
    sid = next((s for s in found if s != HOST), None)
    if not sid or not text_of(payload.get("tool_response")).startswith("Started session"):
        return []
    given = payload.get("tool_input") or {}
    name = given.get("name") or given.get("title") or ""
    with my_focus() as (records, mine):
        if not mine:
            return []
        other = focus.owner_of(records, sid)
        if other and other is not mine:
            return []
        worker = worker_of(mine, sid)
        new = worker is None
        if new:
            worker = {"id": sid, "name": name, "worktree": "", "branch": "", "prs": [],
                      "app": mine["session"].get("app")}
            mine["workers"].append(worker)
        for claim in mine["claims"]:  # claimed by name before the session existed
            if name and claim["name"] == name and not claim["worker"]:
                claim["worker"] = sid
        focus.save(NOTES, mine)
        lines = [f"OWNED\t{sid}\t{name}\t(recorded by the hook: no focus.py own needed)"]
        if new:
            lines += quietly(focus.deliver_early_stop, NOTES, records, mine, sid)
    return lines


def after_list(payload):
    rows = json_of(payload.get("tool_response"))
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict) and r.get("sessionId")]
    common.save_sessions(NOTES, rows)
    lines = []
    with my_focus() as (records, mine):
        if not mine:
            return []
        listed = {r["sessionId"]: bool(r.get("isArchived")) for r in rows}
        gone = focus.prune(mine, listed)
        changed = any([note_row(mine, r) for r in rows])
        unread, running = reports.unread(NOTES, mine, rows)
        if gone or changed:
            focus.save(NOTES, mine)
    lines += [f"PRUNED\t{w['id']}\t{w['name']}\t(archived: removed from the focus by the hook)" for w in gone]
    if unread:
        lines += unread + ["do: READ = that worker ended a turn you have not read: read its latest turn and act"]
    return lines


def after_get(payload):
    row = json_of(payload.get("tool_response"))
    if not isinstance(row, dict):
        return []
    with my_focus() as (records, mine):
        if mine and note_row(mine, row):
            focus.save(NOTES, mine)
    return []


def after_archive(payload):
    sid = (payload.get("tool_input") or {}).get("session_id", "")
    if not text_of(payload.get("tool_response")).startswith("Archived session") or not sid.startswith("local_"):
        return []
    with my_focus() as (records, mine):
        worker = worker_of(mine, sid) if mine else None
        if not worker:
            return []
        focus.retire(mine, worker)
        focus.save(NOTES, mine)
    return [f"REMOVED\t{sid}\t{worker['name']}\t(archived: worker and claims released by the hook)"]


AFTER = {TOOLS["start"]: after_start, TOOLS["list"]: after_list, TOOLS["get"]: after_get,
         TOOLS["archive"]: after_archive}


def post_tool(payload):
    handler = AFTER.get(payload.get("tool_name"))
    lines = handler(payload) if handler else []
    return context("PostToolUse", lines)


# -- output ----------------------------------------------------------------------
def context(event, lines):
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n".join(lines)}}


HANDLERS = {"post-tool": post_tool}


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    handler = HANDLERS.get(event)
    if not handler:
        return 0
    try:
        payload = json.load(sys.stdin)
        result = handler(payload)
    except Exception:  # a broken hook must never get in a session's way
        return 0
    if isinstance(result, dict):
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
