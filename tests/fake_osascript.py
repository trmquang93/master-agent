"""A stand-in for osascript: records each script in FAKE_OSA_LOG. FAKE_OSA_MODE=ok (default) succeeds, `denied`
fails like a missing Automation permission (-1743). With FAKE_TMUX_STATE it also attaches a control client to the
session named in the command the script types or runs (`attach -t`), as iTerm's window would, with a tty of its own.
A `split vertically` script (the viewer's split of the master's pane) is read like iTerm would: it finds the
master's session by the id in the script and compares the tty in the script with FAKE_OSA_MASTER_TTY (the tty of
that iTerm session; unset: it matches), then prints `OK <new unique id> <new tty>`. More modes: notfound
(NOTFOUND), notrunning (NOTRUNNING), missingvalue (an -1700 error: the pane's id could not be read), noattach (the
split opens but no tmux client ever attaches: the command failed there). FAKE_OSA_DELAY seconds: how long the
script takes (two concurrent `viewer` calls overlap)."""
import fcntl
import json
import os
import re
import sys
import time

script = sys.argv[sys.argv.index("-e") + 1] if "-e" in sys.argv else ""
with open(os.environ["FAKE_OSA_LOG"], "a") as log:
    log.write(json.dumps(script) + "\n")
mode = os.environ.get("FAKE_OSA_MODE")
time.sleep(float(os.environ.get("FAKE_OSA_DELAY", "0")))
if mode == "denied":
    sys.stderr.write("execution error: Not authorized to send Apple events to iTerm. (-1743)\n")
    sys.exit(1)
split = "split vertically" in script
if split and mode in ("notfound", "notrunning"):
    print(mode.upper())
    sys.exit(0)
if split and mode == "missingvalue":
    sys.stderr.write("execution error: iTerm got an error: Can't get unique id of missing value. (-1700)\n")
    sys.exit(1)
if split:
    expect = re.search(r'\(tty of s\) is not "([^"]*)"', script)
    master = os.environ.get("FAKE_OSA_MASTER_TTY")
    if expect and master is not None and master != expect.group(1):
        print("WRONGTTY")
        sys.exit(0)
state_path, session = os.environ.get("FAKE_TMUX_STATE"), re.search(r"attach -t '?=?([A-Za-z0-9_.-]+)", script)
tty = ""
if state_path and session:
    with open(state_path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(state_path) as f:
            state = json.load(f)
        state["n_client"] = state.get("n_client", 0) + 1
        tty = f"/dev/ttysfake{state['n_client']}"
        if mode != "noattach" or not split:
            state.setdefault("clients", []).append({"session": session.group(1), "control": "-CC" in script, "tty": tty})
        with open(state_path, "w") as f:
            json.dump(state, f)
if split:
    print("OK FAKE-ITERM-SPLIT-1 " + (tty or "/dev/ttysfake0"))
