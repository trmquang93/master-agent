"""tmux backend of worker.py: one real interactive `claude` per tmux pane, so the user can watch (and type in) every
worker while the master sends, reads and waits through tmux alone. Not a CLI; worker.py dispatches here when the
worker's meta.json says backend "tmux".

Two homes for the panes. A master that runs inside tmux (`master_pane`: $TMUX, $TMUX_PANE, the pane's tty is the
master's own, tmux >= 3.3) uses ITS OWN server, addressed `-S <socket>` (`bind`; meta.json `server` and `master_pane`
record it, `session` is the session id `$N`): the first worker is split to the right of the master pane, the next
ones join it there as a grid (`new_pane_master`, see Grid below), nothing global is set on the user's server (pane-level
remain-on-exit and pane-died hook), `viewer` hides the grid (`break-pane`) and brings it back (`join-pane`). Otherwise (and for every
worker that has no `server`) the dedicated server below. The rest of this text is the dedicated server.

Server: `tmux -L <socket> -f /dev/null` (socket `bridge`, BRIDGE_TMUX_SOCKET overrides; the user's tmux.conf is
never loaded, so it cannot change pane behavior), one session `bridge-<focus id>` per focus, every worker in ONE window
(see Grid). Sessions are always targeted exact (`=bridge-ab` never reaches `bridge-abc`), panes by id. Pane options
`@worker` (name) and `@notes` identify the worker; `%N` alone is never trusted (ids restart with the server). tmux
is BRIDGE_TMUX (split like a command), else /opt/homebrew/bin/tmux, /usr/local/bin/tmux, then PATH. The viewer is
made with osascript (BRIDGE_OSASCRIPT overrides): by default (`split`) a split on the RIGHT of the master's own
iTerm pane running a plain `tmux attach`, so the master's tab is two columns: the master, and the workers' grid in
one tmux window. The split is made only when the master really is in that pane: TERM_PROGRAM is
iTerm.app, $TMUX is unset, ITERM_SESSION_ID names an iTerm session whose `tty` is the master's own terminal (fds 0-2,
else the first parent process with one, `ps`: BRIDGE_PS overrides); else a NOTICE and the `cc` window (a new iTerm
window, tmux -CC). The split starts the user's shell and types the attach command into it (`... && exit`: the pane
survives a failing command, its id is readable, a clean detach closes it). The viewer's own client is remembered as
session option `@viewer_iterm` (`<iTerm id|window> <tty>`): only it counts as shown and `--detach` detaches only it,
a phone's or the user's other client is never counted or detached. One `viewer` at a time per session, under
<notes>/state/viewer-<session>.lock. New panes never move what the user sees (`-d`: the current window and the active
pane stay). The
server and its panes get the master's
environment minus every CLAUDE* and BRIDGE_* variable but the few bridge_common.KEEP_ENV names. The pane command
sets CLAUDE_CONFIG_DIR itself (`env CLAUDE_CONFIG_DIR=<master's>`, or `env -u` when the master has none): a pane gets
the server's environment, which may hold another master's account; meta.json `account` records it, `status` prints
`acct=`, and start/resume print a NOTICE when the server's value differed. `resume` runs the pane under the dir that
holds the session (claude finds it nowhere else): meta `account` if recorded, else the dir of its transcript
(worker_util.resume_account), else the master's; a NOTICE when that is not the master's.
Grid: every worker (live or ended: an ended pane keeps its last screen) is visible at once, in the one window the viewer
shows (the master's window in the master's own tmux, the session's window on the bridge server): a new window is
opened for a worker only when the master's window is narrower than MIN_COLS (a phone), `--viewer plain|none` in the
master's tmux asks for one per worker, or tmux has no room left to split. All worker panes get the same size
(`grid_shape`, `grid_layout`): the shape is the one whose panes are nearest to TARGET_ASPECT columns per row (a terminal
cell is about twice as tall as wide) while each pane keeps MIN_PANE_COLS columns and MIN_PANE_ROWS rows (narrower, down
to NARROWEST_COLS, only when the rows would get too short), a grid that
fills preferred (193x104: 1 or 2 workers stacked, 4 in 2x2, 5 and 6 in 2 columns of 3, 9 in 3x3, never one column of
five strips). The master pane's width stays as it is. A worker count that does not fill the grid (5 in 2x3, 3 in 2x2)
leaves empty cells at the end of the last column: tmux cannot leave a cell empty, so they hold the STATUS BOARD, a
read-only pane (`board.py`: workers with state, last activity and PRs, open items; `select-pane -d`, pane option
`@bridge_board` = the master's pane id or `1`, `remain-on-exit off`) that is never a worker (no `@worker`, so `status`,
`stop` and `send` cannot reach it). It is made by the layout step when the cells are empty and a cell has at least
MIN_PANE_ROWS rows, killed when the workers fill the grid, when none is left or on `viewer --detach`, and made again
when the user closed it or it is not the last pane of the window (the layout string gives leaves in pane order).
`BRIDGE_TMUX_BOARD=0` has no board: the workers of the last column are taller. One `select-layout
<layout string>` lays it out again after EVERY change: a worker started (`start`, `resume` of a gone pane), `stop` (`kill_pane`;
also `start` over an ended pane and the native pane restart), `viewer` (join-back after `--detach`) and a pane of the
session's older second window pulled into the viewer window (`join-pane -d`; the empty window goes, and the client
follows the workers only when the window it showed went). The layout string needs the window's panes in pane order:
the master pane first (when it is not, or the window holds panes that are not this master's workers or board, the grid
is left as tmux has it). `start`, `resume`, `stop` and `viewer` print `VIEW <n> workers <columns>x<rows>`, then `board`
when the board is shown.
A layout the user made is kept: a window zoomed (`-Z`), or a border dragged. How it is detected (`grid_state`, asked
before each change): the grid mark `@bridge_grid` (pane option on the master pane in the user's tmux, window option
on the bridge server) holds `auto <pane ids>|<geometry>` after we laid out, `manual` once a change found a drag. A
change finds a drag when the pane set is the same as at our last layout, the geometry no longer is, and the panes are
no longer even (columns of equal width, equal heights within 2 cells: a window resize keeps that); a pane that came
or went outside this tool (closed by hand) is no drag, tmux only reflowed, and an old window with no mark is judged
by its geometry. A manual layout stays through every add and remove (`VIEW <n> workers manual layout`) until
`worker.py viewer --rebalance` lays it out once; from then on each change evens it again.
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
import math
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


def last_activity(meta):
    """Seconds since the worker's transcript last moved (since it started when it has none yet)."""
    age = file_age(transcript(meta))
    return int(age if age < 1e8 else min(common.age_seconds(meta.get("started")), 10 ** 9))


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


MIN_PANE_ROWS = 8  # a worker pane shorter than this cuts claude's trust dialog off (its title scrolls out)
MIN_PANE_COLS = 58  # narrower, and claude's dialogs and status line wrap over several lines (hard to read, and to check on screen); 58 lets a 120-column area hold two panes
NARROWEST_COLS = 40  # never narrower: below it a line of claude's UI wraps every few words (a pane between this and MIN_PANE_COLS only counts as short)
TARGET_ASPECT = 2.5  # columns per row of a balanced pane: a terminal cell is about twice as tall as wide, so 2.5 looks a little wider than tall
BOARD_ON = os.environ.get("BRIDGE_TMUX_BOARD", "1") != "0"  # 0: no status board, an unfilled grid gets taller panes in its last column
EVEN_TOL = 2  # cells: panes this close count as evenly laid out (a window resize rounds each pane on its own)
GRID_OPTION = "@bridge_grid"  # the grid's own mark (below): `auto <pane ids>|<geometry>` after we laid it out, `manual` once the user's layout is kept
BOARD_OPTION = "@bridge_board"  # pane option of the status board pane (the master's pane id; `1` on the bridge server): never a worker
VIEW = None  # (workers in the grid, shape, board shown) of the last grid this process looked at: shape is a list of panes per column, None = left as the user has it


def grid_shape(n, width, height, board=True):
    """Workers per column, left to right, for `n` workers in an area of width x height cells. Every candidate is a
    grid of `cols` columns (each pane NARROWEST_COLS wide at least) of ceil(n / cols) rows with no more empty cells
    than its last column has rows - 1. Candidates that keep each pane MIN_PANE_COLS wide and MIN_PANE_ROWS high come
    first (else the one with the least shortfall); of those the one whose panes are nearest to TARGET_ASPECT columns
    per row wins. The empty cells (tmux
    cannot leave a cell empty) are the last column's: the status board fills them (`board`: they cost little), else
    the workers of that column are taller (they cost more: a grid that fills is preferred)."""
    most = max(1, min(n, (width + 1) // (NARROWEST_COLS + 1)))
    best = None
    for cols in range(1, most + 1):
        rows = -(-n // cols)
        spare = cols * rows - n
        if spare > rows - 1:
            continue
        w, h = (width - (cols - 1)) / cols, (height - (rows - 1)) / rows
        # rows first (under 8 rows claude's dialog is cut off), then columns (cosmetic), both unrounded: a pane of 55
        # to 57 columns never ties with one of 58
        key = (max(0.0, MIN_PANE_ROWS - h) / MIN_PANE_ROWS, max(0.0, MIN_PANE_COLS - w) / MIN_PANE_COLS, abs(math.log(max(w, 1) / max(h, 1) / TARGET_ASPECT)) + (0.15 if board else 0.3) * spare, cols)
        if best is None or key < best[0]:
            best = key, cols, rows
    _, cols, rows = best
    return [rows] * (cols - 1) + [n - rows * (cols - 1)]


def spread(total, parts):
    """`parts` sizes that fill `total` cells with a border cell between them: they differ by at most one."""
    base, extra = divmod(total - (parts - 1), parts)
    return [base + (i < extra) for i in range(parts)]


def layout_checksum(body):
    csum = 0
    for ch in body:
        csum = (csum >> 1) + ((csum & 1) << 15)
        csum = (csum + ord(ch)) & 0xFFFF
    return "%04x" % csum


def grid_layout(width, height, shape, cells, anchor=None, anchor_width=0, board=None):
    """A tmux layout string (`select-layout`) for a window of width x height: the optional `anchor` pane (the master)
    at the left with its width unchanged, then one full-height column per entry of `shape`, equal widths, the panes
    of a column equal heights. The last column of a grid that does not fill has fewer workers: with a `board` pane it
    keeps the height of the other columns' cells for them and the board takes the empty cells below, else its workers
    share the column and are taller. tmux gives the leaves to the window's panes in pane order: `anchor`, then
    `cells`, then `board`."""
    def leaf(pane, w, h, x, y):
        return f"{w}x{h},{x},{y},{pane.lstrip('%')}"
    parts, x, ids = [], 0, iter(list(cells) + ([board] if board else []))
    if anchor:
        parts.append(leaf(anchor, anchor_width, height, 0, 0))
        x = anchor_width + 1
    rows = max(shape)
    for i, (count, w) in enumerate(zip(shape, spread(width - x, len(shape)))):
        sizes = spread(height, count)
        if board and i == len(shape) - 1 and count < rows:
            sizes = spread(height, rows)
            sizes = sizes[:count] + [sum(sizes[count:]) + rows - count - 1]
        if len(sizes) == 1:
            parts.append(leaf(next(ids), w, height, x, 0))
        else:
            kids, y = [], 0
            for h in sizes:
                kids.append(leaf(next(ids), w, h, x, y))
                y += h + 1
            parts.append(f"{w}x{height},{x},0[{','.join(kids)}]")
        x += w + 1
    body = parts[0] if len(parts) == 1 else f"{width}x{height},0,0{{{','.join(parts)}}}"
    return layout_checksum(body) + "," + body


GRID_FIELDS = "#{pane_id}\t#{pane_left}\t#{pane_top}\t#{pane_width}\t#{pane_height}\t#{pane_dead}\t#{@worker}\t#{@bridge_master}\t#{@bridge_hidden}\t#{@bridge_board}"


def grid_rows(window):
    """(width, height, zoomed, rows) of a tmux window; rows are its panes in the window's pane order (the order a
    layout string fills), each {id, left, top, w, h, dead, worker, master, hidden, board}. (0, 0, False, []) when unreadable."""
    rows = []
    for line in (tmux("list-panes", "-t", window, "-F", GRID_FIELDS, check=False) or "").splitlines():
        f = line.split("\t")
        if len(f) == 10 and all(x.isdigit() for x in f[1:5]):
            rows.append({"id": f[0], "left": int(f[1]), "top": int(f[2]), "w": int(f[3]), "h": int(f[4]), "dead": f[5] == "1",
                         "worker": f[6], "master": f[7], "hidden": f[8], "board": f[9]})
    size = (tmux("display-message", "-p", "-t", rows[0]["id"], "#{window_width}\t#{window_height}\t#{window_zoomed_flag}", check=False)
            or "").rstrip("\n").split("\t") if rows else []
    if len(size) != 3 or not size[0].isdigit() or not size[1].isdigit():
        return 0, 0, False, []
    return int(size[0]), int(size[1]), size[2] == "1", rows


def grid_digest(rows):
    return " ".join(r["id"] for r in rows) + "|" + " ".join(f"{r['left']}.{r['top']}.{r['w']}.{r['h']}" for r in rows)


def grid_is_even(cells, height, boards=()):
    """The worker panes (and the status board) form full-height columns (a column's panes share left and width): the
    columns have the same width and the worker panes of a column the same height (EVEN_TOL cells); the board is as tall
    as the empty cells it fills."""
    columns = {}
    for r in list(cells) + list(boards):
        columns.setdefault(r["left"], []).append(r)
    widths = [c[0]["w"] for c in columns.values()]
    if max(widths) - min(widths) > EVEN_TOL:
        return False
    for column in columns.values():
        heights = [r["h"] for r in column if not r["board"]]
        if any(r["w"] != column[0]["w"] for r in column) or (heights and max(heights) - min(heights) > EVEN_TOL) \
                or abs(sum(r["h"] for r in column) + len(column) - 1 - height) > EVEN_TOL:
            return False
    return True


def grid_get(store):
    """The grid mark of `store` (`-p` + the master pane in the user's tmux, `-w` + the window on the bridge server)."""
    flag, target = store
    return (tmux("show-options", flag, "-v", "-t", target, GRID_OPTION, check=False) or "").strip()


def grid_set(store, value):
    flag, target = store
    tmux("set-option", flag, "-t", target, GRID_OPTION, value, check=False)


def grid_cells(rows, anchor):
    """The worker panes the grid lays out: with an `anchor` (the master) its workers, else every pane of the window
    but the status board."""
    return [r for r in rows if r["worker"] and r["master"] == anchor] if anchor else [r for r in rows if not r["board"]]


def grid_boards(rows, anchor):
    """The status board panes of the window (of this master, with an `anchor`): never a worker."""
    return [r for r in rows if r["board"] == anchor] if anchor else [r for r in rows if r["board"]]


def grid_state(window, anchor, store):
    """Call BEFORE a pane is added or removed. True: the grid is ours to re-even after the change; False: the user
    dragged a border (left alone); None: the window is zoomed (left alone this time). How a manual layout is
    detected: the mark says `manual` (set when an earlier change found one); or, with the pane set unchanged since we
    laid the grid out, the geometry differs from what we laid out and is no longer even (a resize of the window
    keeps it even, so it is still ours; a pane that came or went outside this tool is no drag: tmux only reflowed).
    With no mark yet (windows of an older version) the geometry alone decides."""
    width, height, zoomed, rows = grid_rows(window)
    cells = grid_cells(rows, anchor)
    if zoomed:
        return None
    if not cells:
        return True
    saved = grid_get(store)
    if saved == "manual":
        return False
    if saved.startswith("auto "):
        ids, _, _ = saved[5:].partition("|")
        if ids != " ".join(r["id"] for r in rows) or saved[5:] == grid_digest(rows):
            return True
    return grid_is_even(cells, height, grid_boards(rows, anchor))


def board_for(notes, server, master, session):
    """(shell command, working folder) of the status board pane of a grid, or None when there is none to start (no
    notes folder, BRIDGE_TMUX_BOARD=0). The command runs board.py with the tmux and socket of this server, the way the
    pane-died hook does; the arguments say whose workers it lists (`master` pane in the user's tmux, else the bridge
    session)."""
    if not notes or not BOARD_ON:
        return None
    env = ["BRIDGE_TMUX=" + " ".join(shlex.quote(x) for x in need_tmux())]
    if not server:
        if not SOCKET_NAME.fullmatch(socket()):
            return None
        env.append("BRIDGE_TMUX_SOCKET=" + socket())
    argv = ["env"] + env + [sys.executable, "-I", os.path.join(HERE, "board.py"), "--notes", notes, "--server", server,
                            "--master", master, "--session", session]
    return " ".join(shlex.quote(x) for x in argv), notes


def new_board(board, anchor, after):
    """The status board pane (id) in the cell after the pane `after`: read-only (`select-pane -d`), closes with its
    process (`remain-on-exit off`: the next layout makes a new one), and carries `@bridge_board` so no worker verb sees
    it as one. None when tmux had no room or the pane is gone at once."""
    command, cwd = board
    pane = (tmux("split-window", "-d", "-t", after, "-c", cwd, "-P", "-F", "#{pane_id}", command, check=False) or "").strip()
    if not pane:
        return None
    for args in (("-p", "-t", pane, BOARD_OPTION, anchor or "1"), ("-p", "-t", pane, "remain-on-exit", "off")):
        if tmux("set-option", *args, check=False) is None:
            return None
    tmux("select-pane", "-d", "-t", pane, check=False)
    return pane


def regrid(window, anchor, store, allowed, board=None):
    """After a pane was added or removed: lay the grid out again (`allowed` is what `grid_state` said before the
    change). The anchor's width is kept; every worker pane gets the same size (see `grid_shape`). A grid that does not
    fill gets the status board (`board`, see `board_for`) in its empty cells; it is dropped when the workers fill the
    grid or are gone, and made again when it is needed. A layout the user made is kept (board and all) and marked
    `manual` until `worker.py viewer --rebalance`. True when laid out."""
    global VIEW
    width, height, zoomed, rows = grid_rows(window)
    cells, boards = grid_cells(rows, anchor), grid_boards(rows, anchor)
    head = [r for r in rows if r["id"] == anchor]
    if zoomed or allowed is None or (anchor and (not head or rows[0]["id"] != anchor or len(cells) + len(boards) + 1 != len(rows))):
        return False  # zoomed; the master is not the first pane or the window holds panes that are not ours
    if not cells:
        for r in boards:  # no worker left to show
            tmux("kill-pane", "-t", r["id"], check=False)
        return False
    if not allowed:
        grid_set(store, "manual")
        VIEW = (len(cells), None, bool(boards))
        return False
    used = head[0]["w"] + 1 if head else 0
    shape = grid_shape(len(cells), width - used, height, bool(board))
    per = max(shape)
    want = bool(board) and per * len(shape) > len(cells) and (height - (per - 1)) // per >= MIN_PANE_ROWS
    keep = boards[0]["id"] if want and len(boards) == 1 and rows[-1]["id"] == boards[0]["id"] else None
    for r in boards:
        if r["id"] != keep:
            tmux("kill-pane", "-t", r["id"], check=False)
    if want and not keep:
        keep = new_board(board, anchor, cells[-1]["id"])
    layout = grid_layout(width, height, shape, [r["id"] for r in cells], anchor, head[0]["w"] if head else 0, keep)
    if tmux("select-layout", "-t", window, layout, check=False) is None:
        return False
    grid_set(store, "auto " + grid_digest(grid_rows(window)[3]))
    VIEW = (len(cells), shape, bool(keep))
    return True


def say_view():
    """`VIEW <n> workers <columns>x<rows>`: how many workers the grid shows (or that it is left as the user has it)."""
    if VIEW and VIEW[0]:
        n, shape, board = VIEW
        out("VIEW", f"{n} worker{'s' if n != 1 else ''}",
            f"{len(shape)}x{max(shape)}" if shape else "manual layout (worker.py viewer --rebalance evens it)", *(["board"] * board))


def lock_for(notes, name):
    return common.locked(os.path.join(notes, "state", name)) if notes else contextlib.nullcontext()


def column_lock(master, notes):
    return lock_for(notes, "column-" + re.sub(r"[^0-9A-Za-z]", "_", master["session"] + "-" + master["window"]) + ".lock")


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


def column_slot(master, allowed):
    """Where the next worker goes in the master's window: ("h", [master pane], zoomed) to the right of the master while
    no worker is there, else ("v", targets, zoomed): the panes to split, best first (the last worker while the grid is
    ours, so the order stays; then the tallest: a border the user dragged may have left one too short to split).
    None: the window is narrower than MIN_COLS (a phone), the caller opens a tmux window."""
    width, height, zoomed, rows = grid_rows(master["window"])
    if width < MIN_COLS:
        return None
    cells = grid_cells(rows, master["pane"])
    if not cells:
        for r in grid_boards(rows, master["pane"]):  # its workers were closed by hand: splitting beside it would halve the master
            tmux("kill-pane", "-t", r["id"], check=False)
        return "h", [master["pane"]], zoomed
    first = [cells[-1]] if allowed else []
    return "v", [r["id"] for r in first + sorted((r for r in cells if r not in first), key=lambda r: -r["h"])], zoomed


def column_args(slot):
    return ["-h", "-l", "50%"] if slot[0] == "h" else ["-v"]


def split_column(slot, cwd, command):
    """A new pane (id) in the master's window at `slot`, or None when no target had room. `-d`: the master keeps
    focus; `-Z` only in a zoomed window (it stays zoomed)."""
    for target in slot[1]:
        pane = tmux("split-window", "-d", *column_args(slot), *(["-Z"] * slot[2]), "-t", target, "-c", cwd, "-P", "-F", "#{pane_id}", command,
                    check=False)
        if pane:
            return pane.strip()
    return None


def join_column(master, pane, allowed, notes=None):
    """Bring a worker pane of this master that sits in a window of its own into the master's window, then re-even.
    False: no room (window under MIN_COLS, zoomed) or tmux refused: it stays where it is."""
    slot = column_slot(master, allowed)
    if not slot or slot[2]:
        return False
    for target in slot[1]:
        if tmux("join-pane", "-d", *column_args(slot), "-s", pane, "-t", target, check=False) is not None:
            tmux("set-option", "-p", "-t", pane, "-u", "@bridge_hidden", check=False)
            regrid(master["window"], master["pane"], ("-p", master["pane"]), allowed,
                   board_for(notes, master["server"], master["pane"], master["session"]))
            return True
    return False


def column_strays(master, hidden=False):
    """[pane, window, name] of the workers of this master outside its window: with `hidden` those `viewer --detach`
    hid (@bridge_hidden), else the others (workers of an older version's second window, `--viewer plain|none`)."""
    rows = [r.split("\t") for r in (tmux("list-panes", "-a", "-F", "#{pane_id}\t#{window_id}\t#{@worker}\t#{@bridge_master}\t#{@bridge_hidden}",
                                         check=False) or "").splitlines()]
    return [[r[0], r[1], r[2]] for r in rows if len(r) == 5 and r[2] and r[3] == master["pane"] and r[1] != master["window"]
            and (r[4] == "1") == hidden]


def new_pane_master(master, name, notes, cwd, command, column=True):
    """A pane for the worker in the master's own tmux: the first one `split-window -h -l 50%` right of the master's
    pane, then the workers form a grid there: every worker is in the master's window, panes all the same size
    (see `grid_shape`: one column while each pane keeps MIN_PANE_ROWS rows, then more columns), the master pane keeps its
    width. After each add the grid is laid out again with one `select-layout` (a layout string) unless the user
    dragged a border (`grid_state`) or the window is zoomed (the new pane then splits with `-Z`: it stays zoomed).
    Workers of this master that sit in a window of their own (an older version's second window) are pulled in first;
    `viewer --detach` hidden ones stay hidden. All with `-d`: the master keeps focus. No column (`column` False:
    `--viewer plain|none`; a window narrower than MIN_COLS, a phone; no tmux room): `new-window -d`, one window for the
    worker (C-b n). Nothing global is set on the user's server: `remain-on-exit`, the pane-died hook and the grid mark
    are pane options. Under a lock: two starts must not both see an empty column."""
    store = ("-p", master["pane"])
    with column_lock(master, notes):
        allowed = grid_state(master["window"], master["pane"], store)
        if column:
            for stray, _, _ in column_strays(master):
                join_column(master, stray, allowed, notes)
        slot = column_slot(master, allowed) if column else None
        pane = split_column(slot, cwd, command) if slot else None
        if slot and not pane:
            out("NOTICE", f"no room for {name} in the master's window: it got a tmux window of its own (C-b n)")
        if not pane:
            pane = tmux("new-window", "-d", "-t", master["session"] + ":", "-n", name, "-c", cwd, "-P", "-F", "#{pane_id}", command).strip()
        for option, value in (("@worker", name), ("@notes", notes), ("@bridge_master", master["pane"]), ("remain-on-exit", "on")):
            if tmux("set-option", "-p", "-t", pane, option, value, check=False) is None:
                return pane  # a claude that exited at once took its pane along: `start` reports it (status: gone)
        tmux("set-hook", "-p", "-t", pane, "pane-died", "run-shell -b " + shlex.quote(hook_command(master["server"])))
        if slot and pane:
            regrid(master["window"], master["pane"], store, allowed, board_for(notes, master["server"], master["pane"], master["session"]))
    return pane


def bridge_main_window(rows):
    """The window of the bridge session that holds the workers: the one with the most, the first on a tie."""
    count = collections.Counter(r["window"] for r in rows if r["worker"])
    return next(w for w in count if count[w] == max(count.values()))


def bridge_join(session, main, allowed, strays, board=None):
    """Pull the worker panes `strays` (in other windows of the session) into the window `main`, re-evening after each.
    When the window the user looked at disappears, the client is moved to `main` (never otherwise)."""
    current = (tmux("display-message", "-p", "-t", exact(session) + ":", "#{window_id}", check=False) or "").strip()
    pulled = 0
    for pane in strays:
        for target in [r["id"] for r in sorted(grid_cells(grid_rows(main)[3], None), key=lambda r: -r["h"])]:
            if tmux("join-pane", "-d", "-v", "-s", pane, "-t", target, check=False) is not None:
                regrid(main, None, ("-w", main), allowed, board)
                pulled += 1
                break
    if pulled and current and current not in {r["window"] for r in panes() if r["session"] == session}:
        tmux("select-window", "-t", main, check=False)
    return pulled


def bridge_sync(session, notes, force=False):
    """The bridge server's workers all in ONE window, evenly: workers in other windows (an older version's second
    window) are pulled in, then the grid is laid out again unless the user dragged it (`force`: viewer --rebalance)."""
    bind("")
    with lock_for(notes, "grid-" + session + ".lock"):
        ours = [r for r in panes() if r["session"] == session and r["worker"]]
        if not ours:
            return
        main, board = bridge_main_window(ours), board_for(notes, "", "", session)
        allowed = True if force else grid_state(main, None, ("-w", main))
        pulled = bridge_join(session, main, allowed, [r["id"] for r in ours if r["window"] != main], board)
        if len(ours) > 1 and not pulled:
            regrid(main, None, ("-w", main), allowed, board)


def new_pane(session, name, notes, cwd, command, master=None, column=True):
    """A pane for the worker, always in the window that shows the others: one window per session, every worker (live
    or ended) in it, panes all the same size (`grid_shape`: one column, more columns when the panes would get shorter
    than MIN_PANE_ROWS; a near-square grid unless the viewer is the narrow `split` column). Workers of an older
    version's second window are pulled in. Never moves what the user sees: `-d` keeps the attached client's current
    window and the active pane (the user's keystrokes stay in the pane they read). `master` (from `master_pane`): the
    master's own tmux, see `new_pane_master`."""
    global VIEW
    if master:
        return new_pane_master(master, name, notes, cwd, command, column)
    server_setup()
    rows = [r for r in panes() if r["session"] == session]
    ours = [r for r in rows if r["worker"]]  # iTerm's -CC attach may add empty shell windows: never place a worker in one
    target = ["-P", "-F", "#{pane_id}"]
    with lock_for(notes, "grid-" + session + ".lock"):
        main, store, allowed, pane = None, None, None, None
        board = board_for(notes, "", "", session)
        if not rows:
            pane = tmux("new-session", "-d", "-s", session, "-n", name, "-c", cwd, "-x", "200", "-y", "50", *target, command)
            VIEW = (1, [1], False)
        elif ours:
            main = bridge_main_window(ours)
            store = ("-w", main)
            allowed = grid_state(main, None, store)
            bridge_join(session, main, allowed, [r["id"] for r in ours if r["window"] != main], board)
            cells = grid_cells(grid_rows(main)[3], None)
            first = [cells[-1]] if allowed and cells else []
            for r in first + sorted((r for r in cells if r not in first), key=lambda r: -r["h"]):
                pane = tmux("split-window", "-d", "-t", r["id"], "-c", cwd, *target, command, check=False)
                if pane:
                    break
            if not pane:
                out("NOTICE", f"no room for {name} in the window of the others: it got a tmux window of its own (C-b n)")
        if not pane:  # no worker window yet (only shell windows), or no room
            pane, main = tmux("new-window", "-d", "-t", exact(session) + ":", "-n", name, "-c", cwd, *target, command), None
        pane = pane.strip()
        tmux("set-option", "-p", "-t", pane, "@worker", name)
        tmux("set-option", "-p", "-t", pane, "@notes", notes)
        tmux("select-pane", "-t", pane, "-T", name)
        if main:
            regrid(main, None, store, allowed, board)
    return pane


def kill_pane(meta, notes=None):
    """Kill a worker's pane, then lay out the grid it leaves again (unless the user dragged it): the other panes grow
    to the same size. A pane that is not in the grid's window is only killed."""
    row = find_pane(meta)  # binds the worker's server
    if not row:
        return
    window, anchor = row["window"], (meta.get("master_pane") or None) if meta.get("server") else None
    if anchor:
        if (tmux("display-message", "-p", "-t", anchor, "#{window_id}", check=False) or "").strip() != window:
            tmux("kill-pane", "-t", meta["pane"], check=False)
            return
        lock, store = column_lock({"session": meta["session"], "window": window}, notes), ("-p", anchor)
    else:
        lock, store = lock_for(notes, "grid-" + meta["session"] + ".lock"), ("-w", window)
    board = board_for(notes, meta.get("server") or "", anchor or "", meta["session"])
    with lock:
        allowed = grid_state(window, anchor, store)
        tmux("kill-pane", "-t", meta["pane"], check=False)
        regrid(window, anchor, store, allowed, board)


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


def master_viewer(master, mode, detach, notes, rebalance=False):
    """The workers' grid in the master's own tmux. `--detach` hides it: every worker pane is broken out into a
    window of its own (`@bridge_hidden`), the workers keep running and the master is full width again (a phone's
    narrow screen); `viewer` joins the hidden panes back, and the workers that sit in a window of their own for
    another reason (an older version's second window), under the same placement rules as a new worker, and lays the
    grid out again (once the window is at least MIN_COLS wide and not zoomed). `--rebalance` lays it out again even
    when the user dragged a border. `cc` has no meaning here (NOTICE)."""
    if mode == "none" and not detach and not rebalance:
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
        for r in grid_boards(grid_rows(master["window"])[3], master["pane"]):  # nothing left for the board to show
            tmux("kill-pane", "-t", r["id"], check=False)
        out(*(("VIEWER_DETACHED", master["session"]) if shown else ("NOTICE", "no worker column to hide")))
        return
    apart = [r[0] for r in mine if r[1] != master["window"]]
    hidden = [r for r in mine if r[4] == "1" and r[1] != master["window"]]
    joined, relaid = 0, False
    with column_lock(master, notes):
        store = ("-p", master["pane"])
        allowed = True if rebalance else grid_state(master["window"], master["pane"], store)
        for pane in apart:
            joined += join_column(master, pane, allowed, notes)
        if rebalance and not joined:
            relaid = regrid(master["window"], master["pane"], store, allowed, board_for(notes, master["server"], master["pane"], master["session"]))
    if rebalance and not joined and not relaid and shown:
        out("NOTICE", "the grid was not laid out again: the window is zoomed, or holds panes that are not workers of this master")
    if joined:
        out("VIEWER_OPENED", master["session"], "-", "column", f"joined={joined}")
    elif shown:
        out("VIEWER_ATTACHED", master["session"])
    elif not hidden:
        out("NOTICE", "no hidden workers: the workers are in the master's window or in their own tmux windows (C-b n)")
    if len(apart) > joined:
        out("NOTICE", f"{len(apart) - joined} worker(s) stay in their own tmux windows: the window is under {MIN_COLS} columns (or zoomed)")


def workers_in_users_tmux(notes):
    """Names of the live workers whose pane is in a user's own tmux (meta `server`): the bridge-server viewer shows
    none of them (the master runs outside tmux now)."""
    names = []
    for path in sorted(glob.glob(os.path.join(notes, "workers", "*", "meta.json"))):
        meta = common.load_json(path, None)
        if isinstance(meta, dict) and meta.get("backend") == "tmux" and meta.get("server") and not meta.get("stopped") and find_pane(meta):
            names.append(meta.get("name", "?"))
    return names


def viewer(session, mode="split", detach=False, notes=None, rebalance=False):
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
        return master_viewer(master, mode, detach, notes, rebalance)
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
    if notes:
        bridge_sync(session, notes, rebalance)  # all workers in one window, evenly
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
                    if notes:
                        bridge_sync(session, notes)  # the window now has the viewer's size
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
            if notes:
                bridge_sync(session, notes)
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
            kill_pane(old, notes)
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
    meta["pane"] = new_pane(session, a.name, notes, a.cwd, pane_command(meta, bool(a.resume)), master,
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
    say_view()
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
    last = last_activity(meta)
    out("CLI_WORKER", a.name, state, meta.get("backend", "tmux"), meta.get("pane", "-"), meta.get("cwd", "-"), meta.get("session_id") or "-",
        "busy=" + ("yes" if busy else "no"), f"last={last}s", "acct=" + acct_label(meta))
    if state in ("dead", "gone"):
        out("PANE_GONE", a.name, state)
    elif state == "dialog":
        needs_dialog(a.name, meta["pane"], meta.get("buffered"))


def stop(a, d, meta):
    kill_pane(meta, os.path.dirname(os.path.dirname(d)))  # binds; the other panes grow to the same size
    tmux("delete-buffer", "-b", "brief-" + a.name, check=False)  # a brief waiting for a dialog answer must not stay in memory
    update_meta(d, stopped=True)
    out("WORKER_STOPPED", a.name, meta.get("session_id") or "-")
    say_view()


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
        pane = new_pane(session, a.name, notes, meta["cwd"], pane_command(meta, True, acct), master,
                        getattr(a, "viewer", "split") in ("split", "cc"))
    meta = update_meta(d, pane=pane, focus=a.focus, stopped=False, buffered=False, account=acct, **where)
    out("STARTED", a.name, meta["session_id"], meta.get("backend", "tmux"), pane)
    account_notice(a, meta, acct)
    say_view()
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
