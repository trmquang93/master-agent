#!/usr/bin/env python3
"""CLI workers: real `claude` sessions started in a project's folder, so that project's CLAUDE.md is loaded,
and kept talking to (an `Agent` subagent has no cwd, and `claude -p` alone is one-shot). The tool only starts a
session at a given absolute --cwd and carries messages both ways: no worktrees, claims, plan checks or git.

Two backends, same verbs: `tmux` (default) runs the interactive claude in a pane of a dedicated tmux server that
the user can watch and type in (worker_tmux.py); `headless` runs `claude -p` on a pipe, invisible (worker_headless.py).
--backend picks one (also BRIDGE_BACKEND); tmux missing: headless with a NOTICE line (explicit --backend tmux: ERROR).
The backend is saved in <notes>/workers/<name>/meta.json (older workers have none: headless). Every worker is
registered with the focus as `cli_<session id>` (the id its Stop hook reports) before its brief is sent. The
claude process gets the master's environment minus its identity (bridge_common.SCRUB_ENV). BRIDGE_CLAUDE uses
another claude binary (split like a shell command; tests use fakes).

Commands (all take [--notes N]; NAME = [a-z0-9][a-z0-9_.-]*)
  start --name NAME --cwd ABS_REPO --brief - [--backend tmux|headless] [--model M] [--permission-mode MODE]
        [--viewer cc|plain|none] [--resume [SESSION_ID]]
        The brief (the whole text, never a file) comes from stdin and is the first user message. bypassPermissions
        is the default; MODE overrides it. tmux: prints STARTED name session_id tmux %pane, opens the iTerm viewer
        when none is attached (VIEWER_OPENED, VIEWER_ATTACHED or VIEWER_FAILED; --viewer none skips it), waits for
        the input box and types the brief. A dialog in the pane (the folder-trust prompt is never answered by the
        tool) prints NEEDS_USER name dialog and keeps the brief in tmux's memory: after the user answered it, run
        `send --name NAME --buffered`. headless: waits up to 30 s for the session, prints STARTED name session_id
        pid. --resume continues a session (a CLI restart, or after the user attached a headless one): without an id
        it takes the worker's own saved session, cwd, model and backend. A dead, stopped, gone or attached worker's
        name may be reused. Reading the result: `wait`.
  send --name NAME [--text T] [--queue] [--raw] [--buffered]
        one more user message (T, else stdin). SENT name. Refused (ERROR) when the worker is dead, gone, stopped,
        attached or shows a dialog. tmux: also `ERROR busy` while the worker works (a message typed into a working
        pane joins that turn: one combined answer): --queue sends it anyway; a message that is one line starting
        with / or ! is refused (--raw sends it); `ERROR not_submitted` when the pane never started the turn.
        headless: messages queue in the pipe, each gets its own result. --buffered: the brief NEEDS_USER held.
  wait --name NAME [--timeout S]   block until the next finished turn not shown yet, print RESULT name is_error
                                   text (newlines shown as \\n). Run it with the Bash tool in the background: its
                                   exit wakes the master. TIMEOUT name S when S (default 3600) passes; NEEDS_USER
                                   when a dialog waits; ERROR when the worker is dead, gone or attached
  read --name NAME [--lines N] [--history] [--all] [--follow [--timeout S]]
                                   tmux: SCREEN name text for the pane's last N lines (default 60, secrets
                                   redacted); --history: the transcript since the last read as TEXT name text and
                                   TOOL name tool detail lines, --all from the start. headless: those events
                                   (--all: from the start; --follow keeps printing until S, default 600, passes or
                                   the process ends). Never raw JSON. Ends with READ name state count
  status [--name NAME]             CLI_WORKER name alive|dead|gone|dialog|stopped|attached backend pane cwd
                                   session_id busy=yes|no|- last=<s>s. dead (process ended, pane kept) or gone
                                   (pane missing): PANE_GONE name state, then `resume`
  resume --name NAME [--brief -]   continue the worker's session (same id, same owner): a dead pane is respawned,
                                   a gone one gets a new pane; the optional message follows the prompt. headless:
                                   the same as `start --resume` (--brief - required)
  stop --name NAME                 tmux: kill the pane. headless: terminate the process group, remove the fifo
                                   and pid file. The transcript stays: `resume` continues it. WORKER_STOPPED
  viewer [--viewer cc|plain|none] [--detach]
                                   tmux: open an iTerm window on the focus's session (-CC: native splits; plain:
                                   a normal tmux attach), once: VIEWER_OPENED / VIEWER_ATTACHED / VIEWER_FAILED
                                   (+ the manual command). --detach: VIEWER_DETACHED, the workers keep running.
                                   Detach, never close the window: closing a -CC window kills its panes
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
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import worker_headless as headless  # noqa: E402
import worker_tmux as tmuxb  # noqa: E402
from worker_util import LINES, folder, load_meta, meta_path, out, record_sent  # noqa: E402

WAIT_DEFAULT_S = 3600


def backend_of(meta):
    return tmuxb if meta.get("backend") == "tmux" else headless


def choose_backend(a, old):
    """The backend of a new worker: --backend, BRIDGE_BACKEND, the old worker's when resuming, else tmux."""
    asked = a.backend or os.environ.get("BRIDGE_BACKEND")
    if asked:
        return tmuxb if asked == "tmux" else headless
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
        ns = SimpleNamespace(worker=worker, name=name, worktree=None, branch=None, pr=None, docs_pr=None, remove=False)
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            focus.cmd_own(ns, notes, me)
    except common.BridgeError as e:
        raise common.BridgeError(f"the worker runs but no focus owns it ({e}); run: focus.py own --worker {worker} --name {name}")


def session_name(notes):
    """The tmux session of this master's focus."""
    mine = focus.my_focus(focus.load_all(notes), common.identity())
    return "bridge-" + mine["id"]


# -- commands ---------------------------------------------------------------
def read_brief(a):
    if a.brief != "-":
        raise common.BridgeError("--brief must be `-`: the brief comes from stdin, never from a file")
    brief = sys.stdin.read()
    if not brief.strip():
        raise common.BridgeError("empty brief on stdin")
    return brief


def cmd_start(a, notes):
    d = folder(notes, a.name)
    old = common.load_json(meta_path(d), {}) if os.path.isdir(d) else {}
    if a.resume == "auto":  # --resume alone: the worker's own saved session (also after the user attached)
        if not old.get("session_id"):
            raise common.BridgeError(f"worker {a.name} has no saved session: --resume <session_id>")
        a.resume = old["session_id"]
        a.model = a.model or old.get("model")
    a.cwd = a.cwd or old.get("cwd")
    brief = read_brief_checked(a)
    backend = choose_backend(a, old)
    args = (a, notes, d, old, brief, lambda sid: own(notes, sid, a.name))
    if backend is tmuxb:
        tmuxb.start(*args, session_name(notes))
    else:
        headless.start(*args)


def read_brief_checked(a):
    """Validate --cwd first, then read the brief (a wrong call must not eat stdin)."""
    if not a.cwd or not os.path.isabs(a.cwd) or not os.path.isdir(a.cwd):
        raise common.BridgeError(f"--cwd must be an absolute path of an existing folder: {a.cwd}")
    return read_brief(a)


def cmd_send(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    text = "" if a.buffered else a.text if a.text is not None else sys.stdin.read()
    if not a.buffered and not text.strip():
        raise common.BridgeError("empty message")
    backend = backend_of(meta)
    if a.buffered and backend is headless:
        raise common.BridgeError("--buffered is for a tmux worker whose brief waits for the user's dialog answer")
    backend.check_send(a, d, meta, text)
    if not a.buffered:
        record_sent(d, text)  # before it is typed: the Stop hook may read the transcript at once
    backend.deliver(a, d, meta, text)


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
    d = folder(notes, a.name)
    meta = load_meta(d)
    backend_of(meta).stop(a, d, meta)


def cmd_attach(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    if backend_of(meta) is not headless:
        raise common.BridgeError(f"worker {a.name} is in a tmux pane, the user already has it: worker.py viewer")
    headless.attach(a, d, meta)


def cmd_resume(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    if backend_of(meta) is headless:
        a.resume, a.cwd, a.backend, a.model = "auto", None, "headless", None
        a.permission_mode = a.permission_mode or "bypassPermissions"
        return cmd_start(a, notes)
    brief = read_brief(a) if a.brief else ""
    tmuxb.resume(a, notes, d, meta, session_name(notes), brief)


def cmd_viewer(a, notes):
    tmuxb.need_tmux()
    tmuxb.viewer(session_name(notes), a.viewer, a.detach)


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
    start.add_argument("--backend", choices=("tmux", "headless"))
    start.add_argument("--model")
    start.add_argument("--resume", nargs="?", const="auto")
    start.add_argument("--permission-mode", default="bypassPermissions")
    start.add_argument("--viewer", choices=("cc", "plain", "none"), default="cc")
    send = command("send", cmd_send)
    send.add_argument("--text")
    send.add_argument("--queue", action="store_true")
    send.add_argument("--raw", action="store_true")
    send.add_argument("--buffered", action="store_true")
    wait = command("wait", cmd_wait)
    wait.add_argument("--timeout", type=float, default=WAIT_DEFAULT_S)
    read = command("read", cmd_read)
    read.add_argument("--all", action="store_true")
    read.add_argument("--history", action="store_true")
    read.add_argument("--follow", action="store_true")
    read.add_argument("--lines", type=int, default=60)
    read.add_argument("--timeout", type=float, default=600)
    command("status", cmd_status, needs_name=False)
    command("stop", cmd_stop)
    attach = command("attach", cmd_attach)
    attach.add_argument("--permission-mode", default="bypassPermissions")
    resume = command("resume", cmd_resume)
    resume.add_argument("--brief")
    resume.add_argument("--permission-mode")
    viewer = command("viewer", cmd_viewer, needs_name=False)
    viewer.add_argument("--viewer", choices=("cc", "plain", "none"), default="cc")
    viewer.add_argument("--detach", action="store_true")
    died = sub.add_parser("_died", parents=[shared])  # the pane-died hook of the tmux server; prints nothing
    died.add_argument("--pane")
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
