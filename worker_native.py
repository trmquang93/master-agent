"""native backend of worker.py: the tmux backend (same pane, same `cli_<session id>` registration, same Stop-hook
results) plus a stable `--name bw-<name>-<4 hex>` and a code-checked address, so the master can send follow-ups
with `SendMessage` instead of typing into the pane. Not a CLI; worker.py dispatches here when the worker's
meta.json says backend "native". Every verb but start, send, status, resume and the new `target` is tmux's.

Address. `claude agents --json` lists every live session (pid, sessionId, name, status; no permission mode).
`target` finds the one row whose sessionId is this worker's and prints
`TARGET name=<agent_name> to=uds:/tmp/cc-socks/<pid>.sock session=<id> agent=idle|busy|waiting class=<m>/<w> last_peer=<s>s`:
the model sends to exactly that `to=` (SendMessage is never called from Python). The address comes from the
row of the registered session, never from the name alone; two rows with the name, or none for the session, are an ERROR.

Permission modes. Every mode works; none is refused. A peer message is delivered only between sessions of the
same class on the wire: `bypass` (bypassPermissions) or `prompting` (every other mode); a mixed pair, or a
sender that says no mode, is held in the receiver behind a dialog that expires after 5 minutes. The mode of a
session is read from its transcript (`{"type":"permission-mode"}` records: it changes when the user presses
shift+tab), the worker's from the records written since its pane started (else the mode it was started with). When
a message would be held or blocked, `start`, `target`, `status`, the sweep and the SendMessage guard print
NEEDS_USER <name> <reason> ... with the one-step fix, and `target` withholds `to=`:
  mode-mismatch master=<mode>/<class> worker=<mode>/<class> session=<agent_name>   resume --permission-mode <m>
  mode-unknown which=master|worker|master+worker reason=<no transcript|no record|unknown value> session=<agent_name>
  held session=<agent_name> since=<s>s     the worker's pane shows "Another Claude session sent a message" (its title,
                                           up to HELD_LINES above the options at the bottom): the user answers it in the
                                           pane (worker.py viewer)
  permission session=<agent_name>          the worker waits on its own permission prompt (to= is still printed)
`send --pane` (typed into the pane, any mode) stays the fallback. The class table CLASSES is the one place to
correct a mode's class. Rows without `waitingFor` are tolerated.

`resume --permission-mode M` compares M with the worker's CURRENT mode (its transcript, as `target` does), so the fix
printed above runs after a shift+tab too; it restarts an idle pane, refuses a busy one or one with a dialog, and refuses
one with a typed draft or background work unless --force. The new pane's row must be of a new process (the old pid
is never accepted as the address).

BRIDGE_NATIVE_ROW_S (default 30): how long `start` and `resume` wait for the session's row. Tests point BRIDGE_CLAUDE
at a fake whose `agents --json` answers from a file.
"""
import collections
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import worker_tmux as tmuxb  # noqa: E402
from worker_util import LINES, last_peer_age, last_permission_mode, load_meta, out, update_meta  # noqa: E402

BYPASS = "bypassPermissions"
# Wire class of each permission mode (transcript value). Only `bypassPermissions` and `auto` are verified; the
# rest are assumed `prompting` (a wrong entry shows up as a real hold, which `held` detection reports anyway).
CLASSES = {"bypassPermissions": "bypass", "auto": "prompting", "acceptEdits": "prompting", "plan": "prompting",
           "default": "prompting", "manual": "prompting", "dontAsk": "prompting"}
SOCK_DIR = "/tmp/cc-socks"
HELD_TITLE = re.compile(r"Another Claude session sent a message", re.I)  # .match: the title starts its line
# Real screen (claude 2.1.347): the options are NOT numbered, `❯ Deny — drop it and tell the sender it was declined` /
# `Deliver this message to Claude`, the footer is `ctrl+x a to always deliver › · esc to cancel`, and dashed `╌╌╌` lines
# frame the message body between the title and the options. A numbered form (`❯ 1. Deliver it`) is still accepted.
HELD_OPTION = re.compile(r"(?:[❯>]\s*)?(?:\d+\.\s+)?(?:Deny|Deliver)\b.*", re.I)
HELD_CURSOR = re.compile(r"[❯>]\s*(?:\d+\.\s+)?(?:Deny|Deliver)\b", re.I)
HELD_FOOTER = re.compile(r".*\besc to cancel\b.*|ctrl\+x\b.*", re.I)
HELD_REPO = re.compile(r"crossSessionInbound|repo(?:sitory)? settings|project settings", re.I)
ROW_WAIT_S = float(os.environ.get("BRIDGE_NATIVE_ROW_S", "30"))
AGENTS_S = 15
GUARD_AGENTS_S = 3  # the SendMessage guard's call: shorter than its hook's 5 s timeout, so a slow claude fails open cleanly
HELD_LINES = 60  # how far above the options of the dialog its title may be (a long message sits between them)
RULE = re.compile(r"[─━═]{8,}|[╭┌╔]")  # the top edge of a box (not the dashed ╌ lines inside the held dialog)
DRAFT = re.compile(r"[❯>]\s*(?!Try \")\S")
BACKGROUND = re.compile(r"\b\d+\s+(?:shells?|bash(?:es)?|local agents?|background (?:tasks?|agents?|shells?)|monitors?)\b", re.I)
Side = collections.namedtuple("Side", "mode cls reason")


# -- modes ------------------------------------------------------------------
def mode_class(mode):
    return CLASSES.get(mode, "unknown")


def transcript_path(session_id):
    if not session_id or not re.fullmatch(r"[\w.-]+", session_id):
        return None
    return common.find_transcript(session_id)


def side(mode, reason):
    """A session's mode: (mode, class, why it is unknown)."""
    cls = mode_class(mode)
    return Side(mode, cls, "" if cls != "unknown" else "unknown value" if mode else reason)


def master_side(session_id=None, path=None):
    """The master's current mode, from its own transcript (`path` when the hook knows it)."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "") if session_id is None else session_id
    path = path or transcript_path(sid)
    mode = last_permission_mode(path) if path else None
    return side(mode, "no transcript" if not path else "no record")


def worker_side(meta):
    """The worker's current mode: its transcript's last record since its pane started, else the mode it was
    started with (the flag is right until the user presses shift+tab, which writes a record)."""
    path = tmuxb.transcript(meta)
    mode = last_permission_mode(path, meta.get("mode_offset", 0)) if path else None
    return side(mode or meta.get("permission_mode"), "no record")


def label(s):
    return f"{s.mode or '?'}/{s.cls}"


def mode_lines(meta, master, worker):
    """The NEEDS_USER lines (tuples) when a SendMessage to this worker would be held or is blocked, else []."""
    name, agent = meta["name"], meta.get("agent_name") or meta["name"]
    if "unknown" in (master.cls, worker.cls):
        who = [w for w, s in (("master", master), ("worker", worker)) if s.cls == "unknown"]
        why = ",".join(f"{w}:{s.reason}" if len(who) > 1 else s.reason for w, s in (("master", master), ("worker", worker))
                       if s.cls == "unknown")
        if who == ["worker"]:
            fix = (f"fix: worker.py resume --name {name} --permission-mode {master.mode} (same session, idle pane; the mode "
                   f"becomes known); meanwhile worker.py send --name {name} --pane --text <text> on the user's word")
        else:
            fix = (f"fix: worker.py send --name {name} --pane --text <text> on the user's word (typed into the pane, any "
                   f"mode); the master's mode is read from its transcript")
        return [("NEEDS_USER", name, "mode-unknown", "which=" + "+".join(who), "reason=" + why, f"session={agent}", fix)]
    if master.cls != worker.cls:
        fix = (f"fix: worker.py resume --name {name} --permission-mode {master.mode} (same session, restarts the idle pane), "
               f"or press shift+tab in the master until it is {worker.mode}; meanwhile worker.py send --name {name} --pane "
               f"--text <text> on the user's word")
        return [("NEEDS_USER", name, "mode-mismatch", f"master={label(master)}", f"worker={label(worker)}",
                 f"session={agent}", fix)]
    return []


def default_mode():
    """The permission mode of a new native worker: the master's own when it is readable, else bypassPermissions."""
    master = master_side()
    return master.mode if master.cls != "unknown" else BYPASS


# -- claude agents ----------------------------------------------------------
def claude_cmd():
    claude = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    if len(claude) == 1 and "/" not in claude[0]:
        claude = [shutil.which(claude[0]) or claude[0]]
    return claude


def agents(timeout=AGENTS_S):
    """The rows of `claude agents --json` (dicts), or None when it fails or answers something else."""
    try:
        r = subprocess.run(claude_cmd() + ["agents", "--json"], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        rows = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


def uds(row):
    return f"uds:{SOCK_DIR}/{row['pid']}.sock"


def pick_row(meta, rows):
    """(row, problem): the one row of this worker's session. Two rows for it, a second session with its name, or a
    row with no pid, is a problem (a wrong address is worse than none)."""
    name, sid = meta.get("agent_name"), meta["session_id"]
    mine = [r for r in rows if r.get("sessionId") == sid]
    clash = [r for r in rows if name and r.get("name") == name and r.get("sessionId") != sid]
    if not mine:
        return None, (f"no row for session {sid} in `claude agents --json`: the session is not running (worker.py status "
                      f"--name {meta['name']}, then resume)")
    if len(mine) > 1 or clash:
        return None, f"two live rows for {name or sid} in `claude agents --json`: refusing to pick one"
    if not isinstance(mine[0].get("pid"), int):
        return None, f"the row of session {sid} has no pid"
    return mine[0], ""


def agent_state(row):
    status = str((row or {}).get("status") or "")
    return "?" if not status else status if status in ("idle", "waiting") else "busy"


def waiting_for(row):
    return str((row or {}).get("waitingFor") or "").lower()


# -- what the pane shows ------------------------------------------------------
def held_region(text):
    """The held-message dialog at the bottom of the screen as one string (title through options), or "". The
    options block (a cursor on a numbered option, only options and a footer below) is found from the bottom, then
    the title is looked for above it, at most HELD_LINES lines up and not past the top edge of a box: a long
    message sits between them, and the same words in the worker's output are not a dialog."""
    lines = [l.strip().strip("│| ").strip() for l in text.splitlines() if l.strip()]
    top = len(lines)
    while top and (tmuxb.LIST_OR_FOOTER.fullmatch(lines[top - 1]) or HELD_OPTION.fullmatch(lines[top - 1])
                   or HELD_FOOTER.fullmatch(lines[top - 1])):
        top -= 1
    if not any(HELD_CURSOR.match(l) or tmuxb.CURSOR_OPTION.match(l) for l in lines[top:]):
        return ""
    for i in range(top - 1, max(-1, top - 1 - HELD_LINES), -1):
        if HELD_TITLE.match(lines[i]):
            return "\n".join(lines[i:])
        if RULE.match(lines[i]):
            break
    return ""


def is_held(text, row=None):
    """The pane shows the dialog a held peer message waits behind. The dialog's own shape decides (title, the cursor
    on Deny/Deliver, only options and a footer below): the row of a held worker reads `waiting` / `permission prompt`,
    the same as a real permission prompt, so it cannot tell them apart."""
    return bool(held_region(text))


def held_since(d, meta, held):
    """Seconds this worker's pane has shown the held dialog (first seen by any status, target or sweep)."""
    since = meta.get("held_since")
    if not held:
        if since:
            update_meta(d, held_since=None)
        return 0
    if not since:
        since = time.time()
        update_meta(d, held_since=since)
    return int(time.time() - since)


def attention(d, meta, row, text):
    """NEEDS_USER lines (tuples) for a pane that waits on the user: `held` or `permission`."""
    name, agent = meta["name"], meta.get("agent_name") or meta["name"]
    held = is_held(text, row)
    seconds = held_since(d, meta, held)
    if held:
        why = " (repo settings hold messages)" if HELD_REPO.search(held_region(text)) else ""
        return [("NEEDS_USER", name, "held", f"session={agent}", f"since={seconds}s",
                 f"answer it in the pane (worker.py viewer): Deliver or Deny; it is dropped after 5 min{why}")]
    if (row or {}).get("status") == "waiting" and "permission" in waiting_for(row):
        return [("NEEDS_USER", name, "permission", f"session={agent}", "the worker waits on its own permission prompt: "
                 "answer it in the pane (worker.py viewer)")]
    return []


def peer_age(meta):
    path = tmuxb.transcript(meta)
    age = last_peer_age(path) if path else None
    return "-" if age is None else f"{age}s"


# -- the verbs ----------------------------------------------------------------
def report(d, meta, rows, strict):
    """Print the TARGET line, or the NEEDS_USER lines that withhold it. strict (the `target` verb): a missing or
    ambiguous row is an ERROR; otherwise (start, resume) a NOTICE, and the mode lines still print."""
    name = meta["name"]
    row, problem = pick_row(meta, rows) if rows is not None else (None, "`claude agents --json` gave no answer")
    if problem and strict:
        raise common.BridgeError(problem)
    text = tmuxb.capture(meta["pane"]) if row else ""
    lines = attention(d, meta, row, text) if row else []
    master, worker = master_side(), worker_side(meta)
    blocks = [l for l in lines if l[2] == "held"] + mode_lines(meta, master, worker)
    for line in blocks + [l for l in lines if l[2] != "held"]:
        out(*line)
    if problem:
        out("NOTICE", name, f"{problem}; run `worker.py target --name {name}` when the session is up")
    elif not blocks:
        update_meta(d, pid=row["pid"])
        out("TARGET", f"name={meta['agent_name']}", f"to={uds(row)}", f"session={meta['session_id']}",
            f"agent={agent_state(row)}", f"class={master.cls}/{worker.cls}", f"last_peer={peer_age(meta)}")


def target(a, d, meta):
    state, _ = tmuxb.state_and_busy(meta)
    if state in ("stopped", "gone", "dead"):
        raise common.BridgeError(f"worker {a.name} is {state}: `worker.py resume --name {a.name}` continues it")
    rows = agents()
    if rows is None:
        raise common.BridgeError("`claude agents --json` failed: is claude on PATH (BRIDGE_CLAUDE names another)?")
    if state == "dialog" and not is_held(tmuxb.capture(meta["pane"]), pick_row(meta, rows)[0]):
        out("NEEDS_USER", a.name, "dialog")
        raise common.BridgeError(f"worker {a.name} shows a dialog only the user answers (in its pane: worker.py viewer)")
    report(d, meta, rows, True)


def stale(row, old):
    """The row of a process that was running before the pane was restarted (same pid and, when both say, start time)."""
    return any(row.get("pid") == pid and (not since or not row.get("startedAt") or row.get("startedAt") == since)
               for pid, since in old)


def wait_row(sid, old=()):
    """The rows of `claude agents --json` once the session has a row of a NEW process (up to ROW_WAIT_S), else the
    last answer; rows of the old process (`old`: its (pid, startedAt) pairs) are never in it."""
    give_up = time.time() + ROW_WAIT_S
    while True:
        rows = agents()
        if rows is not None:
            rows = [r for r in rows if not (r.get("sessionId") == sid and stale(r, old))]
        if rows and any(r.get("sessionId") == sid for r in rows) or time.time() >= give_up:
            return rows
        time.sleep(0.5)


def after_launch(d, old=()):
    """After a pane was (re)started: the row, then TARGET or what blocks it. A brief waiting behind a dialog
    means claude may not be listed yet: only the mode lines print."""
    meta = load_meta(d)
    if meta.get("buffered"):
        for line in mode_lines(meta, master_side(), worker_side(meta)):
            out(*line)
        out("NOTICE", meta["name"], f"the brief waits for the dialog answer; then `worker.py target --name {meta['name']}`")
        return
    report(d, meta, wait_row(meta["session_id"], old), False)


def at_risk(text, row):
    """What restarting the pane would lose, as words: a running turn, a background shell or agent, a typed draft."""
    tail = [l.strip().strip("│| ").strip() for l in tmuxb.tail_of(text, tmuxb.STATUS_LINES)]
    lost = ["a running turn"] if agent_state(row) == "busy" else []
    found = next((m.group(0) for l in tail for m in [BACKGROUND.search(l)] if m), None)
    if found:
        lost.append(f"background work ({found})")
    if any(DRAFT.match(l) for l in tail):
        lost.append("a typed draft in the input box")
    return lost


def start(a, notes, d, old, brief, register, session):
    def extra(sid):
        path = transcript_path(sid)
        return {"backend": "native", "agent_name": old.get("agent_name") or f"bw-{a.name}-{sid.replace('-', '')[:4]}",
                "mode_offset": os.path.getsize(path) if path else 0}
    tmuxb.start(a, notes, d, old, brief, register, session, extra)
    after_launch(d)


def resume(a, notes, d, meta, session, brief, register):
    """`resume`, and with --permission-mode M a native worker takes the mode: an idle running pane is restarted
    on the same session (the fix for a mode mismatch; M is compared with the mode the worker has NOW, from its
    transcript, as `target` shows it); a busy one, or one with a dialog, a draft or background work (unless
    --force), is refused."""
    state, busy = tmuxb.state_and_busy(meta)
    changes = bool(a.permission_mode) and a.permission_mode != worker_side(meta).mode
    old = [(meta["pid"], None)] if isinstance(meta.get("pid"), int) else []
    if state in ("alive", "dialog") and changes:
        dialog = state == "dialog" or is_held(tmuxb.capture(meta["pane"]))
        if dialog or busy:
            raise common.BridgeError(f"worker {a.name} is {'showing a dialog' if dialog else 'busy'}: wait for its "
                                     f"result (worker.py wait --name {a.name}) before changing its mode")
        rows = agents() or []
        mine = [r for r in rows if r.get("sessionId") == meta["session_id"]]
        lost = at_risk(tmuxb.capture(meta["pane"]), mine[0] if mine else None)
        if lost and not getattr(a, "force", False):
            raise common.BridgeError(f"worker {a.name} has {', '.join(lost)}: restarting its pane to change the mode would lose "
                                     f"it. Wait or clear it, or add --force")
        old += [(r.get("pid"), r.get("startedAt")) for r in mine]
        tmuxb.tmux("kill-pane", "-t", meta["pane"], check=False)  # the session continues from its transcript
    elif state in ("alive", "dialog"):
        raise common.BridgeError(f"worker {a.name} is running (pane {meta.get('pane')}): send to it")
    path = tmuxb.transcript(meta)  # records written from here on are the new pane's
    meta = update_meta(d, mode_offset=os.path.getsize(path) if path else 0,
                       **({"permission_mode": a.permission_mode} if a.permission_mode else {}))
    tmuxb.resume(a, notes, d, meta, session, brief, register)
    after_launch(d, old)


def state_held(meta):
    return tmuxb.state_and_busy(meta)[0] in ("alive", "dialog") and is_held(tmuxb.capture(meta["pane"]))


def check_send(a, d, meta, text):
    if not (getattr(a, "pane", False) or a.buffered):
        raise common.BridgeError(f"native worker {a.name}: send follow-ups with SendMessage to the `to=` of `worker.py target "
                                 f"--name {a.name}`; `send --pane` types into the pane instead (any mode)")
    if state_held(meta) and not a.force:  # typing + Enter would pick the cursor option, Deny
        for line in attention(d, meta, None, tmuxb.capture(meta["pane"])):
            out(*line)
        raise common.BridgeError(f"worker {a.name} shows a held peer message only the user answers (in its pane: worker.py "
                                 f"viewer); typing into it would answer Deny")
    tmuxb.check_send(a, d, meta, text)


def status(a, d, meta):
    tmuxb.status(a, d, meta)
    state, _ = tmuxb.state_and_busy(meta)
    if state not in ("alive", "dialog"):
        return
    rows = agents()
    row = pick_row(meta, rows)[0] if rows is not None else None
    lines = attention(d, meta, row, tmuxb.capture(meta["pane"]))
    held = any(l[2] == "held" for l in lines)
    if held:  # the generic `dialog` line says less than the held one
        LINES[:] = [l for l in LINES if l != f"NEEDS_USER\t{a.name}\tdialog"]
    out("NATIVE", a.name, "agent=" + (agent_state(row) if row else "?"),
        f"class={master_side().cls}/{worker_side(meta).cls}", "held=" + ("yes" if held else "no"), f"last_peer={peer_age(meta)}")
    for line in lines:
        out(*line)


# Served as the tmux backend serves them: `stop` also ends the allowlist entry (meta stopped), and the
# SendMessage guard only trusts workers that are not stopped.
deliver, wait, read, stop = tmuxb.deliver, tmuxb.wait, tmuxb.read, tmuxb.stop
