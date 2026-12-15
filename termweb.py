#!/usr/bin/env python3
"""Web view of the master's iTerm tab (master + worker panes) for a phone on the same Tailscale network.

Usage:
  termweb.py setup                      one time: private venv with `iterm2` (needs network)
  termweb.py start [--write] [--session UUID] [--idle-min 30] [--max-hours 12] [--allow-node NAME]
  termweb.py url                        a fresh one-time URL (valid 10 min, single use)
  termweb.py status | stop             stop also puts back a pane a killed server left resized (Reflow)

Read-only unless started with --write (typing and the page's Reflow button, which resizes the selected pane). It binds only this Mac's Tailscale IPv4 and refuses to start without one.
Prints TAG<TAB>fields lines like the other scripts. The one-time URL is printed once by `start`/`url`: relay it to the
user, never store it. State: <notes>/state/termweb.{json,log,lock}.
"""
import argparse
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True
import bridge_common as common  # noqa: E402
import termweb_core as core  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
common.DO.update({
    "TERMWEB_STARTED": "tell the user the URL once (open it on the phone within 10 minutes: the first open burns the code) "
                       "and whether typing is on; never write the URL to notes, memory or files; `termweb.py stop` when "
                       "done; `termweb.py url` mints a new code for another device",
    "TERMWEB_URL": "tell the user the URL once (single use, valid 10 minutes); never write it to notes, memory or files",
    "TERMWEB_STOPPED": "the web view is off: the URL no longer works",
    "TERMWEB_SETUP": "run `termweb.py start` (add --write only when the user wants to type from the phone)",
})


def venv_dir():
    return os.environ.get("BRIDGE_TERMWEB_VENV") or os.path.join(common.bridge_home(), "termweb-venv")


def venv_python():
    return os.path.join(venv_dir(), "bin", "python")


def state_dir(notes):
    return os.path.join(notes, "state")


def ctl_path(notes):
    path = os.path.join(state_dir(notes), "termweb.sock")
    if len(path) > 100:  # sun_path limit
        path = os.path.join(tempfile.gettempdir(), f"termweb-{os.getuid()}-{hashlib.sha1(notes.encode()).hexdigest()[:10]}.sock")
    return path


def read_state(notes):
    try:
        return common.load_json(os.path.join(state_dir(notes), "termweb.json"), None)
    except common.BridgeError:
        return None


def ask(path, cmd, timeout=5):
    """One request to the server's control socket; None when nothing answers."""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall((json.dumps({"cmd": cmd}) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode())
    except (OSError, ValueError):
        return None


def venv_ok():
    if not os.access(venv_python(), os.X_OK):
        return False
    r = subprocess.run([venv_python(), "-I", "-c", "import iterm2, websockets"], capture_output=True)
    return r.returncode == 0


def cmd_setup(a):
    if not os.access(venv_python(), os.X_OK):
        r = subprocess.run([sys.executable, "-m", "venv", venv_dir()], capture_output=True, text=True)
        if r.returncode != 0:
            raise common.BridgeError("venv failed: " + r.stderr.strip()[-200:])
    r = subprocess.run([venv_python(), "-m", "pip", "install", "--disable-pip-version-check", "-q", "iterm2>=2.33"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise common.BridgeError("pip install iterm2 failed (network?): " + r.stderr.strip()[-200:])
    r = subprocess.run([venv_python(), "-I", "-c", "import iterm2, websockets; print(iterm2.__version__)"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise common.BridgeError("import check failed: " + r.stderr.strip()[-200:])
    return [f"TERMWEB_SETUP\tok\titerm2 {r.stdout.strip()}"]


def url_for(state, code):
    return f"http://{state['ip']}:{state['port']}/#c={code}"


def fresh_url(state):
    answer = ask(state.get("ctl", ""), "code")
    if not answer or not answer.get("ok"):
        raise common.BridgeError("the web view does not answer: `termweb.py stop`, then start again")
    return url_for(state, answer["code"]), answer.get("ttl", core.CODE_TTL_S)


def running(notes):
    state = read_state(notes)
    if state and ask(state.get("ctl", ""), "status", 2):
        return state
    return None


def cmd_start(a, notes):
    session = (a.session or os.environ.get("ITERM_SESSION_ID", "")).rpartition(":")[2]
    if not session:
        raise common.BridgeError("no iTerm session: run this from the master's iTerm tab (ITERM_SESSION_ID), or pass --session <uuid>")
    if not venv_ok():
        raise common.BridgeError("termweb is not set up: run `termweb.py setup` once (private venv + pip install iterm2)")
    ip = core.tailnet_ip()
    os.makedirs(state_dir(notes), exist_ok=True)
    with common.locked(os.path.join(state_dir(notes), "termweb.lock"), timeout=10):
        if running(notes):
            raise common.BridgeError("a web view already runs for this project: `termweb.py url` for a new code, "
                                     "`termweb.py stop` to turn it off (to change --write, stop and start again)")
        restore_left(notes, read_state(notes) or {})  # a crashed server's resized pane, before the new server records its own sizes
        log_path = os.path.join(state_dir(notes), "termweb.log")
        try:
            if os.path.getsize(log_path) > core.LOG_MAX:
                os.replace(log_path, log_path + ".1")
        except OSError:
            pass
        ctl = ctl_path(notes)
        argv = [venv_python(), "-I", os.environ.get("BRIDGE_TERMWEB_SERVER") or os.path.join(HERE, "termweb_server.py"), "--notes", notes, "--bind", ip,
                "--session", session, "--ctl", ctl, "--idle-min", str(a.idle_min), "--max-hours", str(a.max_hours)]
        argv += ["--write"] if a.write else []
        for node in a.allow_node:
            argv += ["--allow-node", node]
        # a clean environment: no Claude or bridge variables reach the server except the test overrides
        keep = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "BRIDGE_TAILSCALE", "BRIDGE_REGISTRY")
        env = {k: v for k, v in os.environ.items() if k in keep}
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=env,
                                    start_new_session=True, close_fds=True)
        finally:
            os.close(fd)
        give_up = time.time() + 15
        state = None
        while time.time() < give_up:
            if proc.poll() is not None:
                break
            state = read_state(notes)
            if state and state.get("pid") == proc.pid and state.get("ready"):
                break
            state = None
            time.sleep(0.2)
        if not state:
            if proc.poll() is None:
                proc.terminate()
            reason = last_error(log_path) or "the server did not become ready in 15 s (iTerm consent dialog or Automation prompt?)"
            raise common.BridgeError(reason)
        url, ttl = fresh_url(state)
    mode = "WRITE (typing on)" if a.write else "read-only"
    return [f"TERMWEB_STARTED\t{mode}\t{url}\tvalid {ttl // 60} min, single use\t{state['session']}"]


def last_error(path):
    """The last ERROR line the server printed (refusals are plain text, never a secret)."""
    try:
        with open(path, errors="replace") as f:
            lines = [l.strip() for l in f.readlines()[-30:] if l.startswith("ERROR\t")]
        return lines[-1].split("\t", 1)[1] if lines else ""
    except OSError:
        return ""


def cmd_url(a, notes):
    state = running(notes)
    if not state:
        raise common.BridgeError("no web view runs for this project: `termweb.py start`")
    url, ttl = fresh_url(state)
    return [f"TERMWEB_URL\t{url}\tvalid {ttl // 60} min, single use"]


def restore_left(notes, state):
    """A server that died with a pane resized left its original sizes in the state file: put the panes back."""
    if (state.get("reflow_orig") or {}).get("sizes") and venv_ok():
        server = os.environ.get("BRIDGE_TERMWEB_SERVER") or os.path.join(HERE, "termweb_server.py")
        try:
            subprocess.run([venv_python(), "-I", server, "--restore", "--notes", notes], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass


def cmd_status(a, notes):
    state = read_state(notes)
    answer = ask(state.get("ctl", ""), "status", 2) if state else None
    if not answer:
        if state:  # stale: the server died without cleaning up
            restore_left(notes, state)  # before the state file (and the saved sizes in it) goes
            for path in (os.path.join(state_dir(notes), "termweb.json"), state.get("ctl", "")):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        return ["TERMWEB_STATUS\tstopped"]
    idle = "-" if answer.get("idle_left") is None else f"{answer['idle_left'] // 60} min"
    return [f"TERMWEB_STATUS\trunning\t{answer['mode']}\t{answer['clients']} clients\tidle stop in {idle}\t"
            f"max life left {answer['life_left'] // 3600} h\tpid {answer['pid']}"]


def pid_is_ours(pid):
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return "termweb_server.py" in r.stdout


def cmd_stop(a, notes):
    state = read_state(notes)
    if not state:
        return ["TERMWEB_STOPPED\tnot running"]
    ask(state.get("ctl", ""), "stop", 3)
    pid = state.get("pid")
    give_up = time.time() + 6
    while time.time() < give_up and pid and pid_alive(pid):
        time.sleep(0.2)
    if pid and pid_alive(pid) and pid_is_ours(pid):
        os.kill(pid, signal.SIGTERM)
        time.sleep(1)
    restore_left(notes, read_state(notes) or {})  # the server died with a pane resized: put it back
    for path in (os.path.join(state_dir(notes), "termweb.json"), state.get("ctl", "")):
        try:
            os.unlink(path)
        except OSError:
            pass
    return ["TERMWEB_STOPPED"]


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


def main(argv):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    common_args = argparse.ArgumentParser(add_help=False)
    common_args.add_argument("--notes")
    sub = p.add_subparsers(dest="verb", required=True)
    sub.add_parser("setup", parents=[common_args])
    s = sub.add_parser("start", parents=[common_args])
    s.add_argument("--write", action="store_true", help="let the page type into the panes (default: read-only)")
    s.add_argument("--session")
    s.add_argument("--idle-min", type=float, default=30)
    s.add_argument("--max-hours", type=float, default=12)
    s.add_argument("--allow-node", action="append", default=[])
    for name in ("url", "status", "stop"):
        sub.add_parser(name, parents=[common_args])
    a = p.parse_args(argv)
    if a.verb == "setup":
        lines = cmd_setup(a)
    else:
        notes = common.notes_dir(a.notes)
        lines = {"start": cmd_start, "url": cmd_url, "status": cmd_status, "stop": cmd_stop}[a.verb](a, notes)
    print("\n".join(common.with_do(lines)))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (common.BridgeError, core.TermwebError) as e:
        print(f"ERROR\t{e}")
        sys.exit(2)
