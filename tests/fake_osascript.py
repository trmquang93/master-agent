"""A stand-in for osascript: records each script in FAKE_OSA_LOG. FAKE_OSA_MODE=ok (default) succeeds, `denied`
fails like a missing Automation permission (-1743). With FAKE_TMUX_STATE it also attaches a control client to the
session named after `attach -t` in the script, as iTerm's window would."""
import json
import os
import re
import sys

script = sys.argv[sys.argv.index("-e") + 1] if "-e" in sys.argv else ""
with open(os.environ["FAKE_OSA_LOG"], "a") as log:
    log.write(json.dumps(script) + "\n")
if os.environ.get("FAKE_OSA_MODE") == "denied":
    sys.stderr.write("execution error: Not authorized to send Apple events to iTerm. (-1743)\n")
    sys.exit(1)
state_path, session = os.environ.get("FAKE_TMUX_STATE"), re.search(r"attach -t =?(\S+?)\\?\"", script)
if state_path and session:
    with open(state_path) as f:
        state = json.load(f)
    state.setdefault("clients", []).append({"session": session.group(1), "control": "-CC" in script})
    with open(state_path, "w") as f:
        json.dump(state, f)
