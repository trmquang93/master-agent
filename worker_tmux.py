"""tmux backend of worker.py: one real interactive `claude` per tmux pane, so the user can watch (and type in) every
worker while the master sends, reads and waits through tmux alone. Not a CLI; worker.py dispatches here when the
worker's meta.json says backend "tmux".

Two homes for the panes. A master that runs inside tmux (`master_pane`: $TMUX, $TMUX_PANE, the pane's tty is the
master's own, tmux >= 3.3) uses ITS OWN server, addressed `-S <socket>` (`bind`; meta.json `server` and `master_pane`
record it, `session` is the session id `$N`): the first worker is split to the right of the master pane, the next
ones stack under it (`new_pane_master`), nothing global is set on the user's server (pane-level remain-on-exit and
pane-died hook), `viewer` hides the column (`break-pane`) and brings it back (`join-pane`). Otherwise (and for every
worker that has no `server`) the dedicated server below. The rest of this text is the dedicated server.

Server: `tmux -L <socket> -f /dev/null` (socket `bridge`, BRIDGE_TMUX_SOCKET overrides; the user's tmux.conf is
never loaded, so it cannot change pane behavior), one session `bridge-<focus id>` per focus, a window holds at most
4 panes. Sessions are always targeted exact (`=bridge-ab` never reaches `bridge-abc`), panes by id. Pane options
`@worker` (name) and `@notes` identify the worker; `%N` alone is never trusted (ids restart with the server). tmux
is BRIDGE_TMUX (split like a command), else /opt/homebrew/bin/tmux, /usr/local/bin/tmux, then PATH. The viewer is
made with osascript (BRIDGE_OSASCRIPT overrides): by default (`split`) a split on the RIGHT of the master's own
iTerm pane running a plain `tmux attach`, so the master's tab is two columns: the master, and the workers stacked in
one tmux window (even-vertical). The split is made only when the master really is in that pane: TERM_PROGRAM is
iTerm.app, $TMUX is unset, ITERM_SESSION_ID names an iTerm session whose `tty` is the master's own terminal (fds 0-2,
else the first parent process with one, `ps`: BRIDGE_PS overrides); else a NOTICE and the `cc` window (a new iTerm
window, tmux -CC). The split starts the user's shell and types the attach command into it (`... && exit`: the pane
survives a failing command, its id is readable, a clean detach closes it). The viewer's own client is remembered as
session option `@viewer_iterm` (`<iTerm id|window> <tty>`): only it counts as shown and `--detach` detaches only it,
a phone's or the user's other client is never counted or detached. One `viewer` at a time per session, under
<notes>/state/viewer-<session>.lock. New panes never move what the user sees (`-d`: the current window and the active
pane stay); only live panes count against the 4 per window; the stacked layout is applied only while the panes are
still evenly stacked (a dragged border stays) and needs each pane at least MIN_PANE_ROWS rows, else a new window. The
server and its panes get the master's
environment minus every CLAUDE* and BRIDGE_* variable but the few bridge_common.KEEP_ENV names. The pane command
sets CLAUDE_CONFIG_DIR itself (`env CLAUDE_CONFIG_DIR=<master's>`, or `env -u` when the master has none): a pane gets
the server's environment, which may hold another master's account; meta.json `account` records it, `status` prints
`acct=`, and start/resume print a NOTICE when the server's value differed. `resume` runs the pane under the dir that
holds the session (claude finds it nowhere else): meta `account` if recorded, else the dir of its transcript
(worker_util.resume_account), else the master's; a NOTICE when that is not the master's.
Server options set on every start: remain-on-exit on (a dead pane keeps its last screen), exit-empty off, and a
`pane-died` hook running `worker.py _died --pane %N`. No pane data (a path, a name) is ever put into the hook's
shell text: `_died` reads `@worker` and `@notes` from the pane itself, through tmux argv.

State: <notes>/workers/<name>/{meta.json, sent.jsonl}. A brief or message never touches argv, send-keys or a file:
stdin -> `load-buffer` (a buffer named for this one send, deleted by the paste) -> `paste-buffer -p` (bracketed
paste) -> Enter. The text is cleaned first (worker_util.clean_text): tmux would paste an ESC as a literal `^[`.
The pane's state is read from its live bottom region only, never the whole screen: a dialog is its title line,
the cursor on a numbered option and nothing below but options and a footer; busy is a spinner status line
`<glyph> ... esc to interrupt` among the last lines (above the input box), a transcript that just moved, or a
send under 2 s ago. Text a worker prints (source, a PR) that mentions those words is neither.
The native backend (worker_native.py) is this backend plus a stable `--name`: its workers have meta.json backend
"native" and every function here serves both (BACKENDS); `start` takes `extra`, a function of the new session id
that returns the meta fields native adds (backend, agent_name, mode_offset).
"""
import collections
import contextlib
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
from worker_util import acct_label, account, folder, load_meta, one_line, out, record_sent, redact, render, result_out, resume_account, update_meta  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
DEFAULT_SOCKET = "bridge"
PER_WINDOW = 4
BACKENDS = ("tmux", "native")  # meta.json `backend` values served by this module
READY_WAIT_S = float(os.environ.get("BRIDGE_TMUX_READY_S", "60"))
SUBMIT_WAIT_S = float(os.environ.get("BRIDGE_TMUX_SUBMIT_S", "3"))
PAUSE_S = float(os.environ.get("BRIDGE_TMUX_PAUSE", "0.4"))  # between the paste and Enter
BUSY_SEND_S = float(os.environ.get("BRIDGE_TMUX_BUSY_S", "2"))  # a send this recent: the TUI has not repainted yet
BUSY_FILE_S = float(os.environ.get("BRIDGE_TMUX_FILE_S", "1.5"))  # a transcript this fresh: a turn is writing it
BUSY_MARK = "esc to interrupt"
# The first line of each dialog the tool never answers (it must START the line: the title is a box line of its own).
DIALOG_TITLES = re.compile(r"(?:Quick safety check:\s*)?(?:Is this a project you created or one you trust|Do you trust the files"
                           r"|WARNING: Claude Code running in Bypass Permissions mode|Bypass Permissions mode"
                           r"|Another Claude session sent a message)", re.I)
# The folder-trust dialog of the real CLI (2.1.347) is NOT numbered: `❯ No, exit` / `  Yes, I trust this folder` (older
# versions numbered them); the cursor starts on "No, exit", so an Enter typed into it ends the pane.
TRUST_OPTION = r"(?:No, exit|Yes, I trust this folder)"
TRUST_TITLES = re.compile(r"(?:Quick safety check:\s*)?(?:Is this a project you created or one you trust|Do you trust the files)", re.I)
CURSOR_OPTION = re.compile(r"[❯>]\s*(?:\d+\.\s+\S|" + TRUST_OPTION + ")")  # the selected row of a list
LIST_OR_FOOTER = re.compile(r"(?:[❯>]\s*)?(?:\d+\.\s+.*|" + TRUST_OPTION + r")|(?:Enter|Esc|Press|Use|Tab|↑|↓).*", re.I)
STATUS_LINES = 6  # the live part of the screen: the status line sits above the 3-line input box and a hint line
PROMPT = "❯"  # the input box
NOFILE_S = float(os.environ.get("BRIDGE_TMUX_NOFILE_S", "30"))  # no transcript this long: `wait` reads the screen


def socket():
    return os.environ.get("BRIDGE_TMUX_SOCKET") or DEFAULT_SOCKET


_SERVER = ""  # the tmux server `tmux()` talks to: "" = the dedicated `bridge` server, else a socket path (-S: the master's own)


def bind(target):
    """Point `tmux()` at a worker's server: a meta dict (its `server`, absent = `bridge`) or a socket path."""
    global _SERVER
    _SERVER = target if isinstance(target, str) else (target or {}).get("server") or ""


# -- running tmux -----------------------------------------------------------
def find_tmux():
    """The tmux command (a list) or None."""
    override = os.environ.get("BRIDGE_TMUX")
    if override:
        cmd = shlex.split(override)
        return cmd if cmd and (shutil.which(cmd[0]) or os.path.isfile(cmd[0])) else None
    for path in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"):
        if os.access(path, os.X_OK):
            return [path]
    found = shutil.which("tmux")
    return [found] if found else None


def available():
    return find_tmux() is not None


def need_tmux():
    cmd = find_tmux()
    if not cmd:
        raise common.BridgeError("tmux not found (brew install tmux); BRIDGE_TMUX names another one")
    return cmd


def tmux(*args, stdin=None, check=True):
    """Run one tmux command on the bound server (see `bind`): the bridge server, with the master's identity scrubbed
    from its environment (the server and every pane inherit it) and no user config (-f /dev/null), or the master's
    own tmux by `-S <socket>` (its config applies, nothing global is set on it).
    Returns stdout; with check=False returns None when tmux failed (no server, no such pane)."""
    head = ["-S", _SERVER] if _SERVER else ["-L", socket(), "-f", "/dev/null"]  # -f: only the first call (the server's start) loads
    cmd = need_tmux() + head + list(args)
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=common.worker_env(), timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        if check:
            raise common.BridgeError(f"tmux failed: {e}")
        return None
    if r.returncode != 0:
        if check:
            raise common.BridgeError(f"tmux {args[0]} failed: {one_line(r.stderr.strip() or r.stdout.strip())}")
        return None
    return r.stdout


def exact(session):
    """A session as an exact-match tmux target: `bridge-ab` alone would also reach `bridge-abc`."""
    return "=" + session


def viewer_command(session, mode="split"):
    """The command an iTerm window or split (or the user) runs to see the session: `cc` is control mode. The
    exact target is quoted: an unquoted `=name` word is zsh's command-path expansion (`zsh: name not found`)."""
    flags = ["-CC"] if mode == "cc" else []
    head = " ".join(shlex.quote(x) for x in need_tmux() + ["-L", socket()] + flags + ["attach", "-t"])
    return head + " '" + exact(session).replace("'", "'\\''") + "'"


# -- panes ------------------------------------------------------------------
# @notes is last: a folder name may hold a newline, which cuts the line there
FIELDS = "#{pane_id}\t#{session_name}\t#{window_id}\t#{pane_dead}\t#{pane_dead_status}\t#{@worker}\t#{session_id}\t#{@notes}"


def panes():
    """Every pane of the bound server: dicts; [] when no server runs."""
    text = tmux("list-panes", "-a", "-F", FIELDS, check=False) or ""
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 8:
            rows.append(dict(zip(("id", "session", "window", "dead", "status", "worker", "sid", "notes"), parts)))
    return rows


def find_pane(meta):
    """The pane of this worker (id, session (name, or id `$N` in the master's tmux) and @worker must all match), else
    None: it is gone."""
    bind(meta)
    for row in panes():
        if row["id"] == meta.get("pane") and meta.get("session") in (row["session"], row["sid"]) and row["worker"] == meta.get("name"):
            return row
    return None


def capture(pane, lines=0):
    """The pane's text: the visible screen, or with `lines` that many lines of scrollback too. State checks use
    the screen only: a cleared screen leaves old status lines in the scrollback."""
    scroll = ["-S", f"-{lines}"] if lines else []
    return tmux("capture-pane", "-p", "-J", "-t", pane, *scroll, check=False) or ""


def tail_of(text, n=5):
    return [l for l in text.splitlines() if l.strip()][-n:]


def transcript(meta):
    return common.find_transcript(meta.get("session_id"))


def file_age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except (OSError, TypeError):
        return 1e9


def live_lines(text):
    return [l.strip().strip("│| ").strip() for l in tail_of(text, 16)]


def trust_options(text):
    """The unnumbered folder-trust options (`❯ No, exit` directly followed by `Yes, I trust this folder`, nothing but a
    footer after them) are on screen: true even when the title has scrolled out (a short or narrow pane). The cursor
    is on `No, exit`, so its `❯` is no input box."""
    tail = live_lines(text)
    for i, line in enumerate(tail[:-1]):
        if re.fullmatch(r"[❯>]\s*No, exit", line, re.I) and re.fullmatch(r"Yes, I trust this folder", tail[i + 1], re.I):
            return all(LIST_OR_FOOTER.fullmatch(l) for l in tail[i + 2:])
    return False


def prompt_shown(text):
    """The input box is in the live region (a `❯` that is not the cursor of the trust options)."""
    return any(PROMPT in l and not re.match(r"[❯>]\s*No, exit", l.strip().strip("│| ").strip(), re.I)
               for l in tail_of(text, STATUS_LINES)) and not trust_options(text)


def dialog_title(text):
    """The title line of a dialog the tool never answers that is on screen, else "": it starts a line in the live
    bottom region, the cursor is on an option under it, and nothing but options and a footer line follows. The same
    words in a worker's output (source, a PR, a quoted list) are followed by more output or the input box."""
    tail = live_lines(text)
    for i, line in enumerate(tail):
        if not DIALOG_TITLES.match(line):
            continue
        rest = tail[i + 1:]
        cursor = next((j for j, l in enumerate(rest) if CURSOR_OPTION.match(l)), None)
        if cursor is not None and all(LIST_OR_FOOTER.fullmatch(l) or not l for l in rest[cursor + 1:]):
            return line
    return ""


def dialog_shown(text):
    return bool(dialog_title(text)) or trust_options(text)


def trust_shown(text):
    """The dialog is the folder-trust question (first claude in a folder): its first option is `No, exit`."""
    return bool(TRUST_TITLES.match(dialog_title(text))) or trust_options(text)


def needs_dialog(name, pane, buffered):
    """The NEEDS_USER line of a pane that showed a dialog: `trust` (with the one step) or the generic `dialog`."""
    if trust_shown(capture(pane)):
        out("NEEDS_USER", name, "trust", f"open the pane and answer the folder-trust question once (the cursor starts on "
            f"`No, exit`: pick Yes); then " + (f"`worker.py send --name {name} --buffered` types the brief"
            if buffered else "send the brief again") + f" (if the pane ended: `worker.py resume --name {name}`)")
    else:
        out("NEEDS_USER", name, "dialog")


def busy_shown(text):
    """The status line of a working pane: a spinner glyph, then text, `esc to interrupt`; it sits above the input
    box, so only the last few lines count, and a plain line that merely says the words does not."""
    for line in tail_of(text, STATUS_LINES):
        line = line.strip().strip("│| ").strip()
        if line[:1] and (ord(line[0]) > 127 or line[0] == "*") and BUSY_MARK in line.lower():
            return True
    return False


def state_and_busy(meta):
    """(state, busy): state is alive|dead|gone|dialog|stopped."""
    bind(meta)
    if meta.get("stopped"):
        return "stopped", False
    row = find_pane(meta)
    if not row:
        return "gone", False
    if row["dead"] == "1":
        return "dead", False
    text = capture(row["id"])
    if dialog_shown(text):
        return "dialog", False
    busy = busy_shown(text) or time.time() - meta.get("last_send", 0) < BUSY_SEND_S \
        or file_age(transcript(meta)) < BUSY_FILE_S
    return "alive", busy


# -- server and pane creation ------------------------------------------------
def server_scrubbed(meta):
    """Scrubbed variable names in the environment of the master's own tmux server (global, and the session's): a
    pane gets the SERVER's environment, so a server started inside a claude shell would hand its identity to the
    worker. The dedicated server is started scrubbed: nothing to look up there."""
    if not _SERVER:
        return set()
    names = set()
    for args in (("-g",), ("-t", meta.get("session") or "")):
        for line in (tmux("show-environment", *args, check=False) or "").splitlines():
            name = line.lstrip("-").partition("=")[0]
            if common.scrubbed(name):
                names.add(name)
    return names


def server_account(meta):
    """CLAUDE_CONFIG_DIR as the server would hand it to a new pane (the session's own value first, else the global
    one; '' = not set): what the pane would run under if the command did not override it."""
    for args in (("-t", meta["session"]) if meta.get("session") else None, ("-g",)):
        for line in (tmux("show-environment", *args, check=False) or "").splitlines() if args else ():
            name, eq, value = line.partition("=")
            if name.lstrip("-") == "CLAUDE_CONFIG_DIR":
                return value if eq else ""
    return ""


def account_notice(a, meta, acct=None):
    """A NOTICE when a running server's CLAUDE_CONFIG_DIR is not the one the worker runs under (the master's, or on
    resume where its session lives): the pane command overrode it."""
    acct = account() if acct is None else acct
    theirs = server_account(meta)
    if theirs != acct:
        out("NOTICE", f"tmux server has CLAUDE_CONFIG_DIR={theirs or '(unset)'}, worker {a.name} gets "
                      f"{acct or '(unset)'} (set in its pane command)")


def pane_command(meta, resume, acct=None):
    claude = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    if len(claude) == 1 and "/" not in claude[0]:
        claude = [shutil.which(claude[0]) or claude[0]]
    # TMUX and TMUX_PANE: a pane inherits the master's server and its own pane id, and a worker running worker.py
    # would take itself for a master (and a bare `tmux kill-server` would hit the user's server)
    gone = sorted(set(common.SCRUB_ENV) | {k for k in os.environ if common.scrubbed(k)} | server_scrubbed(meta) | {"TMUX", "TMUX_PANE"})
    # The account is the master's, set explicitly: a pane inherits the server's environment, and a server that
    # outlives its starter (or belongs to the user) may hold another master's CLAUDE_CONFIG_DIR. `env`: any tmux.
    acct = account() if acct is None else acct
    acct = ["CLAUDE_CONFIG_DIR=" + acct] if acct else ["-u", "CLAUDE_CONFIG_DIR"]
    cmd = ["env"] + [x for k in gone for x in ("-u", k)] + acct + claude
    cmd += ["--resume" if resume else "--session-id", meta["session_id"], "--permission-mode", meta["permission_mode"]]
    if meta.get("model"):
        cmd += ["--model", meta["model"]]
    if meta.get("agent_name"):  # native: the stable name `claude agents` lists the session by
        cmd += ["--name", meta["agent_name"]]
    return " ".join(shlex.quote(x) for x in cmd)


SOCKET_NAME = re.compile(r"[A-Za-z0-9_.-]+")
SOCKET_PATH = re.compile(r"/[A-Za-z0-9_./-]+")  # the master's tmux socket: pasted into the hook text, so plain characters only
PANE_ID = re.compile(r"%\d+")


def hook_command(server=""):
    """The shell text of the pane-died hook. Static: this python, worker.py, the tmux and socket of this server
    (all quoted here, once; `--server <path>` for the master's own tmux), and two numbers tmux fills in. Never a
    path or a name from a pane: tmux would paste them into the shell text, and a quote in a folder name would end
    the quoting (`_died` asks the pane itself)."""
    if server:
        where = ["--server", server]
    elif not SOCKET_NAME.fullmatch(socket()):
        raise common.BridgeError(f"BRIDGE_TMUX_SOCKET must match [A-Za-z0-9_.-]+: {socket()}")
    else:
        where = []
    tmux_cmd = " ".join(shlex.quote(x) for x in need_tmux())
    env = ["env", "BRIDGE_TMUX=" + tmux_cmd] + ([] if server else ["BRIDGE_TMUX_SOCKET=" + socket()])
    fixed = " ".join(shlex.quote(x) for x in env + [sys.executable, "-I", os.path.join(HERE, "worker.py"), "_died"] + where + ["--pane"])
    return fixed + " #{pane_id} --status=#{pane_dead_status}"  # a pane id (%N) and a number: tmux's own, never text


def server_setup():
    """Idempotent: keep the server alive when empty, keep dead panes, tell worker.py when a pane dies."""
    tmux("start-server", ";", "set-option", "-s", "exit-empty", "off", ";", "set-option", "-g", "remain-on-exit", "on",
         ";", "set-hook", "-g", "pane-died", "run-shell -b " + shlex.quote(hook_command()))


MIN_PANE_ROWS = 8  # a stacked pane shorter than this cuts claude's trust dialog off (its title scrolls out; the options are still recognised, but the user reads little): a new window instead


def layout_of(a):
    """The split viewer shows one column of panes (even-vertical); every other mode keeps the plain grid."""
    return "even-vertical" if getattr(a, "viewer", "split") == "split" else "tiled"


def window_panes(window):
    """(window height, [(pane id, pane height)]) of a tmux window, in order; (0, []) when it is not there."""
    text = tmux("list-panes", "-t", window, "-F", "#{pane_id}\t#{pane_height}\t#{window_height}", check=False) or ""
    rows = [l.split("\t") for l in text.splitlines()]
    rows = [r for r in rows if len(r) == 3 and r[1].isdigit() and r[2].isdigit()]
    return (int(rows[0][2]) if rows else 0), [(r[0], int(r[1])) for r in rows]


MIN_COLS = int(os.environ.get("BRIDGE_TMUX_MIN_COLS", "120"))  # narrower window (a phone): no right-hand column
MASTER_FIELDS = "#{pane_id}\t#{pane_tty}\t#{window_id}\t#{session_id}"


def version_ok():
    """tmux >= 3.3 (pane-level options and hooks, `-Z`, percentage sizes); a build with no number (next-x, master) passes."""
    try:
        text = subprocess.run(need_tmux() + ["-V"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    found = re.search(r"(\d+)\.(\d+)", text)
    return not found or (int(found.group(1)), int(found.group(2))) >= (3, 3)


def master_pane():
    """The master's own tmux pane: ({server: socket path, pane, window, session: `$N`}, "") when this process runs in
    a pane of the user's tmux, else (None, why): why "" = not in tmux (or BRIDGE_TMUX_MASTER=0), else the reason a
    $TMUX that is set cannot be used (a stale TMUX_PANE, a dead server, an old tmux): the caller says so and falls
    back to the bridge server. The pane's tty must be the master's own terminal: pane ids repeat across servers,
    and a copied environment names somebody else's pane. Looked up on every call, nothing about it is saved."""
    if os.environ.get("BRIDGE_TMUX_MASTER") == "0" or not os.environ.get("TMUX"):
        return None, ""
    sock, pane = os.environ["TMUX"].split(",")[0], os.environ.get("TMUX_PANE", "")
    if not SOCKET_PATH.fullmatch(sock) or not PANE_ID.fullmatch(pane):
        return None, "TMUX or TMUX_PANE is not usable"
    if not version_ok():
        return None, "tmux is older than 3.3"
    before = _SERVER
    bind(sock)
    row = (tmux("display-message", "-p", "-t", pane, MASTER_FIELDS, check=False) or "").rstrip("\n").split("\t")
    if len(row) != 4 or row[0] != pane:
        bind(before)
        return None, f"TMUX_PANE {pane} is not a pane of tmux {sock} (stale environment, or the server is gone)"
    if not master_tty() or row[1] != master_tty():
        bind(before)
        return None, f"pane {pane} is not this master's own terminal (a copied environment)"
    return {"server": sock, "pane": row[0], "window": row[2], "session": row[3]}, ""


def window_column(master):
    """(width, height, zoomed, column) of the master's window: the column is the panes of that window with
    `@bridge_master` = the master's pane id (and a worker name), top to bottom, as [id, top, height, dead]; nothing
    about it is stored. (0, 0, False, []) when the window cannot be read."""
    size = (tmux("display-message", "-p", "-t", master["pane"], "#{window_width}\t#{window_height}\t#{window_zoomed_flag}",
                 check=False) or "").rstrip("\n").split("\t")
    if len(size) != 3 or not size[0].isdigit() or not size[1].isdigit():
        return 0, 0, False, []
    rows = (tmux("list-panes", "-t", master["window"], "-F", "#{pane_id}\t#{pane_top}\t#{pane_height}\t#{pane_dead}\t#{@worker}\t#{@bridge_master}",
                 check=False) or "").splitlines()
    rows = [r.split("\t") for r in rows if r.count("\t") == 5]
    column = sorted((r[:4] for r in rows if r[4] and r[5] == master["pane"] and r[1].isdigit() and r[2].isdigit()), key=lambda r: int(r[1]))
    return int(size[0]), int(size[1]), size[2] == "1", column


def column_slot(master):
    """Where the next worker goes in the master's window: (direction `h` right of the master | `v` under the last
    worker, target pane, even: the column may be evened out, zoomed) or None: no room (window narrower than MIN_COLS,
    4 live workers, a pane would get fewer than MIN_PANE_ROWS rows): the caller opens a tmux window."""
    width, height, zoomed, column = window_column(master)
    if width < MIN_COLS:
        return None
    if not column:
        return "h", master["pane"], False, zoomed
    if len([r for r in column if r[3] != "1"]) >= PER_WINDOW or (height - len(column)) // (len(column) + 1) < MIN_PANE_ROWS:
        return None
    heights = [int(r[2]) for r in column]
    return "v", column[-1][0], not zoomed and max(heights) - min(heights) <= 1, zoomed  # a dragged border stays


def even_column(master, slot, pane):
    """After a split under the last worker: even out the column (`select-layout -E`) unless it was left alone
    (a dragged border, a zoom). Only when the halves are uneven: tmux spreads the next level up, the master's
    width too, when the column is already even."""
    if slot and slot[0] == "v" and slot[2]:
        heights = [int(r[2]) for r in window_column(master)[3]]
        if heights and max(heights) - min(heights) > 1:
            tmux("select-layout", "-E", "-t", pane, check=False)


def new_pane_master(master, name, notes, cwd, command, column=True):
    """A pane for the worker in the master's own tmux: the first one `split-window -h -l 50%` right of the master's
    pane, the next ones stacked under it, all with `-d` (the master keeps focus) and, only in a zoomed window, `-Z`
    (it stays zoomed: `-Z` zooms an unzoomed window); the column is evened with `select-layout -E` (only itself, the master's width never changes) unless the
    user dragged a border or zoomed. No room, or `column` False (`--viewer plain|none`): `new-window -d`, one window
    for the worker (C-b n). Nothing global is set on the user's server: `remain-on-exit` and the pane-died hook
    are pane options. Under a lock: two starts must not both see an empty column."""
    target = ["-P", "-F", "#{pane_id}"]
    lock = "column-" + re.sub(r"[^0-9A-Za-z]", "_", master["session"] + "-" + master["window"]) + ".lock"
    with common.locked(os.path.join(notes, "state", lock)):
        slot = column_slot(master) if column else None
        if slot and slot[0] == "h":
            pane = tmux("split-window", "-d", "-h", "-l", "50%", *(["-Z"] * slot[3]), "-t", slot[1], "-c", cwd, *target, command)
        elif slot:
            pane = tmux("split-window", "-d", "-v", *(["-Z"] * slot[3]), "-t", slot[1], "-c", cwd, *target, command)
        else:
            pane = tmux("new-window", "-d", "-t", master["session"] + ":", "-n", name, "-c", cwd, *target, command)
        pane = pane.strip()
        for option, value in (("@worker", name), ("@notes", notes), ("@bridge_master", master["pane"]), ("remain-on-exit", "on")):
            if tmux("set-option", "-p", "-t", pane, option, value, check=False) is None:
                return pane  # a claude that exited at once took its pane along: `start` reports it (status: gone)
        tmux("set-hook", "-p", "-t", pane, "pane-died", "run-shell -b " + shlex.quote(hook_command(master["server"])))
        even_column(master, slot, pane)
    return pane


def new_pane(session, name, notes, cwd, command, layout="tiled", master=None, column=True):
    """A pane for the worker: the newest window of the session with room, else a new window (or session). Never
    moves what the user sees: `-d` on new-window and split-window keeps the attached client's current window and
    the active pane (the user's keystrokes stay in the pane they read). Only live panes count against the cap of
    4 (a dead one is kept by remain-on-exit). `layout` `even-vertical` (the split viewer: one column) is only
    applied while the panes are still evenly stacked (a border the user dragged stays) and needs each pane to stay
    at least MIN_PANE_ROWS high, else the worker gets a new window; `tiled` is the plain grid. `master` (from
    `master_pane`): the master's own tmux, see `new_pane_master`."""
    if master:
        return new_pane_master(master, name, notes, cwd, command, column)
    server_setup()
    rows = [r for r in panes() if r["session"] == session]
    ours = [r for r in rows if r["worker"] and r["dead"] != "1"]  # iTerm's -CC attach may add empty shell windows: never place a worker in one
    target = ["-P", "-F", "#{pane_id}"]
    if not rows:
        pane = tmux("new-session", "-d", "-s", session, "-n", name, "-c", cwd, "-x", "200", "-y", "50", *target, command)
    else:
        count = collections.Counter(r["window"] for r in ours)
        room = []
        for w in dict.fromkeys(r["window"] for r in ours):
            height, stacked = window_panes(w)
            if count[w] < PER_WINDOW and (layout != "even-vertical" or (height - len(stacked)) // (len(stacked) + 1) >= MIN_PANE_ROWS):
                room.append((w, stacked))
        if room:
            window, stacked = room[-1]
            heights = [h for _, h in stacked]
            keep = layout == "even-vertical" and max(heights) - min(heights) > 1  # the user dragged a border
            last = [r["id"] for r in ours if r["window"] == window][-1]
            pane = tmux("split-window", "-d", "-t", last, "-c", cwd, *target, command)
            if not keep:
                tmux("select-layout", "-t", window, layout, check=False)
        else:
            pane = tmux("new-window", "-d", "-t", exact(session) + ":", "-n", name, "-c", cwd, *target, command)
    pane = pane.strip()
    tmux("set-option", "-p", "-t", pane, "@worker", name)
    tmux("set-option", "-p", "-t", pane, "@notes", notes)
    tmux("select-pane", "-t", pane, "-T", name)
    return pane


def wait_ready(pane):
    """ready | dialog | timeout: the input box is showing and the pane is not working."""
    give_up = time.time() + READY_WAIT_S
    while True:
        text = capture(pane)
        if dialog_shown(text):
            return "dialog"
        if prompt_shown(text) and not busy_shown(text):
            return "ready"
        if time.time() >= give_up:
            return "timeout"
        time.sleep(0.5)


# -- typing into a pane ------------------------------------------------------
def transcript_size(meta):
    path = transcript(meta)
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def started_turn(meta, before):
    """The submit took: the status line shows work, the transcript grew, or the pane ended (`/exit`)."""
    give_up = time.time() + SUBMIT_WAIT_S
    while True:
        row = find_pane(meta)
        if not row or row["dead"] == "1" or transcript_size(meta) > before or busy_shown(capture(meta["pane"])):
            return True
        if time.time() >= give_up:
            return False
        time.sleep(0.25)


def submit(meta, d, buffer):
    """Paste the named tmux buffer into the pane (bracketed, so newlines stay in one message; -d deletes it, even
    when the paste fails) and press Enter."""
    before = transcript_size(meta)
    try:
        tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", meta["pane"])
    except common.BridgeError:
        tmux("delete-buffer", "-b", buffer, check=False)
        raise
    time.sleep(PAUSE_S)
    update_meta(d, last_send=time.time())
    tmux("send-keys", "-t", meta["pane"], "Enter")
    if not started_turn(meta, before):
        tmux("send-keys", "-t", meta["pane"], "Enter")
        if not started_turn(meta, before):
            raise common.BridgeError(f"not_submitted: worker {meta['name']}'s pane did not start a turn; look at it with "
                                     f"`worker.py read --name {meta['name']}` or the viewer")


def type_text(meta, d, text):
    buffer = f"send-{meta['name']}-{uuid.uuid4().hex[:8]}"  # one per send: two senders never share a buffer
    tmux("load-buffer", "-b", buffer, "-", stdin=text)
    submit(meta, d, buffer)


# -- viewer -----------------------------------------------------------------
def clients(session):
    """Every client attached to the session: {"tty": the client's terminal, "control": -CC}."""
    text = tmux("list-clients", "-t", exact(session), "-F", "#{client_tty}\t#{client_control_mode}", check=False) or ""
    rows = [l.split("\t") for l in text.splitlines() if l.strip()]
    return [{"tty": r[0], "control": r[-1].strip() == "1"} for r in rows]


def viewer_identity(session):
    """(iTerm unique id or "window", tty) of the viewer this tool opened for the session (session option
    @viewer_iterm, `<id> <tty>`), else ("", ""). Only this client counts as the viewer and is ever detached: a
    phone's Termius, a user's own `tmux attach` or an old -CC client are other people's."""
    parts = (tmux("show-options", "-v", "-t", exact(session) + ":", "@viewer_iterm", check=False) or "").split()
    return (parts[0], parts[1]) if len(parts) == 2 else ("", "")


def own_clients(session):
    tty = viewer_identity(session)[1]
    return [c for c in clients(session) if tty and c["tty"] == tty]


ITERM_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
TTY_PATH = re.compile(r"/dev/[A-Za-z0-9/_.-]+")
VIEWER_WAIT_S = float(os.environ.get("BRIDGE_TMUX_VIEWER_S", "8"))  # for the new viewer's tmux client to attach


def applescript_text(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def split_script(uuid_, tty, command):
    """AppleScript: split the iTerm session with unique id uuid_ (it must be on `tty`: the master's own terminal) to
    the right, same tab, in the user's shell, and type `command` there (the pane lives on when the command fails:
    its id is readable at once); the master's pane keeps the keyboard. Prints `OK <new unique id> <new tty>`,
    `NOTFOUND`, `WRONGTTY` or `NOTRUNNING`."""
    return "\n".join([
        'if application "iTerm" is not running then return "NOTRUNNING"',
        'tell application "iTerm"',
        '  repeat with w in windows',
        '    repeat with t in tabs of w',
        '      repeat with s in sessions of t',
        '        if (unique id of s) is "%s" then' % uuid_,
        '          if (tty of s) is not "%s" then return "WRONGTTY"' % tty,
        '          tell s to set n to (split vertically with default profile)',
        '          tell n to write text "%s"' % applescript_text(command),
        '          select s',
        '          return "OK " & (unique id of n) & " " & (tty of n)',
        '        end if',
        '      end repeat',
        '    end repeat',
        '  end repeat',
        '  return "NOTFOUND"',
        'end tell'])


def run_osascript(script):
    """(stdout, error): error is "" when osascript ran fine."""
    try:
        r = subprocess.run(shlex.split(os.environ.get("BRIDGE_OSASCRIPT") or "osascript") + ["-e", script],
                           capture_output=True, text=True, timeout=30)
        return r.stdout.strip(), "" if r.returncode == 0 else one_line((r.stderr or r.stdout).strip() or f"exit {r.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        return "", one_line(str(e))


def ps(*args):
    try:
        return subprocess.run(shlex.split(os.environ.get("BRIDGE_PS") or "ps") + list(args), capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def master_tty():
    """The terminal this master runs in ("/dev/ttysN"), or "". The viewer may run from a child without a
    controlling tty (pipes), so after fds 0-2 it walks up the parent processes to the first one that has one."""
    for fd in (0, 1, 2):
        try:
            return os.ttyname(fd)
        except OSError:
            pass
    pid = str(os.getpid())
    for _ in range(40):
        tty = ps("-o", "tty=", "-p", pid)
        if tty and tty not in ("?", "??"):
            return tty if tty.startswith("/dev/") else "/dev/" + tty
        pid = ps("-o", "ppid=", "-p", pid)
        if not pid.isdigit() or int(pid) <= 1:
            break
    return ""


def open_split(command):
    """Split the master's own iTerm pane to the right. Needs `TERM_PROGRAM=iTerm.app`, no $TMUX, an
    ITERM_SESSION_ID (`w0t0p0:<unique id>`) AND that iTerm session's tty to be the master's own terminal: a master in
    VS Code, Terminal.app or an old tmux inherits a stale id that names some other, unrelated pane.
    Returns (new iTerm unique id, its tty, "") or ("", "", why not): the caller falls back to a window then."""
    if os.environ.get("TERM_PROGRAM") != "iTerm.app" or os.environ.get("TMUX"):
        return "", "", "the master does not run directly in iTerm (TERM_PROGRAM is not iTerm.app, or it is inside tmux)"
    mine = os.environ.get("ITERM_SESSION_ID", "").rpartition(":")[2]
    if not ITERM_ID.fullmatch(mine):
        return "", "", "ITERM_SESSION_ID is missing: the master does not run in iTerm"
    tty = master_tty()
    if not TTY_PATH.fullmatch(tty):
        return "", "", "the master's own terminal could not be found"
    text, error = run_osascript(split_script(mine, tty, command))
    if error:
        return "", "", error
    parts = text.split()
    if len(parts) == 3 and parts[0] == "OK" and TTY_PATH.fullmatch(parts[2]):
        return parts[1], parts[2], ""
    why = {"NOTRUNNING": "iTerm is not running", "WRONGTTY": "ITERM_SESSION_ID is stale: that iTerm pane is not this master's terminal"}
    return "", "", why.get(text, "the master's iTerm pane was not found (closed?)")


def wait_client(session, tty=None, known=()):
    """The tty of the viewer's tmux client once it attached, else "": the split's own `tty`, or (a window) the
    first client not in `known`. Takes a moment: a second `viewer` right now must see it."""
    give_up = time.time() + VIEWER_WAIT_S
    while True:
        for c in clients(session):
            if (c["tty"] == tty) if tty else (c["tty"] and c["tty"] not in known):
                return c["tty"]
        if time.time() >= give_up:
            return ""
        time.sleep(0.2)


def no_client(session, command):
    """The NOTICE text when the viewer's pane opened but no client of it attached."""
    gone = tmux("has-session", "-t", exact(session), check=False) is None
    return (f"the viewer opened but no tmux client attached ({'the session is gone' if gone else 'tmux attach did not start there'}"
            f"; see the pane): run `{command}` by hand")


def master_viewer(master, mode, detach, notes):
    """The workers' column in the master's own tmux. `--detach` hides it: every column pane is broken out into a
    window of its own (`@bridge_hidden`), the workers keep running and the master is full width again (a phone's
    narrow screen); `viewer` joins the hidden panes back under the same placement rules as a new worker (a column
    of 4, MIN_COLS wide window). Panes in overflow windows stay where they are. `cc` has no meaning here (NOTICE)."""
    if mode == "none" and not detach:
        return
    bind(master["server"])
    rows = [r.split("\t") for r in (tmux("list-panes", "-a", "-F", "#{pane_id}\t#{window_id}\t#{@worker}\t#{@bridge_master}\t#{@bridge_hidden}",
                                         check=False) or "").splitlines()]
    mine = [r for r in rows if len(r) == 5 and r[2] and r[3] == master["pane"]]
    shown = [r for r in mine if r[1] == master["window"]]
    if mode == "cc" and not detach:
        out("NOTICE", "--viewer cc needs the bridge server: the workers are panes next to the master, as with split")
    if detach:
        for pane, _, name, _, _ in shown:
            tmux("break-pane", "-d", "-s", pane, "-n", name, check=False)
            tmux("set-option", "-p", "-t", pane, "@bridge_hidden", "1", check=False)
        out(*(("VIEWER_DETACHED", master["session"]) if shown else ("NOTICE", "no worker column to hide")))
        return
    hidden = [r for r in mine if r[4] == "1" and r[1] != master["window"]]
    joined = 0
    with common.locked(os.path.join(notes, "state", "column-" + re.sub(r"[^0-9A-Za-z]", "_", master["session"] + "-" + master["window"]) + ".lock")) \
            if notes else contextlib.nullcontext():
        for pane, _, _, _, _ in hidden:
            slot = column_slot(master)
            if not slot:
                break
            tmux("join-pane", "-d", *(("-h", "-l", "50%") if slot[0] == "h" else ("-v",)), "-s", pane, "-t", slot[1])
            tmux("set-option", "-p", "-t", pane, "-u", "@bridge_hidden", check=False)
            even_column(master, slot, pane)
            joined += 1
    if joined:
        out("VIEWER_OPENED", master["session"], "-", "column", f"joined={joined}")
    elif shown:
        out("VIEWER_ATTACHED", master["session"])
    elif not hidden:
        out("NOTICE", "no hidden workers: the workers are in the master's window or in their own tmux windows (C-b n)")
    if len(hidden) > joined:
        out("NOTICE", f"{len(hidden) - joined} hidden worker(s) stay in their own tmux windows: the window is under {MIN_COLS} columns, or the column is full")


def workers_in_users_tmux(notes):
    """Names of the live workers whose pane is in a user's own tmux (meta `server`): the bridge-server viewer shows
    none of them (the master runs outside tmux now)."""
    names = []
    for path in sorted(glob.glob(os.path.join(notes, "workers", "*", "meta.json"))):
        meta = common.load_json(path, None)
        if isinstance(meta, dict) and meta.get("backend") == "tmux" and meta.get("server") and not meta.get("stopped") and find_pane(meta):
            names.append(meta.get("name", "?"))
    return names


def viewer(session, mode="split", detach=False, notes=None):
    """Show the session. `split`: a pane to the right of the master's iTerm pane (same tab) running a plain tmux
    attach; `cc`: a new iTerm window with native splits (-CC); `plain`: a new window, plain attach. Only the client
    this tool opened counts as shown (once; one `viewer` at a time, under a lock) and is detached by `--detach`:
    other clients (a phone, the user's own attach) are never counted or detached. Detach ends only the client: the
    panes live in the tmux server, `viewer` shows them again. Never raises: workers run without it. `split`
    falls back to `cc` (NOTICE) when it cannot be opened (not in iTerm, a stale iTerm id, pane gone, iTerm off); a
    viewer that opened but never attached is a NOTICE, not a second window. In the master's own tmux there is no
    client to open or detach: see `master_viewer`."""
    master, _ = master_pane()
    if master:
        return master_viewer(master, mode, detach, notes)
    elsewhere = workers_in_users_tmux(notes) if notes else []
    if elsewhere:
        out("NOTICE", f"worker(s) {', '.join(elsewhere)} run in your own tmux (the master is not in it now): `viewer` shows only the "
                      f"bridge server; attach to that tmux to see them")
    bind("")
    if detach:
        ours = own_clients(session)
        for c in ours:
            tmux("detach-client", "-t", c["tty"], check=False)
        if ours:
            out("VIEWER_DETACHED", session)
        else:
            out("NOTICE", "no viewer opened by this tool is attached (other clients are left alone)")
        return
    if mode == "none":
        return
    with common.locked(os.path.join(notes, "state", "viewer-" + session + ".lock")) if notes else contextlib.nullcontext():
        if own_clients(session):
            out("VIEWER_ATTACHED", session)
            return
        if mode == "split":
            command = viewer_command(session, "plain")
            iterm_id, tty, why = open_split(command + " && exit")  # a clean detach closes the pane; a failure keeps it
            if iterm_id:
                tmux("set-option", "-t", exact(session) + ":", "@viewer_iterm", f"{iterm_id} {tty}", check=False)
                if wait_client(session, tty):
                    out("VIEWER_OPENED", session, command, "split", iterm_id)
                else:
                    out("NOTICE", no_client(session, command))
                return
            out("NOTICE", f"no split next to the master ({why}): opening an iTerm window instead")
            mode = "cc"
        command = viewer_command(session, mode)
        known = {c["tty"] for c in clients(session)}
        script = 'tell application "iTerm" to create window with default profile command "%s"' % applescript_text(command)
        _, error = run_osascript(script)
        if error:
            out("VIEWER_FAILED", error, command)
            return
        tty = wait_client(session, known=known)
        if tty:
            tmux("set-option", "-t", exact(session) + ":", "@viewer_iterm", "window " + tty, check=False)
            out("VIEWER_OPENED", session, command)
        else:
            out("NOTICE", no_client(session, command))


# -- verbs ------------------------------------------------------------------
def use_master(a):
    """The master's tmux pane when the master runs in tmux (see `master_pane`), and the tool talks to that server
    from now on; else None and the bridge server (a NOTICE says why when $TMUX is set but unusable). `--viewer cc`
    needs the bridge server: in the master's tmux it is the same as `split` (NOTICE)."""
    master, why = master_pane()
    if why:
        out("NOTICE", f"not using your tmux ({why}): the workers go to the bridge server")
    bind(master["server"] if master else "")
    if master and getattr(a, "viewer", "split") == "cc":
        out("NOTICE", "--viewer cc needs the bridge server: the worker is a pane next to the master, as with split")
    return master


def placement(master):
    """The meta.json fields that say where the worker lives: none for the bridge server (older workers have none)."""
    return {"server": master["server"], "session": master["session"], "master_pane": master["pane"]} if master else {}


def start(a, notes, d, old, brief, register, session, extra=None):
    need_tmux()
    if os.path.isdir(d):
        state, _ = state_and_busy(old) if old.get("backend") in BACKENDS else ("gone", False)
        if state in ("alive", "dialog"):
            raise common.BridgeError(f"worker {a.name} is running (pane {old.get('pane')}): send to it, or stop it first")
        if state == "dead":
            tmux("kill-pane", "-t", old["pane"], check=False)
        shutil.rmtree(d)
    sid = a.resume or str(uuid.uuid4())
    master = use_master(a)  # binds the server: the master's own tmux, else the bridge server
    meta = {"name": a.name, "backend": "tmux", "cwd": a.cwd, "session_id": sid, "model": a.model or "",
            "permission_mode": a.permission_mode, "session": session, "focus": a.focus, "started": common.now_iso(),
            "read_off": 0, "wait_off": 0}
    meta.update(placement(master))
    meta["account"] = account()
    meta.update(extra(sid) if extra else {})
    try:
        os.makedirs(d, mode=0o700)
    except FileExistsError:
        raise common.BridgeError(f"worker {a.name} exists (another start of it is running): `worker.py status --name {a.name}`")
    meta["pane"] = new_pane(session, a.name, notes, a.cwd, pane_command(meta, bool(a.resume)), layout_of(a), master,
                            getattr(a, "viewer", "split") in ("split", "cc"))
    common.write_json(os.path.join(d, "meta.json"), meta)
    os.chmod(os.path.join(d, "meta.json"), 0o600)
    out("STARTED", a.name, sid, meta["backend"], meta["pane"])
    account_notice(a, meta)
    register(sid)  # before the brief: the worker's first Stop is then `stop`, never `unowned`
    if master and not find_pane(meta):  # claude exited before the pane could be set up
        out("NOTICE", f"worker {a.name} ended at once (its pane is gone): `worker.py resume --name {a.name}` continues it")
        return
    if getattr(a, "viewer", "split") != "none" and not master:  # in the master's tmux the pane is already there
        viewer(session, a.viewer, notes=notes)
    record_sent(d, brief)
    ready = wait_ready(meta["pane"])
    if ready != "ready":
        tmux("load-buffer", "-b", "brief-" + a.name, "-", stdin=brief)  # server memory only, never a file
        update_meta(d, buffered=True)
        if ready == "dialog":
            needs_dialog(a.name, meta["pane"], True)  # never typed into: the brief only waits in the server's memory
        else:
            out("NEEDS_USER", a.name, "prompt-not-ready")
        return
    tmux("load-buffer", "-b", "brief-" + a.name, "-", stdin=brief)
    submit(meta, d, "brief-" + a.name)


def check_send(a, d, meta, text):
    state, busy = state_and_busy(meta)  # binds the worker's server
    name = a.name
    if state == "dialog" and not a.force:
        needs_dialog(name, meta["pane"], meta.get("buffered"))
        raise common.BridgeError(f"worker {name} shows a dialog only the user answers (in its pane); if the pane shows "
                                 f"none (misdetected), --force types anyway")
    if state not in ("alive", "dialog"):
        raise common.BridgeError(f"worker {name} is {state}: `worker.py resume --name {name}` continues it")
    if a.buffered and not meta.get("buffered"):
        raise common.BridgeError(f"worker {name} has no buffered brief")
    if busy and not (a.queue or a.force):
        raise common.BridgeError(f"busy: worker {name} is working; wait for its result (`worker.py wait --name {name}`), "
                                 f"or --queue to type it anyway (it joins the running turn: one combined answer); "
                                 f"--force when the pane is idle and this is a misdetection")
    if a.buffered and not a.force:  # the brief is pasted into the input box, so it must be there (as `start` waits for it)
        ready = wait_ready(meta["pane"])
        if ready != "ready":
            raise common.BridgeError(f"worker {name} is not at its input box ({ready}): answer its pane first, then "
                                     f"`worker.py send --name {name} --buffered` again")


def deliver(a, d, meta, text):
    bind(meta)
    if a.buffered:
        update_meta(d, buffered=False)
        submit(meta, d, "brief-" + a.name)
    else:
        type_text(meta, d, text)
    out("SENT", a.name)


def new_records(meta, offset):
    """(records, new offset): the complete transcript records from `offset`; a half-written line waits."""
    path, records, used = transcript(meta), [], 0
    if not path:
        return records, offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        used += len(raw)
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append((offset + used, record))
    return records, offset + used


def assistant_text(record):
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text").strip()


def interrupt_mark(record):
    """A user pressed Esc: the transcript gets a user record `[Request interrupted by user]` (and no end_turn)."""
    if record.get("type") != "user" or record.get("isSidechain"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return isinstance(content, str) and content.strip().startswith("[Request interrupted by user")


def turn_end(meta):
    """(offset to continue from, text of the turn's last answer, interrupted) once a turn has ended since wait_off,
    else None. A turn ends with an assistant record whose stop_reason is end_turn, or is cut by Esc (the interrupt
    mark: `interrupted`, the text is what was said so far); the pane must be idle too (the Stop hooks and the
    trailing records come after it, so the offset is the end of the file as it is now)."""
    records, end = new_records(meta, meta.get("wait_off", 0))
    ended, interrupted, text = False, False, ""
    for _, record in records:
        if interrupt_mark(record):
            ended, interrupted = True, True
            continue
        message = record.get("message") if record.get("type") == "assistant" else None
        if not isinstance(message, dict) or record.get("isSidechain"):
            continue
        if message.get("stop_reason") != "stop_sequence":  # the synthetic "No response requested." of an interrupt
            text = assistant_text(record) or text
        if message.get("stop_reason") == "end_turn":
            ended, interrupted = True, False
    return (end, text, interrupted) if ended else None


def screen_result(text):
    """The last screen lines of an idle pane (a screen-derived result), or None while it is not clearly idle."""
    live = tail_of(text, STATUS_LINES)
    if not live or PROMPT not in "\n".join(live) or busy_shown(text) or dialog_shown(text):
        return None
    shown = [l.strip() for l in tail_of(text, 12) if l.strip().strip("─━═│| ")]
    return "[from the screen, no transcript found] " + " | ".join(shown[-8:])


def wait(a, notes, d):
    give_up = time.time() + a.timeout
    no_file_since, last_screen = None, None
    while True:
        meta = load_meta(d)
        state, busy = state_and_busy(meta)
        if state == "dialog":
            out("NEEDS_USER", a.name, "dialog")
            return
        found = turn_end(meta)
        if found and not busy:
            update_meta(d, wait_off=found[0])
            result_out(a, found[1] or "no text")
            if found[2]:
                out("NOTICE", a.name, "interrupted: the turn was cut short with Esc; the text above is what it said so far")
            return
        if state != "alive":
            raise common.BridgeError(f"worker {a.name} is {state} and gave no result: `worker.py resume --name {a.name}` "
                                     f"continues it")
        # No transcript for NOFILE_S (another config dir, a moved file): the idle screen, steady for two polls, is the result.
        if transcript(meta):
            no_file_since = None
        elif no_file_since is None:
            no_file_since = time.time()
        elif time.time() - no_file_since >= NOFILE_S and not busy and meta.get("screen_for") != meta.get("last_send", 0):
            row = find_pane(meta)
            result = screen_result(capture(row["id"]) if row else "")
            if result and result == last_screen:
                update_meta(d, screen_for=meta.get("last_send", 0))
                result_out(a, result)
                return
            last_screen = result
        if time.time() >= give_up:
            out("TIMEOUT", a.name, int(a.timeout))
            return
        time.sleep(1)


def read(a, notes, d, meta):
    state, _ = state_and_busy(meta)
    if a.follow:
        raise common.BridgeError("--follow is for headless workers; the pane is the live view (worker.py viewer)")
    if a.history or a.all:
        path = transcript(meta)
        if not path:
            raise common.BridgeError(f"no transcript for session {meta.get('session_id')} yet")
        records, offset = new_records(meta, 0 if a.all else meta.get("read_off", 0))
        render(a.name, records)
        update_meta(d, read_off=offset)
        shown = len(records)
    else:
        row = find_pane(meta)
        text = capture(row["id"], a.lines) if row else ""
        if not row:
            raise common.BridgeError(f"worker {a.name} is {state}: no screen; `worker.py read --name {a.name} --history` "
                                     f"shows its transcript")
        shown = 0
        for line in redact(text).rstrip().splitlines():
            out("SCREEN", a.name, one_line(line.rstrip()))
            shown += 1
    out("READ", a.name, state, f"lines={shown}")


def status(a, d, meta):
    state, busy = state_and_busy(meta)
    age = file_age(transcript(meta))
    last = int(age if age < 1e8 else min(common.age_seconds(meta.get("started")), 10 ** 9))
    out("CLI_WORKER", a.name, state, meta.get("backend", "tmux"), meta.get("pane", "-"), meta.get("cwd", "-"), meta.get("session_id") or "-",
        "busy=" + ("yes" if busy else "no"), f"last={last}s", "acct=" + acct_label(meta))
    if state in ("dead", "gone"):
        out("PANE_GONE", a.name, state)
    elif state == "dialog":
        needs_dialog(a.name, meta["pane"], meta.get("buffered"))


def stop(a, d, meta):
    if find_pane(meta):  # binds
        tmux("kill-pane", "-t", meta["pane"], check=False)
    tmux("delete-buffer", "-b", "brief-" + a.name, check=False)  # a brief waiting for a dialog answer must not stay in memory
    update_meta(d, stopped=True)
    out("WORKER_STOPPED", a.name, meta.get("session_id") or "-")


def resume(a, notes, d, meta, session, brief, register):
    """The same session id in a pane again: the dead pane is respawned in place, a gone one gets a new pane."""
    need_tmux()
    state, _ = state_and_busy(meta)  # binds the worker's server
    if state in ("alive", "dialog"):
        raise common.BridgeError(f"worker {a.name} is running (pane {meta.get('pane')}): send to it")
    tmux("delete-buffer", "-b", "brief-" + a.name, check=False)  # on the worker's own server, before use_master rebinds
    acct = resume_account(meta)  # the session lives in one config dir: claude finds it only there
    if acct != account():
        out("NOTICE", f"worker {a.name} resumes under CLAUDE_CONFIG_DIR={acct or '(unset)'} (where its session is), "
                      f"the master's is {account() or '(unset)'}")
    if meta.get("buffered") and not brief:
        out("NOTICE", f"the brief that waited for the dialog answer was dropped: send it again with `worker.py send --name {a.name}`")
    probe = meta if meta.get("server") else {**meta, "session": session}  # a bridge pane of another focus is not found
    row = find_pane(probe) if state == "dead" else None
    if row:  # respawned in place: same server
        tmux("respawn-pane", "-k", "-t", row["id"], "-c", meta["cwd"], pane_command(probe, True, acct))
        pane, where = row["id"], {"session": probe["session"]}
    else:  # a gone pane: a new one where the master is now (its own tmux, else the bridge server)
        master = use_master(a)
        where = {"server": "", "master_pane": "", **placement(master)} if master else {"server": "", "session": session}
        meta = {**meta, **where}
        pane = new_pane(session, a.name, notes, meta["cwd"], pane_command(meta, True, acct), layout_of(a), master,
                        getattr(a, "viewer", "split") in ("split", "cc"))
    meta = update_meta(d, pane=pane, focus=a.focus, stopped=False, buffered=False, account=acct, **where)
    out("STARTED", a.name, meta["session_id"], meta.get("backend", "tmux"), pane)
    account_notice(a, meta, acct)
    register()  # `stop` took the worker out of its focus: a resumed one is owned again
    if brief:
        record_sent(d, brief)
        ready = wait_ready(pane)
        if ready != "ready":
            if ready == "dialog":
                needs_dialog(a.name, pane, False)
            else:
                out("NEEDS_USER", a.name, "prompt-not-ready")
            return
        type_text(meta, d, brief)


def pane_option(pane, option):
    """A pane option's value as tmux stores it (a path may hold any character, a newline too), or None."""
    text = tmux("show-options", "-p", "-v", "-t", pane, option, check=False)
    return None if text is None else text[:-1] if text.endswith("\n") else text


def died(a):
    """The pane-died hook: the pane's process ended. Tell the owning focus as a stop, so the master looks.
    The worker's name and notes folder come from the pane's own options (argv to tmux, no shell)."""
    server = getattr(a, "server", None) or ""
    if not PANE_ID.fullmatch(a.pane or "") or (server and not SOCKET_PATH.fullmatch(server)):
        return
    bind(server)
    name, notes = pane_option(a.pane, "@worker"), pane_option(a.pane, "@notes")
    if not notes or not name or not os.path.isabs(notes):
        return
    d = folder(notes, name)
    meta = common.load_json(os.path.join(d, "meta.json"), None)
    if not meta or meta.get("backend") not in BACKENDS or meta.get("stopped") or meta.get("pane") != a.pane \
            or (meta.get("server") or "") != server:
        return
    host = "cli_" + meta["session_id"]
    owner = focus.owner_of(focus.load_all(notes), host) or focus.owner_of(focus.load_all(notes), meta["session_id"])
    if owner:
        common.append_line(os.path.join(notes, "focus", owner["id"], "state", "inbox.jsonl"),
                           {"type": "stop", "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": meta["session_id"],
                            "host": host, "cwd": meta["cwd"], "text": f"[pane ended, exit status {a.status or '?'}]"})
