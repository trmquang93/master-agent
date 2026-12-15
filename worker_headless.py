"""Headless backend of worker.py: one detached `claude -p --input-format stream-json --output-format stream-json`
process per worker, stdin = a fifo, stdout = a JSON-lines log. Not a CLI; worker.py dispatches here when the
worker's meta.json says backend "headless" (or has no backend: workers made before the tmux backend existed).

State: <notes>/workers/<name>/{in (fifo), out.jsonl, err, pid, meta.json}, all mode 0600.
"""
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
from worker_util import LINES, load_meta, meta_path, one_line, out, render, result_line, update_meta  # noqa: E402

START_WAIT_S = 30
POLL_S = 0.3


# -- state ------------------------------------------------------------------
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


def session_open(sid):
    """True when another process (an interactive `claude --resume <sid>`) holds that session."""
    try:
        ps = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(f"--resume {sid}" in line and "worker.py" not in line for line in ps.splitlines())


# -- verbs ------------------------------------------------------------------
def start(a, notes, d, old, brief, register):
    """Run the process, send the brief, wait for its session id; `register(session_id)` then records the worker."""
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
    env = {k: v for k, v in os.environ.items() if k not in common.SCRUB_ENV}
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
    common.write_json(meta_path(d), {"name": a.name, "backend": "headless", "cwd": a.cwd, "session_id": a.resume or "",
                                     "model": a.model or "", "started": common.now_iso(), "pid": proc.pid,
                                     "read_off": 0, "wait_off": 0, "sent": 1})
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
    register(sid)


def check_send(a, d, meta, text):
    not_attached(meta)
    if state_of(meta) != "alive":
        raise common.BridgeError(f"worker {a.name} is {state_of(meta)}: start it again with `worker.py start --name {a.name} "
                                 f"--cwd {meta.get('cwd')} --resume {meta.get('session_id')} --brief -`")


def deliver(a, d, meta, text):
    """No busy refusal here: the pipe queues messages and each gets its own result, unlike a TUI pane."""
    fifo_write(d, user_line(text))
    bump_sent(d)
    out("SENT", a.name)


def wait(a, notes, d):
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


def read(a, notes, d, meta):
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


def status(a, d, meta):
    out("CLI_WORKER", a.name, state_of(meta), "headless", "-", meta.get("cwd", "-"), meta.get("session_id") or "-",
        "busy=-", f"last={last_event_age(d)}s")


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


def stop(a, d, meta):
    halt(d, a.name, meta)
    update_meta(d, stopped=True)
    out("WORKER_STOPPED", a.name, meta.get("session_id") or "-")


def attach(a, d, meta):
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
