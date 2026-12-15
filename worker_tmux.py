"""tmux backend of worker.py: one real interactive `claude` per tmux pane, on a dedicated tmux server, so the user
can watch (and type in) every worker while the master sends, reads and waits through tmux alone. Not a CLI;
worker.py dispatches here when the worker's meta.json says backend "tmux".

Server: `tmux -L <socket>` (socket `bridge`, BRIDGE_TMUX_SOCKET overrides), one session `bridge-<focus id>` per focus,
a window holds at most 4 panes. Pane options `@worker` (name) and `@notes` identify the worker; `%N` alone is never
trusted (ids restart with the server). tmux is BRIDGE_TMUX (split like a command), else /opt/homebrew/bin/tmux,
/usr/local/bin/tmux, then PATH. The viewer is an iTerm window made with osascript (BRIDGE_OSASCRIPT overrides).
Server options set on every start: remain-on-exit on (a dead pane keeps its last screen), exit-empty off, and a
`pane-died` hook running `worker.py _died`, which tells the owning focus's inbox that the pane ended.

State: <notes>/workers/<name>/{meta.json, sent.jsonl}. A brief or message never touches argv, send-keys or a file:
stdin -> `load-buffer` -> `paste-buffer -p` (bracketed paste) -> Enter. A busy pane is told by the status line
(`esc to interrupt`), a transcript that just moved, or a send under 2 s ago.
"""
import collections
import glob
import importlib.util
import json
import os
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
from worker_util import folder, load_meta, one_line, out, record_sent, render, update_meta  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
DEFAULT_SOCKET = "bridge"
PER_WINDOW = 4
READY_WAIT_S = float(os.environ.get("BRIDGE_TMUX_READY_S", "60"))
SUBMIT_WAIT_S = float(os.environ.get("BRIDGE_TMUX_SUBMIT_S", "3"))
PAUSE_S = float(os.environ.get("BRIDGE_TMUX_PAUSE", "0.4"))  # between the paste and Enter
BUSY_SEND_S = float(os.environ.get("BRIDGE_TMUX_BUSY_S", "2"))  # a send this recent: the TUI has not repainted yet
BUSY_FILE_S = float(os.environ.get("BRIDGE_TMUX_FILE_S", "1.5"))  # a transcript this fresh: a turn is writing it
BUSY_MARK = "esc to interrupt"
DIALOGS = ("Is this a project you created or one you trust", "Yes, I trust this folder", "Do you trust the files",
           "Yes, I accept", "Bypass Permissions mode")
PROMPT = "❯"  # the input box
TRANSCRIPTS = os.path.join("~", ".claude", "projects", "*", "%s.jsonl")


def socket():
    return os.environ.get("BRIDGE_TMUX_SOCKET") or DEFAULT_SOCKET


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
    """Run one tmux command on the bridge server, with the master's identity scrubbed from its environment.
    Returns stdout; with check=False returns None when tmux failed (no server, no such pane)."""
    env = {k: v for k, v in os.environ.items() if k not in common.SCRUB_ENV}
    cmd = need_tmux() + ["-L", socket()] + list(args)
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        if check:
            raise common.BridgeError(f"tmux failed: {e}")
        return None
    if r.returncode != 0:
        if check:
            raise common.BridgeError(f"tmux {args[0]} failed: {one_line(r.stderr.strip() or r.stdout.strip())}")
        return None
    return r.stdout


def viewer_command(session, mode="cc"):
    """The command an iTerm window (or the user) runs to see the session."""
    flags = ["-CC"] if mode == "cc" else []
    return " ".join(shlex.quote(x) for x in need_tmux() + ["-L", socket()] + flags + ["attach", "-t", session])


# -- panes ------------------------------------------------------------------
FIELDS = "#{pane_id}\t#{session_name}\t#{window_id}\t#{pane_dead}\t#{pane_dead_status}\t#{@worker}\t#{@notes}"


def panes():
    """Every pane of the bridge server: dicts; [] when no server runs."""
    text = tmux("list-panes", "-a", "-F", FIELDS, check=False) or ""
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 7:
            rows.append(dict(zip(("id", "session", "window", "dead", "status", "worker", "notes"), parts)))
    return rows


def find_pane(meta):
    """The pane of this worker (id, session and @worker must all match), else None: it is gone."""
    for row in panes():
        if row["id"] == meta.get("pane") and row["session"] == meta.get("session") and row["worker"] == meta.get("name"):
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
    found = glob.glob(os.path.expanduser(TRANSCRIPTS % meta.get("session_id", "none")))
    return found[0] if found else None


def file_age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except (OSError, TypeError):
        return 1e9


def state_and_busy(meta):
    """(state, busy): state is alive|dead|gone|dialog|stopped."""
    if meta.get("stopped"):
        return "stopped", False
    row = find_pane(meta)
    if not row:
        return "gone", False
    if row["dead"] == "1":
        return "dead", False
    text = capture(row["id"])
    if any(m in text for m in DIALOGS):
        return "dialog", False
    busy = BUSY_MARK in "\n".join(tail_of(text)).lower() or time.time() - meta.get("last_send", 0) < BUSY_SEND_S \
        or file_age(transcript(meta)) < BUSY_FILE_S
    return "alive", busy


# -- server and pane creation ------------------------------------------------
def pane_command(meta, resume):
    claude = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    if len(claude) == 1 and "/" not in claude[0]:
        claude = [shutil.which(claude[0]) or claude[0]]
    cmd = ["env"] + [x for k in common.SCRUB_ENV for x in ("-u", k)] + claude
    cmd += ["--resume" if resume else "--session-id", meta["session_id"], "--permission-mode", meta["permission_mode"]]
    if meta.get("model"):
        cmd += ["--model", meta["model"]]
    return " ".join(shlex.quote(x) for x in cmd)


def server_setup():
    """Idempotent: keep the server alive when empty, keep dead panes, tell worker.py when a pane dies."""
    died = " ".join(shlex.quote(x) for x in [sys.executable, "-I", os.path.join(HERE, "worker.py"), "_died", "--pane", "#{pane_id}", "--notes", "#{@notes}", "--name",
                                             "#{@worker}", "--status", "#{pane_dead_status}"])
    tmux("start-server", ";", "set-option", "-s", "exit-empty", "off", ";", "set-option", "-g", "remain-on-exit", "on",
         ";", "set-hook", "-g", "pane-died", "run-shell -b " + shlex.quote(died))


def new_pane(session, name, notes, cwd, command):
    """A pane for the worker: the newest window of the session with room, else a new window (or session)."""
    server_setup()
    rows = [r for r in panes() if r["session"] == session]
    ours = [r for r in rows if r["worker"]]  # iTerm's -CC attach may add empty shell windows: never place a worker in one
    target = ["-P", "-F", "#{pane_id}"]
    if not rows:
        pane = tmux("new-session", "-d", "-s", session, "-n", name, "-c", cwd, "-x", "200", "-y", "50", *target, command)
    else:
        count = collections.Counter(r["window"] for r in ours)
        room = [w for w in dict.fromkeys(r["window"] for r in ours) if count[w] < PER_WINDOW]
        if room:
            pane = tmux("split-window", "-t", room[-1], "-c", cwd, *target, command)
            tmux("select-layout", "-t", room[-1], "tiled", check=False)
        else:
            pane = tmux("new-window", "-t", session + ":", "-n", name, "-c", cwd, *target, command)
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
        if any(m in text for m in DIALOGS):
            return "dialog"
        if PROMPT in text and BUSY_MARK not in "\n".join(tail_of(text)).lower():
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
        if not row or row["dead"] == "1" or transcript_size(meta) > before \
                or BUSY_MARK in "\n".join(tail_of(capture(meta["pane"]))).lower():
            return True
        if time.time() >= give_up:
            return False
        time.sleep(0.25)


def submit(meta, d, buffer):
    """Paste the named tmux buffer into the pane (bracketed, so newlines stay in one message) and press Enter."""
    before = transcript_size(meta)
    tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", meta["pane"])
    time.sleep(PAUSE_S)
    update_meta(d, last_send=time.time())
    tmux("send-keys", "-t", meta["pane"], "Enter")
    if not started_turn(meta, before):
        tmux("send-keys", "-t", meta["pane"], "Enter")
        if not started_turn(meta, before):
            raise common.BridgeError(f"not_submitted: worker {meta['name']}'s pane did not start a turn; look at it with "
                                     f"`worker.py read --name {meta['name']}` or the viewer")


def type_text(meta, d, text):
    buffer = "send-" + meta["name"]
    tmux("load-buffer", "-b", buffer, "-", stdin=text)
    submit(meta, d, buffer)


# -- viewer -----------------------------------------------------------------
def clients(session):
    """The control-mode flag of every client attached to the session."""
    text = tmux("list-clients", "-t", session, "-F", "#{client_control_mode}", check=False) or ""
    return [l.strip() for l in text.splitlines() if l.strip() != ""]


def viewer(session, mode="cc", detach=False):
    """Open an iTerm window on the session (native splits with -CC), once. Never raises: workers run without it."""
    if detach:
        tmux("detach-client", "-s", session, check=False)
        out("VIEWER_DETACHED", session)
        return
    if mode == "none":
        return
    shown = clients(session)
    if shown:
        out("VIEWER_ATTACHED", session)
        return
    command = viewer_command(session, mode)
    script = 'tell application "iTerm" to create window with default profile command "%s"' % \
        command.replace("\\", "\\\\").replace('"', '\\"')
    try:
        r = subprocess.run(shlex.split(os.environ.get("BRIDGE_OSASCRIPT") or "osascript") + ["-e", script],
                           capture_output=True, text=True, timeout=30)
        error = "" if r.returncode == 0 else one_line((r.stderr or r.stdout).strip() or f"exit {r.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        error = one_line(str(e))
    if error:
        out("VIEWER_FAILED", error, command)
    else:
        out("VIEWER_OPENED", session, command)


# -- verbs ------------------------------------------------------------------
def start(a, notes, d, old, brief, register, session):
    need_tmux()
    if os.path.isdir(d):
        state, _ = state_and_busy(old) if old.get("backend") == "tmux" else ("gone", False)
        if state in ("alive", "dialog"):
            raise common.BridgeError(f"worker {a.name} is running (pane {old.get('pane')}): send to it, or stop it first")
        if state == "dead":
            tmux("kill-pane", "-t", old["pane"], check=False)
        shutil.rmtree(d)
    sid = a.resume or str(uuid.uuid4())
    meta = {"name": a.name, "backend": "tmux", "cwd": a.cwd, "session_id": sid, "model": a.model or "",
            "permission_mode": a.permission_mode, "session": session, "started": common.now_iso(), "read_off": 0,
            "wait_off": 0}
    os.makedirs(d, mode=0o700)
    meta["pane"] = new_pane(session, a.name, notes, a.cwd, pane_command(meta, bool(a.resume)))
    common.write_json(os.path.join(d, "meta.json"), meta)
    os.chmod(os.path.join(d, "meta.json"), 0o600)
    out("STARTED", a.name, sid, "tmux", meta["pane"])
    register(sid)  # before the brief: the worker's first Stop is then `stop`, never `unowned`
    if getattr(a, "viewer", "cc") != "none":
        viewer(session, a.viewer)
    record_sent(d, brief)
    ready = wait_ready(meta["pane"])
    if ready != "ready":
        tmux("load-buffer", "-b", "brief-" + a.name, "-", stdin=brief)  # server memory only, never a file
        update_meta(d, buffered=True)
        out("NEEDS_USER", a.name, "dialog" if ready == "dialog" else "prompt-not-ready")
        return
    tmux("load-buffer", "-b", "brief-" + a.name, "-", stdin=brief)
    submit(meta, d, "brief-" + a.name)


def check_send(a, d, meta, text):
    state, busy = state_and_busy(meta)
    name = a.name
    if state == "dialog":
        out("NEEDS_USER", name, "dialog")
        raise common.BridgeError(f"worker {name} shows a dialog only the user answers (in its pane)")
    if state != "alive":
        raise common.BridgeError(f"worker {name} is {state}: `worker.py resume --name {name}` continues it")
    if a.buffered:
        if not meta.get("buffered"):
            raise common.BridgeError(f"worker {name} has no buffered brief")
    elif not a.raw and "\n" not in text.strip() and text.lstrip()[:1] in ("/", "!"):
        raise common.BridgeError("a message starting with / or ! would run a slash command or a shell line in the pane; "
                                 "--raw sends it as it is")
    if busy and not a.queue:
        raise common.BridgeError(f"busy: worker {name} is working; wait for its result (`worker.py wait --name {name}`), "
                                 f"or --queue to type it anyway (it joins the running turn: one combined answer)")


def deliver(a, d, meta, text):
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


def turn_end(meta):
    """(offset to continue from, text of the turn's last answer) once a turn has ended since wait_off, else None.
    A turn ends with an assistant record whose stop_reason is end_turn; the pane must be idle too (the Stop
    hooks and the trailing records come after it, so the offset is the end of the file as it is now)."""
    records, end = new_records(meta, meta.get("wait_off", 0))
    ended, text = False, ""
    for _, record in records:
        message = record.get("message") if record.get("type") == "assistant" else None
        if not isinstance(message, dict) or record.get("isSidechain"):
            continue
        text = assistant_text(record) or text
        ended = ended or message.get("stop_reason") == "end_turn"
    return (end, text) if ended else None


def wait(a, notes, d):
    give_up = time.time() + a.timeout
    while True:
        meta = load_meta(d)
        state, busy = state_and_busy(meta)
        if state == "dialog":
            out("NEEDS_USER", a.name, "dialog")
            return
        found = turn_end(meta)
        if found and not busy:
            update_meta(d, wait_off=found[0])
            out("RESULT", a.name, "false", one_line(found[1] or "no text"))
            return
        if state != "alive":
            raise common.BridgeError(f"worker {a.name} is {state} and gave no result: `worker.py resume --name {a.name}` "
                                     f"continues it")
        if time.time() >= give_up:
            out("TIMEOUT", a.name, int(a.timeout))
            return
        time.sleep(1)


def inbox_module():
    spec = importlib.util.spec_from_file_location("bridge_inbox", os.path.join(HERE, "bridge-inbox.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        for line in inbox_module().redact(text).rstrip().splitlines():
            out("SCREEN", a.name, one_line(line.rstrip()))
            shown += 1
    out("READ", a.name, state, f"lines={shown}")


def status(a, d, meta):
    state, busy = state_and_busy(meta)
    age = file_age(transcript(meta))
    last = int(age if age < 1e8 else min(common.age_seconds(meta.get("started")), 10 ** 9))
    out("CLI_WORKER", a.name, state, "tmux", meta.get("pane", "-"), meta.get("cwd", "-"), meta.get("session_id") or "-",
        "busy=" + ("yes" if busy else "no"), f"last={last}s")
    if state in ("dead", "gone"):
        out("PANE_GONE", a.name, state)
    elif state == "dialog":
        out("NEEDS_USER", a.name, "dialog")


def stop(a, d, meta):
    if find_pane(meta):
        tmux("kill-pane", "-t", meta["pane"], check=False)
    update_meta(d, stopped=True)
    out("WORKER_STOPPED", a.name, meta.get("session_id") or "-")


def resume(a, notes, d, meta, session, brief):
    """The same session id in a pane again: the dead pane is respawned in place, a gone one gets a new pane."""
    need_tmux()
    state, _ = state_and_busy(meta)
    if state in ("alive", "dialog"):
        raise common.BridgeError(f"worker {a.name} is running (pane {meta.get('pane')}): send to it")
    meta = {**meta, "session": session}
    command = pane_command(meta, True)
    row = find_pane(meta) if state == "dead" else None
    if row:
        tmux("respawn-pane", "-k", "-t", row["id"], "-c", meta["cwd"], command)
        pane = row["id"]
    else:
        pane = new_pane(session, a.name, notes, meta["cwd"], command)
    meta = update_meta(d, pane=pane, session=session, stopped=False, buffered=False)
    out("STARTED", a.name, meta["session_id"], "tmux", pane)
    if brief:
        record_sent(d, brief)
        ready = wait_ready(pane)
        if ready != "ready":
            out("NEEDS_USER", a.name, "dialog" if ready == "dialog" else "prompt-not-ready")
            return
        type_text(meta, d, brief)


def died(a):
    """The pane-died hook: the pane's process ended. Tell the owning focus as a stop, so the master looks."""
    if not a.notes or not a.name:
        return
    d = folder(a.notes, a.name)
    meta = common.load_json(os.path.join(d, "meta.json"), None)
    if not meta or meta.get("backend") != "tmux" or meta.get("stopped") or meta.get("pane") != a.pane:
        return
    host = "cli_" + meta["session_id"]
    owner = focus.owner_of(focus.load_all(a.notes), host) or focus.owner_of(focus.load_all(a.notes), meta["session_id"])
    if owner:
        common.append_line(os.path.join(a.notes, "focus", owner["id"], "state", "inbox.jsonl"),
                           {"type": "stop", "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": meta["session_id"],
                            "host": host, "cwd": meta["cwd"], "text": f"[pane ended, exit status {a.status or '?'}]"})
