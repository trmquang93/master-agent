#!/usr/bin/env python3
"""CLI workers: real `claude` sessions started in a project's folder, so that project's CLAUDE.md is loaded,
and kept talking to (an `Agent` subagent has no cwd, and `claude -p` alone is one-shot). The tool only starts a
session at a given absolute --cwd and carries messages both ways: no worktrees, claims, plan checks or git.

Three backends, same verbs: `tmux` (default) runs the interactive claude in a pane of a dedicated tmux server that
the user can watch and type in (worker_tmux.py); `headless` runs `claude -p` on a pipe, invisible (worker_headless.py);
`native` is tmux plus a stable `--name`, so follow-ups go by SendMessage to the address `target` prints
(worker_native.py: its docstring has the permission-mode rules and the NEEDS_USER cases).
--backend picks one (also BRIDGE_BACKEND; any other value is an ERROR); tmux missing: headless with a NOTICE line
(explicit --backend tmux or native: ERROR).
Every worker belongs to one focus (meta.json `focus`, and the focus that owns `cli_<id>`): another master's send, stop,
resume, attach or start over it is refused (ERROR ... belongs to focus F) unless --any-focus (the user's word).
Start, send, stop and resume of one worker take its lock (<notes>/state/worker-<name>.lock): they run one at a time.
Every text typed into a worker (brief, send) is cleaned first: escape sequences removed, other control characters
dropped, CR and CRLF become a newline (tmux would paste an ESC as `^[`, and the ledger hash would not match).
Every text worker.py prints from a worker (screen, history TEXT/TOOL lines, RESULT) is redacted for secrets.
The backend is saved in <notes>/workers/<name>/meta.json (older workers have none: headless). Every worker is
registered with the focus as `cli_<session id>` (the id its Stop hook reports) before its brief is sent. The
claude process (and the tmux server) gets the master's environment minus every CLAUDE* and BRIDGE_* variable except the
few in bridge_common.KEEP_ENV (a prefix scrub, not a list of names). BRIDGE_CLAUDE uses
another claude binary (split like a shell command; tests use fakes).

Commands (all take [--notes N]; NAME = [a-z0-9][a-z0-9_.-]*; start, run, ask, send, stop, resume, attach also take --any-focus)
  start --name NAME --cwd ABS_REPO --brief - [--backend tmux|headless|native] [--model M] [--permission-mode MODE]
        [--viewer split|cc|plain|none] [--resume [SESSION_ID]]
        The brief (the whole text, never a file) comes from stdin and is the first user message. bypassPermissions
        is the default (native: the master's own current mode when its transcript shows one); MODE overrides it, any
        mode is accepted. tmux: prints STARTED name session_id tmux %pane, opens the viewer (master in tmux: the
        pane is the viewer, see `viewer`)
        when none is attached (VIEWER_OPENED, VIEWER_ATTACHED, VIEWER_FAILED or a NOTICE; --viewer none skips it), waits for
        the input box and types the brief. A dialog in the pane (the folder-trust prompt is never answered by the
        tool) prints NEEDS_USER name trust <one-step hint> (the folder-trust dialog; any other: `dialog`) and keeps the brief in tmux's memory: after the user answered it, run
        `send --name NAME --buffered`. native: the same, then waits up to 30 s for the session's row in
        `claude agents --json` and prints TARGET or the NEEDS_USER line that withholds it (see `target`; the worker
        starts either way). headless: waits up to 30 s for the session, prints STARTED name session_id
        pid. --resume continues a session (a CLI restart, or after the user attached a headless one): without an id
        it takes the worker's own saved session, cwd, model and backend. A dead, stopped, gone or attached worker's
        name may be reused. Reading the result: `wait`.
  send --name NAME [--text T] [--queue] [--raw] [--force] [--buffered] [--pane] [--any-focus]
        one more user message (T, else stdin). SENT name. A native worker refuses it (ERROR: SendMessage to the
        `target` address) unless --pane (typed into the pane, any permission mode) or --buffered. Refused (ERROR) when the worker is dead, gone, stopped,
        attached or shows a dialog (--force). tmux: also `ERROR busy` while the worker works (a message typed into a working
        pane joins that turn: one combined answer): --queue sends it anyway; a message that is one line starting
        with / or ! as its first non-blank character, whatever follows (a slash command or a shell line), is refused
        (--raw sends it; a brief that starts so gets a first line `Brief:` instead); `ERROR not_submitted` when the pane
        never started the turn. --force: type it although the pane looks busy or shows a dialog (a misdetection: the
        state is read from the live bottom of the screen only, so output that merely mentions those words is neither).
        headless: messages queue in the pipe, each gets its own result. --buffered: the brief NEEDS_USER held.
  wait --name NAME [--timeout S] [--full]
                                   block until the next finished turn not shown yet, print RESULT name is_error
                                   text (newlines shown as \\n). Run it with the Bash tool in the background: its
                                   exit wakes the master. TIMEOUT name S when S (default 3600) passes; NEEDS_USER
                                   when a dialog waits; ERROR when the worker is dead, gone or attached.
                                   --full: RESULT name done|error, then the worker's whole final message as
                                   REPORT name <line> lines (about 4000 characters, then a [truncated] line)
  run --name NAME --cwd ABS_REPO --brief - [--timeout S] [--keep] [start's other options, not --resume]
                                   one call for a whole job, like an `Agent`: run it with the Bash tool in the
                                   background. `start` + `wait --full` + `stop` (REPORT lines, then WORKER_STOPPED;
                                   --keep leaves the pane running, for the user to watch or steer). A worker that
                                   needs the user (a NEEDS_USER case of start or wait) returns that line at once and
                                   is not stopped; TIMEOUT also keeps it. A name that is running is refused (ERROR:
                                   `ask`, or `stop` first). Any backend (native follows tmux). SIGTERM or SIGINT
                                   mid-job: without --keep the worker it started is stopped like `stop`, then
                                   INTERRUPTED name stopped session_id; with --keep INTERRUPTED name kept session_id and
                                   the pane stays (`wait --full`); INTERRUPTED name not-started before anything ran
  ask --name NAME --message TEXT|- [--timeout S] [--keep] [--any-focus]
                                   `send` (its refusals: busy, dialog, dead...; native: typed into the pane) +
                                   `wait --full`, for the answer to this message. Never stops the pane (--keep is
                                   accepted, for symmetry with `run`)
  read --name NAME [--lines N] [--history] [--all] [--follow [--timeout S]]
                                   tmux: SCREEN name text for the pane's last N lines (default 60, secrets
                                   redacted); --history: the transcript since the last read as TEXT name text and
                                   TOOL name tool detail lines, --all from the start. headless: those events
                                   (--all: from the start; --follow keeps printing until S, default 600, passes or
                                   the process ends). Never raw JSON. Ends with READ name state count
  status [--name NAME]             CLI_WORKER name alive|dead|gone|dialog|stopped|attached backend pane cwd
                                   session_id busy=yes|no|- last=<s>s acct=default|<config dir name>|? (the master's
                                   Claude account the worker runs under: a new worker pane/process gets the master's
                                   CLAUDE_CONFIG_DIR, or none; a resumed one the dir that holds its session (its
                                   recorded account, else where its transcript is, else the master's); start, run,
                                   resume print a NOTICE when the tmux server's own value differed, resume also when
                                   the worker's account is not the master's). dead (process ended, pane kept) or gone
                                   (pane missing): PANE_GONE name state, then `resume`. native: also NATIVE name
                                   agent=idle|busy|waiting|? class=<master>/<worker> held=yes|no last_peer=<s>s|-
                                   and NEEDS_USER name held|permission when the pane waits on the user
  target --name NAME               native only: TARGET name=<agent_name> to=uds:/tmp/cc-socks/<pid>.sock session=<id>
                                   agent=idle|busy|waiting class=<m>/<w> last_peer=<s>s: the address for SendMessage
                                   (send to exactly `to=`, wait while agent=busy). Exit 0 with NEEDS_USER and no `to=`
                                   when a message would be held or blocked (mode-mismatch, mode-unknown, held); ERROR
                                   (exit 2) for an unknown or stopped worker, one of another focus, a dead, gone or
                                   dialog pane, no row for the session, or two rows
  resume --name NAME [--brief -] [--permission-mode MODE] [--force]
                                   continue the worker's session (same id, same owner): a dead pane is respawned,
                                   a gone one gets a new pane; the optional message follows the prompt. headless:
                                   the same as `start --resume` (--brief - required). native: MODE becomes the
                                   worker's mode; an idle running pane is restarted on the same session (the fix
                                   for mode-mismatch; MODE is compared with the mode the worker has now), a busy one
                                   is refused, and so is one with a dialog, a typed draft or background work unless
                                   --force (the message says what would be lost)
  stop --name NAME [--keep]        tmux: kill the pane. headless: terminate the process group (only a pid verified as the
                                   worker's own: start time and program recorded at start; a reused pid is never
                                   signalled), remove the fifo and pid file. The worker leaves its focus (REMOVED;
                                   --keep leaves it there; `resume` takes it back). The transcript stays: `resume`
                                   continues it. WORKER_STOPPED. An ended worker idle for 7 days is retired anyway
                                   (sweep.py, focus.py join, focus.py prune)
  viewer [--viewer split|cc|plain|none] [--detach] [--rebalance]
                                   Every worker is always shown, all worker panes the same size: `VIEW <n> workers
                                   <cols>x<rows>` (+ `board`; start, resume, stop and viewer print it). One window
                                   holds them all, shaped for balanced panes (about 2.5 columns per row, at least 58
                                   columns and 8 rows each, 40 columns when the rows would get shorter); the empty cells of a grid that does not fill hold a
                                   read-only status board pane (board.py; BRIDGE_TMUX_BOARD=0: none). Re-evened after
                                   every start, resume, stop and join-back (a worker of an older second window is
                                   pulled in). A border
                                   the user dragged (or a zoom) is left alone, `VIEW ... manual layout`: --rebalance
                                   lays the grid out once (even when dragged), and every later change evens it again.
                                   Master inside tmux ($TMUX, $TMUX_PANE, the pane's tty is the master's: tmux >= 3.3;
                                   BRIDGE_TMUX_MASTER=0 off): the workers are panes of the master's OWN tmux server
                                   (no bridge server, no iTerm): the first is split to the RIGHT of the master pane,
                                   the next join it as a grid, the master pane keeps its width and focus.
                                   A window under 120 columns (BRIDGE_TMUX_MIN_COLS) or --viewer plain|none: a tmux
                                   window of its own (C-b n); cc is a NOTICE and acts as split.
                                   --detach: VIEWER_DETACHED, every grid pane is broken into its own window (the
                                   workers keep running, the master is full width: a phone); no --detach: join them
                                   back (VIEWER_OPENED ... joined=N, VIEWER_ATTACHED when the grid is there).
                                   meta.json then holds `server` (socket path) and `master_pane`. $TMUX unusable: a
                                   NOTICE with the reason, then the following (legacy, master not in tmux).
                                   tmux: show the focus's session, once (VIEWER_OPENED / VIEWER_ATTACHED /
                                   VIEWER_FAILED, + the manual command). split (default): a split on the RIGHT of
                                   the master's own iTerm pane (same tab) running a plain `tmux attach`: the tab is
                                   two columns, the master and the workers' grid in one tmux window (all
                                   live and ended panes, balanced, see above).
                                   Only when the master is really in that pane (TERM_PROGRAM=iTerm.app,
                                   not in tmux, ITERM_SESSION_ID's iTerm session on the master's own tty): else
                                   NOTICE, then the `cc` window. The master keeps the keyboard. cc: a new iTerm
                                   window with native splits (tmux -CC); plain: a new window, normal attach. Only
                                   the client this tool opened counts as shown (no second split; two calls at once
                                   open one); another client (a phone, your own attach) neither blocks it nor gets
                                   detached. A viewer that opened but never attached: NOTICE with the reason and
                                   the command to run by hand, no VIEWER_OPENED, no second window. Closed by the
                                   user: `viewer` reopens it, the workers live in the tmux server. --detach:
                                   VIEWER_DETACHED (detaches that client: the right pane closes, the workers keep
                                   running; NOTICE when none of ours is attached). cc: detach, never close the
                                   window (closing a -CC window kills its panes)
  attach --name NAME [--permission-mode MODE]
                                   headless only: hand an idle worker's session to the user: stops the process,
                                   marks it attached, prints ATTACH_CMD cd <cwd> && claude --resume <id>
                                   --permission-mode <MODE> (a real terminal runs it; no TTY: only printed).
                                   Back: `start --name NAME --resume --brief -`

A worker ends its turn with a question when it needs one: `wait` returns it as a RESULT, answer with `send`.
tmux workers also reach the master through the Stop hook (STOPPED) and the server's pane-died hook (STOPPED
"[pane ended, exit status S]"; a pane killed from outside fires none: `status` says gone). Messages the tool
types are kept as hashes in workers/<name>/sent.jsonl so the inbox hook does not return them as USER_MSG.
Refusals print `ERROR <reason>` and exit 2.
"""
import argparse
import contextlib
import os
import signal
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import worker_headless as headless  # noqa: E402
import worker_native as native  # noqa: E402
import worker_tmux as tmuxb  # noqa: E402
from worker_util import LINES, clean_text, folder, guard_text, load_meta, meta_path, out, record_sent, update_meta  # noqa: E402

WAIT_DEFAULT_S = 3600


def backend_of(meta):
    return {"tmux": tmuxb, "native": native}.get(meta.get("backend"), headless)


def choose_backend(a, old):
    """The backend of a new worker: --backend, BRIDGE_BACKEND, the old worker's when resuming, else tmux."""
    asked = a.backend or os.environ.get("BRIDGE_BACKEND")
    if asked:
        if asked not in ("tmux", "headless", "native"):  # a typo must not silently become an invisible worker
            raise common.BridgeError(f"BRIDGE_BACKEND must be tmux, headless or native, not {asked!r}")
        return {"tmux": tmuxb, "headless": headless, "native": native}[asked]
    if a.resume and old:
        return backend_of(old)
    if not tmuxb.available():
        out("NOTICE", "tmux not found (brew install tmux): the worker runs headless, invisible to the user")
        return headless
    return tmuxb


def own(notes, sid, name):
    """What `focus.py own --worker cli_<sid> --name <name>` does, from this process: the Stop hook reports the
    session as `cli_<sid>`, and only an exact match is routed as the worker's stop."""
    worker = "cli_" + sid
    try:
        me = common.identity()
        ns = SimpleNamespace(worker=worker, name=name, worktree=None, branch=None, repo=None, pr=None, docs_pr=None, remove=False)
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            focus.cmd_own(ns, notes, me)
    except common.BridgeError as e:
        raise common.BridgeError(f"the worker runs but no focus owns it ({e}); run: focus.py own --worker {worker} --name {name}")


def my_focus_id(notes):
    return focus.my_focus(focus.load_all(notes), common.identity())["id"]


def session_name(notes):
    """The tmux session of this master's focus."""
    return "bridge-" + my_focus_id(notes)


def check_owner(a, notes, meta):
    """The worker belongs to one focus (the one that owns `cli_<session id>`, else the one meta.json recorded):
    another master may not send to it, stop it, resume it or take it, unless `--any-focus` (the user's word)."""
    if a.any_focus:
        return
    sid = meta.get("session_id")
    records = focus.load_all(notes)
    owner = (focus.owner_of(records, "cli_" + sid) or focus.owner_of(records, sid)) if sid else None
    owner_id = owner["id"] if owner else meta.get("focus")
    mine = my_focus_id(notes)
    if owner_id and owner_id != mine:
        raise common.BridgeError(f"worker {a.name} belongs to focus {owner_id}, not to yours ({mine}): ask that master, "
                                 f"or --any-focus when the user says so")


def disown(notes, meta):
    """`stop` ends the worker for good: it leaves its focus (focus.py own --remove), so it is not kept in the focus's
    worker list, nor in join's ASK list, forever. Prints a NOTICE when the focus refuses (a plan not approved...)."""
    sid = meta.get("session_id")
    if not sid:
        return
    try:
        me = common.identity()
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            records = focus.load_all(notes)
            for worker in ("cli_" + sid, sid):
                if focus.owner_of(records, worker):
                    ns = SimpleNamespace(worker=worker, name=None, worktree=None, branch=None, repo=None, pr=None, docs_pr=None,
                                         remove=True)
                    focus.cmd_own(ns, notes, me)
                    return
    except common.BridgeError as e:
        out("NOTICE", f"worker {meta.get('name')} stays in its focus: {e}")


# -- commands ---------------------------------------------------------------
def read_brief(a):
    if a.brief != "-":
        raise common.BridgeError("--brief must be `-`: the brief comes from stdin, never from a file")
    brief = clean_text(sys.stdin.read())
    if not brief.strip():
        raise common.BridgeError("empty brief on stdin")
    return guard_text(brief, brief=True)


@contextlib.contextmanager
def worker_lock(notes, name):
    """One start, send, stop or resume of a worker at a time (two masters, two calls): they wait for each other."""
    folder(notes, name)  # validates the name
    with common.locked(os.path.join(notes, "state", f"worker-{name}.lock")):
        yield


def cmd_start(a, notes):
    with worker_lock(notes, a.name):
        start_locked(a, notes)


def start_locked(a, notes):
    d = folder(notes, a.name)
    old = common.load_json(meta_path(d), {}) if os.path.isdir(d) else {}
    if old:
        check_owner(a, notes, old)
    a.focus = my_focus_id(notes)
    if a.resume == "auto":  # --resume alone: the worker's own saved session (also after the user attached)
        if not old.get("session_id"):
            raise common.BridgeError(f"worker {a.name} has no saved session: --resume <session_id>")
        a.resume = old["session_id"]
        a.model = a.model or old.get("model")
    a.cwd = a.cwd or old.get("cwd")
    brief = read_brief_checked(a)
    backend = choose_backend(a, old)
    a.permission_mode = a.permission_mode or (native.default_mode() if backend is native else "bypassPermissions")
    args = (a, notes, d, old, brief, lambda sid: own(notes, sid, a.name))
    if backend is headless:
        headless.start(*args)
    else:
        backend.start(*args, session_name(notes))


def read_brief_checked(a):
    """Validate --cwd first, then read the brief (a wrong call must not eat stdin)."""
    if not a.cwd or not os.path.isabs(a.cwd) or not os.path.isdir(a.cwd):
        raise common.BridgeError(f"--cwd must be an absolute path of an existing folder: {a.cwd}")
    return read_brief(a)


def cmd_send(a, notes):
    with worker_lock(notes, a.name):
        d = folder(notes, a.name)
        meta = load_meta(d)
        check_owner(a, notes, meta)
        text = "" if a.buffered else a.text if a.text is not None else sys.stdin.read()
        if not a.buffered:
            text = clean_text(text)
        if not a.buffered and not text.strip():
            raise common.BridgeError("empty message")
        backend = backend_of(meta)
        if a.buffered and backend is headless:
            raise common.BridgeError("--buffered is for a tmux worker whose brief waits for the user's dialog answer")
        if not a.buffered:
            guard_text(text, a.raw)
        backend.check_send(a, d, meta, text)
        if not a.buffered:
            record_sent(d, text)  # before it is typed: the Stop hook may read the transcript at once
        backend.deliver(a, d, meta, text)


def blocked(mark):
    """True when what start printed since LINES[mark] needs the user. A native worker's mode-mismatch or mode-unknown
    line only says a SendMessage would be held: `run` and `ask` type into the pane, so they go on."""
    for line in LINES[mark:]:
        fields = line.split("\t")
        if fields[0] == "NEEDS_USER" and fields[2:3] not in (["mode-mismatch"], ["mode-unknown"]):
            return True
    return False


def await_report(a, notes, mark):
    """wait --full for `run` and `ask`; True when a RESULT came (not TIMEOUT or NEEDS_USER)."""
    a.full = True
    cmd_wait(a, notes)
    return any(line.startswith("RESULT\t") for line in LINES[mark:])


class Interrupted(BaseException):
    """SIGTERM or SIGINT reached `run`: not an Exception, so no broad `except Exception` below swallows it."""


def on_signal(signum, frame):
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)  # a second signal must not cut the clean-up short
    raise Interrupted(signum)


def cmd_run(a, notes):
    mark = len(LINES)
    began = False  # set once `run` itself is about to start the worker: only then is there something of its own to stop
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, on_signal)
    try:
        with worker_lock(notes, a.name):
            d = folder(notes, a.name)
            old = common.load_json(meta_path(d), {}) if os.path.isdir(d) else {}
            if old:
                check_owner(a, notes, old)
                live = headless.state_of(old) if backend_of(old) is headless else tmuxb.state_and_busy(old)[0]
                if live in ("alive", "dialog"):
                    raise common.BridgeError(f"worker {a.name} is running: `worker.py ask --name {a.name} --message -` sends it a "
                                             f"follow-up and waits for the answer; `worker.py stop --name {a.name}` first to start over")
            began = True
            start_locked(a, notes)
        if not blocked(mark) and await_report(a, notes, mark) and not a.keep:
            cmd_stop(a, notes)
    except Interrupted:
        interrupted(a, notes, began)


def interrupted(a, notes, began):
    """`run` was cut by a signal: stop the worker it started (as `stop` does) unless --keep, and say so in one line."""
    d = folder(notes, a.name)
    meta = common.load_json(meta_path(d), {}) if began and os.path.isdir(d) else {}
    if not meta or meta.get("stopped"):
        return out("INTERRUPTED", a.name, "not-started", "-")
    if not a.keep:
        try:
            cmd_stop(a, notes)
        except common.BridgeError as e:
            out("ERROR", e)
    out("INTERRUPTED", a.name, "kept" if a.keep else "stopped", meta.get("session_id") or "-")


def cmd_ask(a, notes):
    meta = load_meta(folder(notes, a.name))
    mark = len(LINES)
    a.text = None if a.message == "-" else a.message  # "-": stdin, as send does
    a.queue = a.raw = a.buffered = a.force = False
    a.pane = True
    tmuxlike = backend_of(meta) is not headless
    # A turn that ended (or still runs) before this message is not its answer: the wait starts from here.
    before = tmuxb.transcript_size(meta) if tmuxlike else headless.sync_point(folder(notes, a.name), meta)
    cmd_send(a, notes)
    if tmuxlike:
        update_meta(folder(notes, a.name), wait_off=before)
    else:
        update_meta(folder(notes, a.name), wait_off=before[0], wait_skip=before[1])
    await_report(a, notes, mark)


def cmd_target(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    if backend_of(meta) is not native:
        raise common.BridgeError(f"worker {a.name} is not a native worker: `worker.py send --name {a.name}` reaches it")
    a.any_focus = False  # the address of another focus's worker is never printed
    check_owner(a, notes, meta)
    native.target(a, d, meta)


def cmd_wait(a, notes):
    d = folder(notes, a.name)
    backend_of(load_meta(d)).wait(a, notes, d)


def cmd_read(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    backend_of(meta).read(a, notes, d, meta)


def cmd_status(a, notes):
    root = os.path.join(notes, "workers")
    names = [a.name] if a.name else sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))) \
        if os.path.isdir(root) else []
    if not names:
        out("NO_CLI_WORKERS")
    for name in names:
        d = folder(notes, name)
        meta = load_meta(d)
        backend_of(meta).status(SimpleNamespace(name=name), d, meta)


def cmd_stop(a, notes):
    with worker_lock(notes, a.name):
        d = folder(notes, a.name)
        meta = load_meta(d)
        check_owner(a, notes, meta)
        backend_of(meta).stop(a, d, meta)
        if not a.keep:
            disown(notes, meta)


def cmd_attach(a, notes):
    with worker_lock(notes, a.name):
        d = folder(notes, a.name)
        meta = load_meta(d)
        if backend_of(meta) is not headless:
            raise common.BridgeError(f"worker {a.name} is in a tmux pane, the user already has it: worker.py viewer")
        check_owner(a, notes, meta)
        headless.attach(a, d, meta)


def cmd_resume(a, notes):
    with worker_lock(notes, a.name):
        d = folder(notes, a.name)
        meta = load_meta(d)
        check_owner(a, notes, meta)
        if backend_of(meta) is headless:
            a.resume, a.cwd, a.backend, a.model = "auto", None, "headless", None
            a.permission_mode = a.permission_mode or "bypassPermissions"
            return start_locked(a, notes)
        brief = read_brief(a) if a.brief else ""
        a.focus = my_focus_id(notes)
        backend_of(meta).resume(a, notes, d, meta, session_name(notes), brief, lambda: own(notes, meta["session_id"], a.name))


def cmd_viewer(a, notes):
    tmuxb.need_tmux()
    tmuxb.viewer(session_name(notes), a.viewer, a.detach, notes, a.rebalance)
    tmuxb.say_view()


def main(argv):
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--notes")
    shared.add_argument("--name")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name, func, needs_name=True):
        p = sub.add_parser(name, parents=[shared])
        p.set_defaults(func=func, needs_name=needs_name)
        return p

    start = command("start", cmd_start)
    start.add_argument("--cwd")
    start.add_argument("--brief", required=True)
    start.add_argument("--backend", choices=("tmux", "headless", "native"))
    start.add_argument("--model")
    start.add_argument("--resume", nargs="?", const="auto")
    start.add_argument("--permission-mode")
    start.add_argument("--viewer", choices=("split", "cc", "plain", "none"), default="split")
    start.add_argument("--any-focus", action="store_true")
    send = command("send", cmd_send)
    send.add_argument("--text")
    send.add_argument("--queue", action="store_true")
    send.add_argument("--raw", action="store_true")
    send.add_argument("--buffered", action="store_true")
    send.add_argument("--force", action="store_true")
    send.add_argument("--pane", action="store_true")
    send.add_argument("--any-focus", action="store_true")
    wait = command("wait", cmd_wait)
    wait.add_argument("--timeout", type=float, default=WAIT_DEFAULT_S)
    wait.add_argument("--full", action="store_true")
    run = command("run", cmd_run)
    run.add_argument("--cwd")
    run.add_argument("--brief", required=True)
    run.add_argument("--backend", choices=("tmux", "headless", "native"))
    run.add_argument("--model")
    run.add_argument("--permission-mode")
    run.add_argument("--viewer", choices=("split", "cc", "plain", "none"), default="split")
    run.add_argument("--any-focus", action="store_true")
    run.add_argument("--keep", action="store_true")
    run.add_argument("--timeout", type=float, default=WAIT_DEFAULT_S)
    run.set_defaults(resume=None)
    ask = command("ask", cmd_ask)
    ask.add_argument("--message", required=True)
    ask.add_argument("--keep", action="store_true")
    ask.add_argument("--any-focus", action="store_true")
    ask.add_argument("--timeout", type=float, default=WAIT_DEFAULT_S)
    read = command("read", cmd_read)
    read.add_argument("--all", action="store_true")
    read.add_argument("--history", action="store_true")
    read.add_argument("--follow", action="store_true")
    read.add_argument("--lines", type=int, default=60)
    read.add_argument("--timeout", type=float, default=600)
    command("status", cmd_status, needs_name=False)
    command("target", cmd_target)
    stop = command("stop", cmd_stop)
    stop.add_argument("--keep", action="store_true")
    stop.add_argument("--any-focus", action="store_true")
    attach = command("attach", cmd_attach)
    attach.add_argument("--permission-mode", default="bypassPermissions")
    attach.add_argument("--any-focus", action="store_true")
    resume = command("resume", cmd_resume)
    resume.add_argument("--brief")
    resume.add_argument("--permission-mode")
    resume.add_argument("--force", action="store_true")
    resume.add_argument("--any-focus", action="store_true")
    viewer = command("viewer", cmd_viewer, needs_name=False)
    viewer.add_argument("--viewer", choices=("split", "cc", "plain", "none"), default="split")
    viewer.add_argument("--detach", action="store_true")
    viewer.add_argument("--rebalance", action="store_true")
    died = sub.add_parser("_died")  # the pane-died hook of the tmux server; prints nothing
    died.add_argument("--pane")
    died.add_argument("--server")  # the master's own tmux socket (absent: the bridge server)
    died.add_argument("--status")

    a = parser.parse_args(argv)
    if a.cmd == "_died":
        try:
            tmuxb.died(a)
        except Exception:
            pass  # a hook never gets in the way
        sys.exit(0)
    try:
        if a.needs_name and not a.name:
            raise common.BridgeError(f"{a.cmd} needs --name")
        notes = common.notes_dir(a.notes)
        a.func(a, notes)
    except common.BridgeError as e:
        out("ERROR", e)
        code = 2
    else:
        code = 0
    for line in common.with_do(LINES):
        print(line)
    sys.exit(code)


if __name__ == "__main__":
    main(sys.argv[1:])
