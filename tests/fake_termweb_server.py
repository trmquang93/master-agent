#!/usr/bin/env python3
"""Stand-in for termweb_server.py (BRIDGE_TERMWEB_SERVER): same arguments, a state file and a control socket that
answers code / status / stop. No iTerm, no websocket."""
import json
import os
import socketserver
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import termweb_core as core  # noqa: E402

args = sys.argv[1:]
get = lambda name: args[args.index(name) + 1]
if "--restore" in args:  # what the real server does after a crash: put the panes back, forget the sizes, say so
    path = os.path.join(get("--notes"), "state", "termweb.json")
    state = core.read_state(path) or {}
    saved = state.pop("reflow_orig", None)
    if saved:
        with open(os.path.join(get("--notes"), "state", "fake-restored.json"), "w") as f:
            json.dump(saved, f)
        core.write_state(path, state)
    sys.exit(0)
notes, bind, ctl = get("--notes"), get("--bind"), get("--ctl")
if os.environ.get("FAKE_SERVER_FAIL"):
    print("ERROR\tfake refusal: " + os.environ["FAKE_SERVER_FAIL"], file=sys.stderr, flush=True)
    sys.exit(2)
auth = core.Auth()
mode = "write" if "--write" in args else "read-only"
stop = []


class H(socketserver.StreamRequestHandler):
    def handle(self):
        cmd = json.loads(self.rfile.readline() or "{}").get("cmd")
        if cmd == "code":
            out = {"ok": True, "code": auth.mint_code(), "ttl": core.CODE_TTL_S}
        elif cmd == "status":
            out = {"ok": True, "pid": os.getpid(), "clients": 0, "idle_left": 1700, "mode": mode, "port": 4321,
                   "ip": bind, "life_left": 40000}
        else:
            stop.append(1)
            out = {"ok": True}
        self.wfile.write((json.dumps(out) + "\n").encode())


if os.path.exists(ctl):
    os.unlink(ctl)
server = socketserver.UnixStreamServer(ctl, H)
server.timeout = 0.2
core.write_state(os.path.join(notes, "state", "termweb.json"),
                 {"pid": os.getpid(), "started": int(time.time()), "ip": bind, "port": 4321, "mode": mode,
                  "session": get("--session"), "ctl": ctl, "ready": True})
while not stop:
    server.handle_request()
os.unlink(ctl)
os.unlink(os.path.join(notes, "state", "termweb.json"))
