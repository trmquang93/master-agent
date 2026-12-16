#!/usr/bin/env python3
"""Harness hooks for master sessions: the bookkeeping the master used to do from memory.

Usage (installed by `bridge.py hooks install`): bridge-hook.py <event>, the hook JSON on stdin.
  session-start   SessionStart: heartbeat, then the focus state and the next steps as context
  prompt          UserPromptSubmit: a stale-watch warning and a one-line memory reminder
  pre-tool        PreToolUse: guards (start_session brief, master edits, git writes, builds; archive or delete of
                  a planning session whose plan is not approved). A worktree start needs `Plan: <approved file>`,
                  `Plan: <Claude Docs link> rev <N>` approved at rev N, or `Plan: none (<reason>)`. Best effort:
                  they catch the usual forms, not every way a shell can write a file or run a tool.
                  The master's own subagents (`agent_id` in the input) pass the edit and bash guards.
                  SendMessage: denied to a live session `claude agents --json` lists that is not one of this focus's
                  native workers (a user's session, another focus's worker), and to a native worker while the master's
                  and the worker's permission modes would hold the message (mixed class) or one is unreadable; anything
                  the list does not hold (an in-process agent, an id) and any failure of the list pass.
  post-tool       PostToolUse: start_session -> own the worker; list_sessions -> cache, prune,
                  record PRs and worktrees, READ lines; get_session -> worktree, branch, PR;
                  archive_session -> retire the worker and its claims; a brief with a `Plan output:` line marks
                  a planning session (plan.py); SendMessage/send_message to it -> its plan is `revising`
  wait            Stop with asyncRewake: background waiter; exits 2 with the lines to act on
                  (wakes the idle master), 0 when there is nothing to watch. Every BRIDGE_PR_POLL_EVERY seconds
                  (default 60, 0 = off) it runs `sweep.py --fast` (the PR lane) and every BRIDGE_SWEEP_EVERY seconds
                  (default 600) the full sweep. The waiter is a background process, not one of the gates, so
                  its network use is allowed here: the one `gh pr list` per GitHub root of the PR lane (8 s cap, in a
                  child process, any failure silent) besides the sweep's own calls. No other hook event touches the network.

Isolation (every event): only a session listed in <bridge home>/masters.json that still holds its
focus gets any output. Every other session, a missing host id, BRIDGE_HOOKS=off, the file
<bridge home>/hooks-off, a busy lock or any error: exit 0 and print nothing. Never `allow`/`ask`,
never `continue: false`; Bash input is never rewritten.
"""
import json
import os
import sys

HOST = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "") or (
    "cli_" + os.environ["CLAUDE_CODE_SESSION_ID"] if os.environ.get("CLAUDE_CODE_SESSION_ID") else "")  # = common.host_id()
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
import importlib.util  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import items  # noqa: E402
import plan  # noqa: E402
import reports  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
LOCK_WAIT_S = 2
WAIT_MAX_S = float(os.environ.get("BRIDGE_WAIT_MAX", 23 * 3600))
SWEEP_EVERY_S = float(os.environ.get("BRIDGE_SWEEP_EVERY", 600))
PR_POLL_EVERY_S = float(os.environ.get("BRIDGE_PR_POLL_EVERY", 60))  # the PR lane between sweeps; 0 = off
STAMP_EVERY_S = 28
POLL_S = float(os.environ.get("BRIDGE_POLL", 2))
SESSION_ID = re.compile(r"\blocal_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
TOOLS = {
    "start": "mcp__ccd_session__start_session",
    "list": "mcp__ccd_session_mgmt__list_sessions",
    "get": "mcp__ccd_session_mgmt__get_session",
    "archive": "mcp__ccd_session_mgmt__archive_session",
    "delete": "mcp__ccd_session_mgmt__delete_session",
    "send": "SendMessage",
    "send_old": "mcp__ccd_session_mgmt__send_message",
}
PLAN_OUTPUT = re.compile(r"^[ \t]*Plan output:[ \t]*(.*?)[ \t]*$", re.M)  # [ \t], not \s: an empty value must not take the next line
NONE_REASON = re.compile(r"none\s*\(.*\S.*\)", re.I)  # `none (reason)`, then anything: a full stop, a note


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


def save(mine):
    """focus.json, then open-items.md when the focus uses items.py (its worker rows change)."""
    focus.save(NOTES, mine)
    if os.path.exists(os.path.join(NOTES, "focus", mine["id"], "items.json")):
        items.render(NOTES, mine)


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
        output = plan_output(given, sid)
        if output:
            worker["plan"] = output
            plan.register(NOTES, mine["id"], output, sid, name)
        inbox = inbox_module()
        if not registered(inbox, mine["id"]):
            register(inbox, mine)  # back on: there is work again
        save(mine)
        lines = [f"OWNED\t{sid}\t{name}\t(recorded by the hook: no focus.py own needed)"]
        if output:
            lines.append(f"PLAN_OPEN\t{sid}\t{name}\t{plan.shown(output)}")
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
            save(mine)
        lines += quiet_check(inbox_module(), mine, unread, running)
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
            save(mine)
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
        save(mine)
    return [f"REMOVED\t{sid}\t{worker['name']}\t(archived: worker and claims released by the hook)"]


def plan_output(given, sid):
    """The plan key of a `Plan output:` brief line: the absolute path, or the placeholder when the line has no value
    (the worker chooses; `plan.py attach` registers its file); None for `none (...)` or no line."""
    found = PLAN_OUTPUT.search(given.get("prompt") or "")
    if not found or re.match(r"none\b", found.group(1), re.I):
        return None
    return plan.resolve(NOTES, found.group(1)) if found.group(1) else plan.pending_key(sid)


def send_target(mine, target):
    """My worker a message goes to: by session id, or by name (the app may add `-<n>` or ` [ref]`)."""
    target = re.sub(r"\s*\[[^\]]*\]$", "", (target or "").strip())
    for worker in mine["workers"]:
        name = worker.get("name") or ""
        if worker["id"] == target or (name and re.fullmatch(re.escape(name) + r"(-\d+)?", target)):
            return worker
    return None


def after_send(payload):
    """Bookkeeping only: answers relayed to a planning session mean its plan must be rewritten."""
    given = payload.get("tool_input") or {}
    with my_focus() as (records, mine):
        worker = send_target(mine, given.get("to") or given.get("session_id")) if mine else None
        if worker and worker.get("plan"):
            plan.relayed(NOTES, mine["id"], worker["plan"])
    return []


AFTER = {TOOLS["start"]: after_start, TOOLS["list"]: after_list, TOOLS["get"]: after_get,
         TOOLS["archive"]: after_archive, TOOLS["send"]: after_send, TOOLS["send_old"]: after_send}


def post_tool(payload):
    handler = AFTER.get(payload.get("tool_name"))
    lines = handler(payload) if handler else []
    return context("PostToolUse", lines)


# -- watch registration ------------------------------------------------------------
def inbox_module():
    spec = importlib.util.spec_from_file_location("bridge_inbox", os.path.join(HERE, "bridge-inbox.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def registered(inbox, fid):
    return any(inbox.same_notes(b, NOTES) and b.get("focus") == fid for b in inbox.load_registry())


def has_work(mine):
    return bool(mine["workers"]) or focus.open_items(NOTES, mine["id"]) > 0


def register(inbox, mine):
    """Watch on: the inbox routes worker stops here and the waiter runs at each turn end.
    The caller holds the focus lock."""
    mine["session"].pop("off", None)
    focus.save(NOTES, mine)
    repo = inbox.repo_root(common.ensure_config(NOTES)["repo"])
    entry = {"repo": repo, "notes": NOTES, "focus": mine["id"], "session": HOST, "registered": common.now_iso()}
    inbox.edit_registry(lambda b: not (inbox.same_notes(b, NOTES) and b.get("focus") == mine["id"]), entry)


def unregister(inbox, mine):
    mine["session"]["off"] = True
    mine["session"].pop("watch", None)
    focus.save(NOTES, mine)
    inbox.edit_registry(lambda b: not (inbox.same_notes(b, NOTES) and b.get("focus") == mine["id"]))


def state_file(mine, name):
    return os.path.join(NOTES, "focus", mine["id"], "state", name)


def quiet_check(inbox, mine, unread, running):
    """After a SESSIONS check: two quiet checks in a row turn the watch off (it was a model step)."""
    flag = state_file(mine, "sessions-due.json")
    due = common.load_json(flag, None)
    if due is None:
        return []
    os.remove(flag)
    count_path = state_file(mine, "quiet-count")
    quiet = bool(due.get("quiet")) and not unread and not running
    try:
        with open(count_path) as f:
            count = int(f.read().strip()) + 1 if quiet else 0
    except (OSError, ValueError):
        count = 1 if quiet else 0
    if count < 2:
        with open(count_path, "w") as f:
            f.write(str(count))
        return []
    os.remove(count_path)
    unregister(inbox, mine)
    return ["WATCH_OFF\tnothing open for two checks in a row: the watch stopped. It starts again when you "
            "start a session (hook) or run bridge.py start. Note \"watch OFF <time>\" in the open items"]


# -- waiter (Stop, asyncRewake) ---------------------------------------------------------
def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def replace_waiter(pidfile):
    """One waiter per focus: a new turn end replaces the one before."""
    try:
        with open(pidfile) as f:
            old = int(f.read().strip())
    except (OSError, ValueError):
        old = 0
    if old and old != os.getpid() and alive(old):
        found = subprocess.run(["ps", "-o", "command=", "-p", str(old)], capture_output=True, text=True)
        if "bridge-hook.py" in found.stdout:
            os.kill(old, signal.SIGTERM)
    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))


def still_mine(pidfile):
    try:
        with open(pidfile) as f:
            return f.read().strip() == str(os.getpid())
    except OSError:
        return False


def stamp(inbox):
    """Heartbeat of the waiter. False when the focus is gone, taken over, or the watch is off."""
    with my_focus() as (records, mine):
        if not mine or not registered(inbox, mine["id"]):
            return False
        mine["session"].update(heartbeat=common.now_iso(), watch=common.now_iso(), watcher="waiter")
        focus.save(NOTES, mine)
        return True


def sweep_due(mine):
    try:
        last = os.path.getmtime(state_file(mine, "last-sweep"))
    except OSError:
        last = time.time()  # the first sweep after a start is by hand (sweep.py --all)
        open(state_file(mine, "last-sweep"), "a").close()
    return SWEEP_EVERY_S > 0 and time.time() - last >= SWEEP_EVERY_S


def pr_poll_due(mine):
    """Due every PR_POLL_EVERY_S, counted from the last poll by file time: a waiter is replaced at every turn end,
    so a timer of its own would never run out on a busy master."""
    path = state_file(mine, "last-pr-poll")
    try:
        last = os.path.getmtime(path)
    except OSError:
        last = 0
    return PR_POLL_EVERY_S > 0 and time.time() - last >= PR_POLL_EVERY_S


def run_pr_poll(inbox, mine):
    with open(state_file(mine, "last-pr-poll"), "a"):
        pass
    os.utime(state_file(mine, "last-pr-poll"))
    return inbox.run_pr_poll(NOTES)


def run_sweep(inbox, mine):
    os.utime(state_file(mine, "last-sweep"))
    lines, taken_over = inbox.run_sweep(NOTES)
    if "SESSIONS" in lines:
        common.write_json(state_file(mine, "sessions-due.json"), {"quiet": "QUIET" in lines})
    return [l for l in lines if l != "QUIET"], taken_over


def wait(payload):
    inbox = inbox_module()
    with my_focus() as (records, mine):
        if not mine or not registered(inbox, mine["id"]):
            return None
        session = mine["session"]
        if common.is_watching(session) and session.get("watcher") == "monitor":
            return None  # a Monitor watch runs for this focus
    pidfile = state_file(mine, "waiter.pid")
    replace_waiter(pidfile)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    deadline, stamped = time.time() + WAIT_MAX_S, 0.0
    state = os.path.join(NOTES, "focus", mine["id"], "state")
    while time.time() < deadline and still_mine(pidfile):
        if time.time() - stamped >= STAMP_EVERY_S:
            if not stamp(inbox):
                return None
            stamped = time.time()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            inbox.drain(os.path.join(state, "inbox.jsonl"), os.path.join(state, "inbox.offset"),
                        min(float(os.environ.get("BRIDGE_DEBOUNCE", "10")), inbox.DEBOUNCE_MAX_S))
        lines = [l for l in buffer.getvalue().splitlines() if l]
        if pr_poll_due(mine):  # before the full sweep, which may take minutes
            lines += run_pr_poll(inbox, mine)
        if sweep_due(mine):
            swept, taken_over = run_sweep(inbox, mine)
            lines += swept
            if taken_over:
                common.drop_master(HOST)
        if lines:
            with contextlib.suppress(OSError):
                os.remove(pidfile)
            return 2, "\n".join(["master-agent watch:"] + common.with_do(lines))
        time.sleep(POLL_S)
    return None


# -- session start, prompt -----------------------------------------------------------------
def session_start(payload):
    inbox = inbox_module()
    with my_focus() as (records, mine):
        if not mine:
            return None
        mine["session"]["heartbeat"] = common.now_iso()
        if has_work(mine) and not registered(inbox, mine["id"]):
            register(inbox, mine)
        focus.save(NOTES, mine)
        watch = "on (re-armed by the Stop hook at every turn end)" if registered(inbox, mine["id"]) else "off"
        names = ", ".join(w["name"] or w["id"] for w in mine["workers"]) or "none"
        fid = mine["id"]
        waiting = plan_pending(mine)
    lines = [f"MASTER\tYou are the master-agent session of focus {fid} (\"{mine['title']}\"), notes {NOTES}. "
             "Follow the master-agent skill.",
             f"WORKERS\t{len(mine['workers'])}: {names}",
             f"OPEN_ITEMS\t{focus.open_items(NOTES, fid)} in {NOTES}/focus/{fid}/open-items.md",
             f"WATCH\t{watch}",
             f"NEXT\tread {NOTES}/notes.md (top) and the open items; after a restart run "
             f"`python3 -I {HERE}/sweep.py --notes {NOTES} --all` once"] + waiting
    return context("SessionStart", lines)


def plan_pending(mine):
    """PLAN_PENDING name path state, per plan of my focus the owner has not approved or dropped yet."""
    return [f"PLAN_PENDING\t{e.get('name') or e.get('worker') or '-'}\t{plan.shown(path)}\t{e['state']}"
            for path, e in plan.pending(NOTES, mine["id"])]


def prompt(payload):
    inbox = inbox_module()
    with my_focus() as (records, mine):
        if not mine:
            return None
        lines = ["master-agent: a decision, fact or rule in this message -> memory.py add at once; "
                 "an answer to an open item -> close it."]
        if has_work(mine) and not registered(inbox, mine["id"]):
            lines.append(f"WATCH_OFF with open work: run `python3 -I {HERE}/bridge.py start`")
        lines += plan_pending(mine)
    return context("UserPromptSubmit", lines)


# -- pre-tool: guards ----------------------------------------------------------------
PLAN_LINE = re.compile(r"^\s*Plan:\s*(.+?)\s*$", re.M)
GIT_WRITE = (r"git(?:\s+(?:-[cC]\s+\S+|--(?:git-dir|work-tree|namespace|exec-path|config-env)\s+\S+|--\S+|-[a-zA-Z]+))*"
             r"\s+(commit|push|merge|rebase|cherry-pick|revert|am|reset\s+(?:\S+\s+)*--hard)\b")
BUILD_TEST = [r"xcodebuild\b", r"swift\s+(build|test)\b", r"(npm|pnpm|yarn|bun)\s+(run\s+)?(build|test)\b",
              r"(npx\s+)?(jest|vitest|playwright|pytest)\b", r"python3?\s+(-\S+\s+)*-m\s+(pytest|unittest)\b",
              r"(\./)?gradlew?\b", r"make\b", r"(cargo|go)\s+(build|test)\b", r"flutter\s+(build|test)\b",
              r"fastlane\b", r"(\S*/)?(build|run_tests)\.sh\b"]
HEREDOC = re.compile(r"<<(-?)\s*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][\w.-]*))")
# What may stand before the real command of a simple command: VAR=x, wrappers, shell keywords.
COMMAND_PREFIX = re.compile(r"(?:\w+=\S*\s+|(?:sudo|env|command|exec|time|nohup|nice|xargs)\s+(?:-[ugUhpCDRT]\s+\S+\s+|-\S+\s+)*"
                            r"|timeout\s+(?:-[ks]\s+\S+\s+|-\S+\s+)*\S+\s+"
                            r"|(?:if|then|do|else|elif|while|until|!|\{)\s+)+")
COMMAND_PATH = re.compile(r"[^\s'\"]*/(?=[^\s/])")  # /usr/bin/git -> git
SHELL_C = re.compile(r"(?:ba|z|da|k)?sh\s+(?:-\w+\s+)*-\w*c\s+(?:'([^']*)'|\"((?:[^\"\\]|\\.)*)\")")


def guard_route():
    return (f"If the user asked you to do this yourself, say so and ask them to run "
            f"`touch {os.path.join(HOME, 'guards-warn')}` (or BRIDGE_GUARDS=warn).")


def scratch_dirs():
    dirs = [NOTES, "/tmp", "/private/tmp", os.environ.get("TMPDIR", ""), "~/.claude/plans", "~/.claude/projects",
            "~/Library/Application Support/Claude/side-session-notes"]
    return [os.path.realpath(os.path.expanduser(d)) for d in dirs if d]


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def guard_edit(given):
    path = given.get("file_path") or given.get("notebook_path") or ""
    if not path:
        return None
    real = os.path.realpath(os.path.expanduser(path))
    if any(inside(real, d) for d in scratch_dirs()):
        return None
    return (f"Master sessions never edit project files ({path}). Start or message the session that owns this "
            f"work, with the change in its brief. Notes folder and temp dirs are allowed. " + guard_route())


def command_starts(command):
    """Offsets where a command begins: the start, after && || ; | & newline, and after ( $( ` `.
    Words inside quotes, comments and heredoc bodies are data: no offset is reported for them."""
    starts, stack, pending = [], [], []  # stack: "dq" (inside "...") or "sub" (inside a subshell)
    at_start, tick, i, n = True, False, 0, len(command)
    while i < n:
        c, in_dq = command[i], bool(stack) and stack[-1] == "dq"
        if c == "\\":
            at_start = at_start and command[i + 1:i + 2] == "\n"  # a line continuation keeps the position
            i += 2
            continue
        if in_dq:
            if c == '"':
                stack.pop()
            elif command.startswith("$(", i):
                stack.append("sub")
                at_start, i = True, i + 1
            i += 1
            continue
        if c == "'":
            end = command.find("'", i + 1)
            i = n if end < 0 else end + 1
            at_start = False
            continue
        if c == "#" and (i == 0 or command[i - 1] in " \t\n;|&("):
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        if c == "\n":
            i += 1
            for delimiter, tabs in pending:  # heredoc bodies start on the next line
                while i < n:
                    end = command.find("\n", i)
                    line, i = command[i:n if end < 0 else end], n if end < 0 else end + 1
                    if (line.lstrip("\t") if tabs else line) == delimiter:
                        break
            pending, at_start = [], True
            continue
        found = None if command.startswith("<<<", i) else HEREDOC.match(command, i)
        if found:
            pending.append((found.group(2) or found.group(3) or found.group(4), bool(found.group(1))))
            i = found.end()
            at_start = False
            continue
        if command.startswith(("&&", "||"), i):
            at_start, i = True, i + 2
            continue
        if c in ";|&":
            at_start, i = True, i + 1
            continue
        if c == "`":
            tick = not tick
            at_start, i = tick, i + 1
            continue
        if c == "(" or command.startswith("$(", i):
            stack.append("sub")
            at_start, i = True, i + (2 if c == "$" else 1)
            continue
        if c == ")":
            if stack and stack[-1] == "sub":
                stack.pop()
            at_start, i = False, i + 1
            continue
        if c in " \t":
            i += 1
            continue
        if at_start:
            starts.append(i)
            at_start = False
        if c == '"':
            stack.append("dq")
        i += 1
    return starts


def build_patterns():
    """config.json `guard_bash` replaces the default list; a list that is not valid falls back to the default."""
    config = common.load_json(os.path.join(NOTES, "config.json"), {}) or {}
    patterns = config.get("guard_bash", BUILD_TEST)
    try:
        if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
            raise TypeError
        return [re.compile(p) for p in patterns]
    except (re.error, TypeError):
        return [re.compile(p) for p in BUILD_TEST]


def guard_bash(given, depth=0):
    command = given.get("command") or ""
    builds = build_patterns()
    for start in command_starts(command):
        rest = command[start:]
        prefix = COMMAND_PREFIX.match(rest)
        rest = rest[prefix.end():] if prefix else rest
        path = COMMAND_PATH.match(rest)
        rest = rest[path.end():] if path else rest
        inner = SHELL_C.match(rest)
        if inner and depth < 3:  # bash -c "git push": the quoted text is the command
            found = guard_bash({"command": inner.group(1) if inner.group(1) is not None else inner.group(2)}, depth + 1)
            if found:
                return found
        if re.match(GIT_WRITE, rest):
            return ("Master sessions never commit or push. Relay it to the owning session (the user must have "
                    "asked for it). " + guard_route())
        for pattern in builds:
            if pattern.match(rest):
                return ("Master sessions never build or run tests: that is the worker's job, with evidence back. "
                        "Message the owning session. " + guard_route())
    return None


def plan_problem(given, cwd):
    """A worktree start is implementation: it needs the confirmed plan, or a stated reason for none."""
    if not given.get("use_worktree"):
        return None
    found = PLAN_LINE.search(given.get("prompt") or "")
    if not found:
        return ("Implementation starts follow a plan. Add a line `Plan: <path to the confirmed plan>` to the brief, "
                "or `Plan: none (<reason>)` when the user waived it or the change is trivial.")
    value = found.group(1)
    if NONE_REASON.match(value):
        return None
    if re.match(r"none\b", value, re.I):
        return f"`Plan: {value}`: put the reason in parentheses, `Plan: none (<reason>)`, or point it at the confirmed plan."
    if plan.is_url(value):
        return doc_problem(value)
    path = plan.resolve(NOTES, value, cwd)
    if not os.path.isfile(path):
        return f"`Plan: {value}`: no such file. Point it at the confirmed plan, or write `Plan: none (<reason>)`."
    _, entry = plan.lookup(NOTES, path)
    if not entry:
        return (f"`Plan: {value}`: no approval recorded for {path}. On the owner's ok run "
                f"`plan.py approve --path {path}`, then start again.")
    state = entry.get("state")
    if state == "approved" and entry.get("sha") == plan.sha(path):
        return None
    if state == "approved":
        return (f"`Plan: {value}`: plan changed after approval. Show the owner the new version, then on their ok "
                f"`plan.py approve {entry.get('worker') or '--path ' + path}` again.")
    if state == "dropped":
        return f"`Plan: {value}`: that plan was dropped ({entry.get('reason') or 'no reason'})."
    return (f"`Plan: {value}`: not approved yet (state `{state}`). On the owner's ok run "
            f"`plan.py approve {entry.get('worker') or '--path ' + path}`.")


def doc_problem(value):
    """`Plan: <Claude Docs link> rev <N>`: the hook cannot read the doc, so the rev in the brief must be the approved one
    (the worker reads the doc at that rev, so later edits never reach it)."""
    link, rest = (value.split(None, 1) + [""])[:2]
    key = plan.doc_key(link)
    if not key:
        return (f"`Plan: {value}`: not a Claude Docs link or a file. Point it at the confirmed plan "
                f"(`https://claude.ai/artifact/<id> rev <N>` or a file), or write `Plan: none (<reason>)`.")
    _, entry = plan.lookup(NOTES, key)
    entry = entry or {}
    state, approved = entry.get("state"), entry.get("rev")
    approve = f"`plan.py approve {entry.get('worker') or '--path ' + key} --rev <N>`"
    rev = re.match(r"rev\s+(\d+)\b", rest.strip(), re.I)
    if not rev:
        known = f" It was approved at rev {approved}." if state == "approved" and approved else ""
        return (f"`Plan: {value}`: add `rev <N>` after the link, the rev the owner approved, and tell the worker to "
                f"read the doc at that rev.{known}")
    if not entry:
        return (f"`Plan: {value}`: no approval recorded for {key}. On the owner's ok run "
                f"`plan.py approve --path {key} --rev <N>`, then start again.")
    if state == "approved" and approved == int(rev.group(1)):
        return None
    if state == "approved":
        return (f"`Plan: {value}`: plan changed after approval (approved rev {approved}, brief rev {rev.group(1)}). "
                f"Show the owner what changed (`view sinceRev {approved}`), then on their ok {approve} again.")
    if state == "dropped":
        return f"`Plan: {value}`: that plan was dropped ({entry.get('reason') or 'no reason'})."
    return f"`Plan: {value}`: not approved yet (state `{state}`). On the owner's ok run {approve}."


def planning_nudge(given):
    """A shared-checkout start that looks like planning needs the `Plan output:` marker (or `none (<reason>)`)."""
    if given.get("use_worktree"):
        return None
    found = PLAN_OUTPUT.search(given["prompt"])
    if found:
        value = found.group(1)
        if re.match(r"none\b", value, re.I) and not NONE_REASON.match(value):
            return f"`Plan output: {value}`: put the reason in parentheses, `Plan output: none (<reason>)`."
        return None
    title, name = given.get("title") or "", given.get("name") or ""
    if (re.search(r"\bPLAN(NING)? ONLY\b", given["prompt"], re.I) or re.match(r"Plan[: ]", title)
            or name.endswith("-plan")):
        return ("Planning session? Add a brief line `Plan output:` (no value: the worker writes the plan where it can "
                "and reports the path; or a path) and the hooks keep it until the owner approves. "
                "Not one: `Plan output: none (<reason>)`.")
    return None


def overlap_problem(given, records, mine):
    """A shared-checkout writer whose claim overlaps another worker's: it needs a worktree."""
    if given.get("use_worktree") or not mine:
        return None
    claim = next((c for c in mine["claims"] if c["name"] == given.get("name")), None)
    if not claim:
        return None
    clash = next(((c["name"] or c["worker"], theirs) for r in records.values() for c in r["claims"]
                  if c is not claim for theirs in c["paths"] for ours in claim["paths"]
                  if focus.overlaps(theirs, ours)), None)
    if not clash:
        return None
    return (f"Claim `{claim['name']}` overlaps `{clash[0]}` on {clash[1]}. Start it with use_worktree true and name "
            f"`{clash[0]}` in the brief.")


def guard_start(payload):
    """Deny reason or None. The brief passes through unchanged."""
    given = payload.get("tool_input") or {}
    if not given.get("prompt"):  # an offer card: the brief comes later
        return None
    with my_focus() as (records, mine):
        if not mine:
            return None
        return (plan_problem(given, payload.get("cwd")) or planning_nudge(given)
                or overlap_problem(given, records, mine))


def guard_archive(payload):
    """Archive or delete of my planning session before its plan is approved or dropped."""
    given = payload.get("tool_input") or {}
    ids = given.get("session_ids") if payload.get("tool_name") == TOOLS["delete"] else [given.get("session_id")]
    with my_focus() as (records, mine):
        if not mine or not isinstance(ids, list):
            return None
        for sid in ids:
            worker = worker_of(mine, sid)
            problem = plan.gate_problem(NOTES, mine["id"], worker) if worker else None
            if problem:
                return problem
    return None


def shown(text, limit=40):
    """A session's title or an address as it goes into a denial text: no control characters, short (the user names it)."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\s]+", " ", str(text)).strip()
    return text[:limit] + ("..." if len(text) > limit else "")


def same_address(row, to):
    """`to` names this row: its name in any case, or its socket in any spelling (`uds:`, `//`, `./`, `..`, /private/tmp)."""
    name = str(row.get("name") or "")
    if name and name.casefold() == to.casefold():
        return True
    if not (isinstance(row.get("pid"), int) and to[:4].lower() == "uds:"):
        return False
    import worker_native as native
    path = lambda p: os.path.realpath(os.path.normpath(p.strip())).casefold()
    return path(to[4:]) == path(native.uds(row)[4:])


def guard_send(payload):
    """Deny reason or None for a master's SendMessage (see the module docstring). Needs `claude agents --json`;
    when it fails or lists nothing the send passes: the guard never blocks on a guess. Every listed row `to` names
    must be this focus's worker (or a registered master): a second row with the same name denies."""
    if payload.get("agent_id"):  # the master's own subagent talks for itself
        return None
    to = re.sub(r"\s*\[[^\]]*\]$", "", str((payload.get("tool_input") or {}).get("to") or "").strip())
    if not to:
        return None
    with my_focus() as (records, mine):
        if not mine:
            return None
        fid = mine["id"]
    import worker_native as native
    hits = [r for r in native.agents(native.GUARD_AGENTS_S) or [] if same_address(r, to)]
    masters = common.load_json(common.masters_path(), {}) if hits else {}
    workers = os.path.join(NOTES, "workers")
    metas = [common.load_json(os.path.join(workers, n, "meta.json"), {}) for n in sorted(os.listdir(workers))] \
        if hits and os.path.isdir(workers) else []
    mine_meta = None
    for row in hits:
        sid = row.get("sessionId")
        if f"cli_{sid}" in masters or sid in masters:
            continue  # another master: the user's own setup
        meta = next((m for m in metas if m.get("backend") == "native" and m.get("session_id") == sid), None)
        if not meta or meta.get("focus") != fid or meta.get("stopped"):
            return (f"SendMessage to `{shown(to)}`: it is a live session you did not start ({shown(row.get('name') or sid)}). "
                    f"Send only to your own native workers, to the `to=` of `worker.py target --name <name>`. " + guard_route())
        mine_meta = meta
    if not mine_meta:
        return None
    meta = mine_meta
    mine_id = HOST[4:] if HOST.startswith("cli_") else payload.get("session_id")
    problems = native.mode_lines(meta, native.master_side(mine_id, payload.get("transcript_path")), native.worker_side(meta))
    if problems:
        return (f"SendMessage to `{shown(to)}` would be held or blocked, nothing sent: " +
                " | ".join(" ".join(p[1:]) for p in problems) + ". Tell the user (NEEDS_USER); `worker.py target --name "
                f"{meta['name']}` shows the current state. " + guard_route())
    return None


def pre_tool(payload):
    tool = payload.get("tool_name")
    given = payload.get("tool_input") or {}
    if tool == TOOLS["start"]:
        reason = guard_start(payload)
    elif tool == TOOLS["send"]:
        reason = guard_send(payload)
    elif tool in (TOOLS["archive"], TOOLS["delete"]):
        reason = guard_archive(payload)
    elif tool in ("Edit", "Write", "NotebookEdit", "Bash"):
        if payload.get("agent_id"):  # the master's own subagent (an Away-mode job, an audit): its work, not the master's
            return None
        with my_focus() as (_, mine):
            if not mine:  # a stale index entry (taken over with attach --force): not a master any more
                return None
        reason = guard_bash(given) if tool == "Bash" else guard_edit(given)
    else:
        return None
    out = {"hookEventName": "PreToolUse"}
    if reason and (os.environ.get("BRIDGE_GUARDS") == "warn" or os.path.exists(os.path.join(HOME, "guards-warn"))):
        out["additionalContext"] = "master-agent guard (warn only): " + reason
    elif reason:
        out.update(permissionDecision="deny", permissionDecisionReason="master-agent: " + reason)
    else:
        return None
    return {"hookSpecificOutput": out}


# -- output ----------------------------------------------------------------------
def context(event, lines):
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n".join(common.with_do(lines))}}


HANDLERS = {"pre-tool": pre_tool, "post-tool": post_tool, "wait": wait, "session-start": session_start, "prompt": prompt}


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
    if isinstance(result, tuple):  # (exit code, text): the waiter wakes the master with exit 2
        print(result[1], flush=True)
        return result[0]
    if isinstance(result, dict):
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
