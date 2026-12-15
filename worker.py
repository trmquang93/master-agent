#!/usr/bin/env python3
"""CLI workers: real `claude` sessions started in a project's folder, so that project's CLAUDE.md is loaded,
and kept talking to through a pipe (an `Agent` subagent has no cwd, and `claude -p` alone is one-shot).

One worker = one detached `claude -p --input-format stream-json --output-format stream-json --verbose
--permission-mode bypassPermissions` process, cwd = the project, stdin = a fifo, stdout = a JSON-lines log.
State: <notes>/workers/<name>/{in (fifo), out.jsonl, err, pid, meta.json}, all mode 0600. Set BRIDGE_CLAUDE
to use another claude binary (it is split like a shell command; tests use a fake that speaks the protocol).

Commands (all take [--notes N]; NAME = [a-z0-9][a-z0-9_.-]*)
  start --name NAME --cwd ABS_REPO --brief - [--model M] [--resume [SESSION_ID]] [--permission-mode MODE]
        The brief (the whole text, never a file) comes from stdin and is the first user message. Waits up to
        30 s for the session to appear, prints STARTED name session_id pid, then registers the worker with the
        focus (what `focus.py own --worker <session_id> --name NAME` does). bypassPermissions is the default;
        MODE overrides it. --resume continues a session in a new process (after a CLI restart, or when the
        user attached): without an id it takes the worker's own saved session, cwd and model, and clears
        `attached`; it is refused while that session is still open in the user's terminal. A dead,
        stopped or attached worker's name may be reused. Reading the result: `wait`.
  send --name NAME [--text T]      one more user message (T, else stdin): an answer, a correction, a task.
                                   SENT name. Refused (ERROR) when the process is dead or the worker is attached
  wait --name NAME [--timeout S]   block until the next `result` (a finished turn) not shown yet, print
                                   RESULT name is_error text (newlines in text shown as \\n). Run it with the
                                   Bash tool in the background: its exit wakes the master. TIMEOUT name S when
                                   S (default 3600) passes; ERROR when the process dies or is attached
  read --name NAME [--all] [--follow [--timeout S]]
                                   condensed events since the last read: TEXT name text, TOOL name tool
                                   detail, RESULT name is_error text. Never raw JSON. --all: from the start.
                                   --follow keeps printing new lines (tail -f) until S (default 600) passes
                                   or the process ends: watch a running worker from a second terminal
  status [--name NAME]             CLI_WORKER name alive|dead|stopped|attached cwd session_id last=<s>s (a
                                   dead process is reported, never hidden)
  attach --name NAME [--permission-mode MODE]
                                   hand the session to the user. Only when the worker is idle (every message
                                   sent has its result): refused mid-turn. Stops the headless process, marks the
                                   worker attached, prints ATTACH_CMD cd <cwd> && claude --resume <id>
                                   --permission-mode <MODE>. In a real terminal it then runs that command
                                   (exec); from a tool with no TTY it only prints it, for the user to run in
                                   any terminal. When the user is done: `start --name NAME --resume --brief -`
  stop --name NAME                 terminate the process group, remove the fifo and the pid file
                                   (out.jsonl and meta.json stay: `start --resume` can continue it)

A worker ends its turn with a question when it needs one: `wait` returns it as a RESULT, answer with `send`.
Refusals print `ERROR <reason>` and exit 2.
"""
import argparse
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402

NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")
START_WAIT_S = 30
WAIT_DEFAULT_S = 3600
POLL_S = 0.3
# The worker must not look like the master that started it (hooks and `identity` read these).
SCRUB_ENV = ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


LINES = []  # printed once at the end, with the `do <TAG>:` hints


def out(*fields):
    LINES.append("\t".join(str(f) for f in fields))


def one_line(text):
    return str(text).replace("\r", "").replace("\n", "\\n").replace("\t", " ")


# -- state ------------------------------------------------------------------
def folder(notes, name):
    if not NAME.fullmatch(name or ""):
        raise common.BridgeError(f"not a worker name (use [a-z0-9][a-z0-9_.-]*): {name}")
    return os.path.join(notes, "workers", name)


def meta_path(d):
    return os.path.join(d, "meta.json")


def load_meta(d):
    meta = common.load_json(meta_path(d), None)
    if meta is None:
        raise common.BridgeError(f"no such worker: {os.path.basename(d)}")
    return meta


def update_meta(d, **fields):
    with common.locked(os.path.join(d, "meta.lock")):
        meta = common.load_json(meta_path(d), {})
        meta.update(fields)
        common.write_json(meta_path(d), meta)
        os.chmod(meta_path(d), 0o600)
        return meta


def bump_sent(d):
    """Count a user message sent to the worker: idle means every one of them has its result."""
    with common.locked(os.path.join(d, "meta.lock")):
        meta = common.load_json(meta_path(d), {})
        meta["sent"] = meta.get("sent", 0) + 1
        common.write_json(meta_path(d), meta)
        os.chmod(meta_path(d), 0o600)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError):
        return False
    try:  # a zombie answers kill 0 but is gone
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return not stat.stdout.strip().startswith("Z")
    except (OSError, subprocess.SubprocessError):
        return True


def state_of(meta):
    if meta.get("attached"):
        return "attached"
    if meta.get("stopped"):
        return "stopped"
    return "alive" if alive(meta.get("pid")) else "dead"


def not_attached(meta):
    if meta.get("attached"):
        name = meta.get("name")
        raise common.BridgeError(f"attached: the user has this session; run worker.py start --name {name} --resume "
                                 f"--brief - (after the user exits) to take it back")


def err_tail(d):
    try:
        with open(os.path.join(d, "err"), errors="replace") as f:
            return one_line(f.read()[-300:].strip()) or "-"
    except OSError:
        return "-"


def read_events(d, offset):
    """(events, new offset): the complete JSON lines of out.jsonl from `offset`; a half-written line waits."""
    try:
        with open(os.path.join(d, "out.jsonl"), "rb") as f:
            f.seek(offset)
            data = f.read()
    except FileNotFoundError:
        return [], offset
    events, used = [], 0
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        used += len(raw)
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append((offset + used, event))
    return events, offset + used


def result_text(event):
    text = event.get("result")
    if not text:
        text = event.get("subtype") or "no text"
        if event.get("errors"):
            text += ": " + "; ".join(str(e) for e in event["errors"])
    return text


def result_line(name, event):
    return ["RESULT", name, "true" if event.get("is_error") else "false", one_line(result_text(event))]


def fifo_write(d, line):
    """One line into the worker's stdin. No reader (the process is gone) is an error, never a hang."""
    try:
        fd = os.open(os.path.join(d, "in"), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        raise common.BridgeError(f"worker has no live input (process gone); start it again with --resume <session_id>")
    try:
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        data = (line + "\n").encode()
        while data:
            data = data[os.write(fd, data):]
    except OSError as e:
        raise common.BridgeError(f"write to the worker failed ({e}); start it again with --resume <session_id>")
    finally:
        os.close(fd)


def user_line(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False)


# -- commands ---------------------------------------------------------------
def cmd_start(a, notes):
    d = folder(notes, a.name)
    old = common.load_json(meta_path(d), {}) if os.path.isdir(d) else {}
    if a.resume == "auto":  # --resume alone: the worker's own saved session (also after the user attached)
        if not old.get("session_id"):
            raise common.BridgeError(f"worker {a.name} has no saved session: --resume <session_id>")
        a.resume = old["session_id"]
        a.model = a.model or old.get("model")
    a.cwd = a.cwd or old.get("cwd")
    if a.brief != "-":
        raise common.BridgeError("--brief must be `-`: the brief comes from stdin, never from a file")
    if not a.cwd or not os.path.isabs(a.cwd) or not os.path.isdir(a.cwd):
        raise common.BridgeError(f"--cwd must be an absolute path of an existing folder: {a.cwd}")
    brief = sys.stdin.read()
    if not brief.strip():
        raise common.BridgeError("empty brief on stdin")
    if os.path.isdir(d):
        if state_of(old) == "alive":
            raise common.BridgeError(f"worker {a.name} is running (pid {old.get('pid')}): send to it, or stop it first")
        if a.resume and session_open(a.resume):
            raise common.BridgeError(f"session {a.resume} is still open in a terminal (the user's attach): "
                                     f"start again once they exit it")
        shutil.rmtree(d)
    claude = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    cmd = claude + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                    "--permission-mode", a.permission_mode]
    if a.model:
        cmd += ["--model", a.model]
    if a.resume:
        cmd += ["--resume", a.resume]
    os.makedirs(d, mode=0o700)
    fifo = os.path.join(d, "in")
    os.mkfifo(fifo, 0o600)
    os.chmod(fifo, 0o600)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    out_fd, err_fd = os.open(os.path.join(d, "out.jsonl"), flags, 0o600), os.open(os.path.join(d, "err"), flags, 0o600)
    in_fd = os.open(fifo, os.O_RDWR)  # the child inherits a write end of its own stdin: it never sees EOF
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV}
    try:
        proc = subprocess.Popen(cmd, cwd=a.cwd, stdin=in_fd, stdout=out_fd, stderr=err_fd, env=env,
                                start_new_session=True, close_fds=True)
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        raise common.BridgeError(f"cannot run {claude[0]}: {e}")
    finally:
        for fd in (in_fd, out_fd, err_fd):
            os.close(fd)
    with open(os.path.join(d, "pid"), "w") as f:
        f.write(str(proc.pid))
    os.chmod(os.path.join(d, "pid"), 0o600)
    common.write_json(meta_path(d), {"name": a.name, "cwd": a.cwd, "session_id": a.resume or "", "model": a.model or "",
                                     "started": common.now_iso(), "pid": proc.pid, "read_off": 0, "wait_off": 0,
                                     "sent": 1})
    os.chmod(meta_path(d), 0o600)
    try:
        fifo_write(d, user_line(brief))
    except common.BridgeError:
        pass  # the loop below reports what happened to the process
    sid, offset, give_up = "", 0, time.time() + START_WAIT_S
    while not sid and time.time() < give_up:
        events, offset = read_events(d, offset)
        sid = next((e["session_id"] for _, e in events if e.get("session_id")), "")
        if not sid:
            if proc.poll() is not None:
                raise common.BridgeError(f"worker {a.name} exited at once (code {proc.returncode}): {err_tail(d)}")
            time.sleep(POLL_S)
    if not sid:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise common.BridgeError(f"worker {a.name} gave no session within {START_WAIT_S}s and was killed: {err_tail(d)}")
    update_meta(d, session_id=sid)
    out("STARTED", a.name, sid, proc.pid)
    own(notes, sid, a.name)


def session_open(sid):
    """True when another process (an interactive `claude --resume <sid>`) holds that session."""
    try:
        ps = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(f"--resume {sid}" in line and "worker.py" not in line for line in ps.splitlines())


def own(notes, sid, name):
    """What `focus.py own --worker <sid> --name <name>` does, from this process."""
    try:
        me = common.identity()
        ns = SimpleNamespace(worker=sid, name=name, worktree=None, branch=None, pr=None, docs_pr=None, remove=False)
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            focus.cmd_own(ns, notes, me)
    except common.BridgeError as e:
        raise common.BridgeError(f"the worker runs but no focus owns it ({e}); run: focus.py own --worker {sid} --name {name}")


def cmd_send(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    text = a.text if a.text is not None else sys.stdin.read()
    if not text.strip():
        raise common.BridgeError("empty message")
    not_attached(meta)
    if state_of(meta) != "alive":
        raise common.BridgeError(f"worker {a.name} is {state_of(meta)}: start it again with `worker.py start --name {a.name} "
                                 f"--cwd {meta.get('cwd')} --resume {meta.get('session_id')} --brief -`")
    fifo_write(d, user_line(text))
    bump_sent(d)
    out("SENT", a.name)


def cmd_wait(a, notes):
    d = folder(notes, a.name)
    give_up = time.time() + a.timeout
    while True:
        meta = load_meta(d)
        not_attached(meta)
        state = state_of(meta)  # before reading: a dead process cannot add to the log after this
        events, _ = read_events(d, meta.get("wait_off", 0))
        for end, event in events:
            if event.get("type") == "result":
                update_meta(d, wait_off=end)
                out(*result_line(a.name, event))
                return
        if state != "alive":
            raise common.BridgeError(f"worker {a.name} is {state} and gave no result ({err_tail(d)}): `worker.py start "
                                     f"--name {a.name} --cwd {meta.get('cwd')} --resume {meta.get('session_id')} --brief -` "
                                     f"continues it")
        if time.time() >= give_up:
            out("TIMEOUT", a.name, int(a.timeout))
            return
        time.sleep(POLL_S)


def summary(block):
    inp = block.get("input") or {}
    for key in ("command", "file_path", "path", "pattern", "url", "description", "prompt"):
        if isinstance(inp.get(key), str):
            return one_line(inp[key])[:160]
    return one_line(json.dumps(inp, ensure_ascii=False))[:160]


def render(name, events):
    """Condensed lines for the events; returns the byte offset after the last result shown, or None."""
    last_result = None
    for off, event in events:
        kind = event.get("type")
        if kind == "assistant":
            content = (event.get("message") or {}).get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip():
                    text = block["text"].strip()
                    out("TEXT", name, one_line(text[:1500]) + ("..." if len(text) > 1500 else ""))
                elif block.get("type") == "tool_use":
                    out("TOOL", name, block.get("name", "?"), summary(block))
        elif kind == "result":
            out(*result_line(name, event))
            last_result = off
    return last_result


def cmd_read(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    offset = 0 if a.all else meta.get("read_off", 0)
    give_up = time.time() + a.timeout
    shown = 0
    while True:
        done = not a.follow or time.time() >= give_up or state_of(load_meta(d)) != "alive"  # before reading: no lines lost
        events, offset = read_events(d, offset)
        shown += len(events)
        last_result = render(a.name, events)
        fields = {"read_off": max(offset, meta.get("read_off", 0))}
        if last_result is not None:  # a result shown here is not delivered a second time by `wait`
            fields["wait_off"] = max(last_result, meta.get("wait_off", 0))
        meta = update_meta(d, **fields)
        if done:
            break
        for line in LINES:  # streamed as they come: no `do` hints
            print(line, flush=True)
        LINES.clear()
        time.sleep(POLL_S)
    out("READ", a.name, state_of(meta), f"events={shown}")


def last_event_age(d):
    try:
        return int(time.time() - os.path.getmtime(os.path.join(d, "out.jsonl")))
    except OSError:
        return "-"


def cmd_status(a, notes):
    root = os.path.join(notes, "workers")
    names = [a.name] if a.name else sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))) \
        if os.path.isdir(root) else []
    if not names:
        out("NO_CLI_WORKERS")
    for name in names:
        d = folder(notes, name)
        meta = load_meta(d)
        out("CLI_WORKER", name, state_of(meta), meta.get("cwd", "-"), meta.get("session_id") or "-",
            f"last={last_event_age(d)}s")


def halt(d, name, meta):
    """Terminate the worker's process group and remove its fifo and pid file."""
    pid = meta.get("pid")
    if state_of(meta) == "alive":
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            give_up = time.time() + 5
            while alive(pid) and time.time() < give_up:
                time.sleep(0.1)
            if not alive(pid):
                break
        if alive(pid):
            raise common.BridgeError(f"worker {name} (pid {pid}) did not stop")
    for leftover in ("in", "pid"):
        try:
            os.unlink(os.path.join(d, leftover))
        except FileNotFoundError:
            pass


def cmd_stop(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    halt(d, a.name, meta)
    update_meta(d, stopped=True)
    out("WORKER_STOPPED", a.name, meta.get("session_id") or "-")


def cmd_attach(a, notes):
    d = folder(notes, a.name)
    meta = load_meta(d)
    sid, cwd = meta.get("session_id"), meta.get("cwd")
    if not sid:
        raise common.BridgeError(f"worker {a.name} has no session id yet")
    if state_of(meta) == "alive":
        events, _ = read_events(d, 0)
        results = sum(1 for _, e in events if e.get("type") == "result")
        if results < meta.get("sent", 0):
            raise common.BridgeError(f"worker {a.name} is mid-turn ({results} of {meta.get('sent')} messages answered): "
                                     f"attach when `wait` has returned its result (read --follow shows progress)")
    halt(d, a.name, meta)
    update_meta(d, attached=True)
    claude = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    resume = claude + ["--resume", sid, "--permission-mode", a.permission_mode]
    command = f"cd {shlex.quote(cwd)} && {' '.join(shlex.quote(x) for x in resume)}"
    out("ATTACH_CMD", command)
    if sys.stdin.isatty() and sys.stdout.isatty():  # a real terminal: hand it over
        for line in common.with_do(LINES):
            print(line)
        sys.stdout.flush()
        os.chdir(cwd)
        os.execvp(resume[0], resume)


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
    start.add_argument("--model")
    start.add_argument("--resume", nargs="?", const="auto")
    start.add_argument("--permission-mode", default="bypassPermissions")
    send = command("send", cmd_send)
    send.add_argument("--text")
    wait = command("wait", cmd_wait)
    wait.add_argument("--timeout", type=float, default=WAIT_DEFAULT_S)
    read = command("read", cmd_read)
    read.add_argument("--all", action="store_true")
    read.add_argument("--follow", action="store_true")
    read.add_argument("--timeout", type=float, default=600)
    command("status", cmd_status, needs_name=False)
    command("stop", cmd_stop)
    attach = command("attach", cmd_attach)
    attach.add_argument("--permission-mode", default="bypassPermissions")

    a = parser.parse_args(argv)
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
