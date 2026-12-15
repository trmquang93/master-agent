"""A stand-in for tmux, for worker_tmux.py tests: the subset it uses, state in the JSON file FAKE_TMUX_STATE.

Use it as BRIDGE_TMUX="python3 fake_tmux.py". The state holds panes (id, session, window, screen, input typed so
far, submitted messages, @options, dead flags), named buffers, attached clients, set hooks and a log of every call
(argv and stdin) so a test can assert what was passed where. It also keeps each window's height and active pane,
the session's current window (a new window or split without `-d` takes them over, as in tmux) and pane heights
(a split halves the target; `select-layout even-vertical` stacks evenly), so a test can see what moved under the user. A test plays claude by editing a pane's `screen`:
`initial_screen` is what a new pane shows, `submit_screen` (a busy status line by default; null: nothing
happens) replaces the screen when Enter is pressed. FAKE_TMUX_WATCH (a file) is copied into the log entry of each paste-buffer. `;` as a separate argument chains commands, as tmux does.
"""
import fcntl
import json
import os
import re
import sys

STATE = os.environ["FAKE_TMUX_STATE"]
ALLOWED = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
           "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_OAUTH_TOKEN", "BRIDGE_REGISTRY",
           "BRIDGE_SETTINGS")  # what a worker's environment may keep
DEFAULT = {"server": False, "panes": [], "buffers": {}, "clients": [], "hooks": {}, "options": {}, "log": [],
           "n_pane": 0, "n_window": 0, "initial_screen": "Welcome\n❯ ", "submit_screen": "✻ Working… (3s · esc to interrupt)\n", "windows": {}}


def load():
    try:
        with open(STATE) as f:
            return {**DEFAULT, **json.load(f)}
    except FileNotFoundError:
        return json.loads(json.dumps(DEFAULT))


def save(state):
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE + ".tmp", STATE)


def fail(message):
    sys.stderr.write(message + "\n")
    sys.exit(1)


def opts(args, takes):
    """Split flags (`takes` = those with a value) from positionals."""
    flags, rest, i = {}, [], 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-") and len(arg) > 1 and arg != "-":
            if arg in takes:
                flags[arg] = args[i + 1]
                i += 1
            else:
                flags[arg] = True
        else:
            rest.append(arg)
        i += 1
    return flags, rest


def session_of(target):
    """tmux's target-session: a leading `=` asks for an exact name (the fake always matches exact)."""
    return target.lstrip("=").rstrip(":")


def pane_by(state, target):
    for pane in state["panes"]:
        if pane["id"] == target:
            return pane
    fail(f"can't find pane: {target}")


def expand(fmt, pane=None, client=None, state=None):
    def one(match):
        key = match.group(1)
        if pane is not None:
            win = (state or {}).get("windows", {}).get(pane["window"], {})
            table = {"pane_height": str(pane.get("height", 0)), "window_height": str(win.get("height", 0)),
                     "pane_active": "1" if win.get("active") == pane["id"] else "0", "pane_id": pane["id"], "session_name": pane["session"], "window_id": pane["window"],
                     "pane_dead": "1" if pane["dead"] else "0", "pane_dead_status": str(pane["dead_status"]) if pane["dead"] else "",
                     "pane_title": pane["title"]}
            if key in table:
                return table[key]
            if key.startswith("@"):
                return pane["opts"].get(key, "")
        if client is not None and key == "client_control_mode":
            return "1" if client["control"] else "0"
        if client is not None and key == "client_tty":
            return client.get("tty", "")
        return ""
    return re.sub(r"#\{([^}]*)\}", one, fmt)


def make_pane(state, session, window, cwd, command, name, height=0):
    pane = {"height": height, "id": f"%{state['n_pane']}", "session": session, "window": window, "cwd": cwd, "command": command,
            "name": name, "screen": state["initial_screen"], "input": "", "submitted": [], "opts": {}, "dead": False,
            "dead_status": 0, "title": ""}
    state["n_pane"] += 1
    state["panes"].append(pane)
    win = state["windows"].setdefault(window, {"height": height, "active": pane["id"]})
    win["active"] = win["active"] if len([p for p in state["panes"] if p["window"] == window]) > 1 else pane["id"]
    return pane


def stack(state, window):
    """select-layout even-vertical: the panes of the window one above the other, heights differing by at most 1."""
    panes = [p for p in state["panes"] if p["window"] == window]
    room = state["windows"][window]["height"] - (len(panes) - 1)
    for i, pane in enumerate(panes):
        pane["height"] = room // len(panes) + (1 if i < room % len(panes) else 0)


def new_window_id(state):
    state["n_window"] += 1
    return f"@{state['n_window'] - 1}"


def run(state, argv, stdin):
    cmd, args = argv[0], argv[1:]
    if cmd != "start-server" and cmd != "new-session" and not state["server"]:
        fail("no server running on /tmp/tmux-0/fake")
    if cmd == "start-server":
        state["server"] = True
    elif cmd in ("set-option", "set"):
        flags, rest = opts(args, ("-t",))
        if "-p" in flags:
            pane_by(state, flags["-t"])["opts"][rest[0]] = rest[1]
        else:
            state["options"][rest[0]] = rest[1]
    elif cmd in ("show-options", "show"):
        flags, rest = opts(args, ("-t",))
        value = pane_by(state, flags["-t"])["opts"].get(rest[0]) if "-p" in flags else state["options"].get(rest[0])
        if value is not None:
            print(value)
    elif cmd == "delete-buffer":
        flags, _ = opts(args, ("-b",))
        state["buffers"].pop(flags["-b"], None)
    elif cmd == "set-hook":
        flags, rest = opts(args, ("-t",))
        state["hooks"][rest[0]] = rest[1]
    elif cmd in ("new-session", "new-window", "split-window"):
        flags, rest = opts(args, ("-s", "-n", "-c", "-x", "-y", "-F", "-t"))
        command = rest[0] if rest else ""
        if cmd == "new-session":
            state["server"] = True
            window = new_window_id(state)
            pane = make_pane(state, flags["-s"], window, flags.get("-c", ""), command, flags.get("-n"), int(flags.get("-y", 24)))
            state.setdefault("current", {})[flags["-s"]] = window
        elif cmd == "new-window":
            session = session_of(flags["-t"])
            window = new_window_id(state)
            height = next((state["windows"][p["window"]]["height"] for p in state["panes"] if p["session"] == session), 24)
            pane = make_pane(state, session, window, flags.get("-c", ""), command, flags.get("-n"), height)
            state["windows"][window]["height"] = height
            if "-d" not in flags:
                state.setdefault("current", {})[session] = window
        else:
            target = next((p for p in state["panes"] if flags["-t"] in (p["window"], p["id"])), None)
            if not target:
                fail(f"can't find window: {flags['-t']}")
            win = state["windows"][target["window"]]
            if flags["-t"] == target["window"]:
                target = pane_by(state, win["active"])
            new = (target["height"] - 1) // 2
            target["height"] -= new + 1
            pane = make_pane(state, target["session"], target["window"], flags.get("-c", ""), command, None, new)
            if "-d" not in flags:
                win["active"] = pane["id"]
        if "-P" in flags:
            print(expand(flags.get("-F", "#{pane_id}"), pane, state=state))
    elif cmd == "list-panes":
        flags, _ = opts(args, ("-F", "-t"))
        for pane in state["panes"]:
            target = flags.get("-t", "")
            if "-a" in flags or target in (pane["session"], pane["window"]):
                print(expand(flags.get("-F", "#{pane_id}"), pane, state=state))
    elif cmd == "list-clients":
        flags, _ = opts(args, ("-F", "-t"))
        for client in state["clients"]:
            if client["session"] == session_of(flags.get("-t", client["session"])):
                print(expand(flags.get("-F", ""), client=client))
    elif cmd == "select-pane":
        flags, _ = opts(args, ("-t", "-T"))
        if "-T" in flags:
            pane_by(state, flags["-t"])["title"] = flags["-T"]
    elif cmd == "select-layout":
        flags, rest = opts(args, ("-t",))
        if rest and rest[0] == "even-vertical":
            stack(state, flags["-t"])
    elif cmd == "has-session":
        flags, _ = opts(args, ("-t",))
        if not any(p["session"] == session_of(flags["-t"]) for p in state["panes"]):
            fail(f"can't find session: {flags['-t']}")
    elif cmd == "display-message":
        flags, rest = opts(args, ("-t", "-F"))
        session = session_of(flags["-t"])
        window = state.get("current", {}).get(session)
        print(expand(rest[0], pane_by(state, state["windows"][window]["active"]), state=state))
    elif cmd == "load-buffer":
        flags, rest = opts(args, ("-b",))
        state["buffers"][flags["-b"]] = stdin
    elif cmd == "paste-buffer":
        flags, _ = opts(args, ("-b", "-t"))
        if flags["-b"] not in state["buffers"]:
            fail(f"no buffer {flags['-b']}")
        pane = pane_by(state, flags["-t"])
        pane["input"] += state["buffers"][flags["-b"]]
        if "-d" in flags:
            del state["buffers"][flags["-b"]]
    elif cmd == "send-keys":
        flags, rest = opts(args, ("-t",))
        pane = pane_by(state, flags["-t"])
        for key in rest:
            if key == "Enter" and pane["input"]:
                pane["submitted"].append(pane["input"])
                pane["input"] = ""
                if state["submit_screen"]:
                    pane["screen"] = state["submit_screen"]
    elif cmd == "capture-pane":
        flags, _ = opts(args, ("-t", "-S"))
        print(pane_by(state, flags["-t"])["screen"])
    elif cmd == "kill-pane":
        flags, _ = opts(args, ("-t",))
        state["panes"].remove(pane_by(state, flags["-t"]))
    elif cmd == "respawn-pane":
        flags, rest = opts(args, ("-t", "-c"))
        pane = pane_by(state, flags["-t"])
        pane.update(dead=False, dead_status=0, command=rest[0] if rest else "", screen=state["initial_screen"])
    elif cmd == "detach-client":
        flags, _ = opts(args, ("-s", "-t"))
        if "-t" in flags:  # one client, by its tty
            state["clients"] = [c for c in state["clients"] if c.get("tty") != flags["-t"]]
        else:
            state["clients"] = [c for c in state["clients"] if c["session"] != session_of(flags.get("-s", ""))]
    elif cmd == "kill-server":
        state.update(server=False, panes=[], clients=[])
    else:
        fail(f"unknown command: {cmd}")


def main(argv):
    while argv[:1] in (["-L"], ["-f"]):
        argv = argv[2:]
    stdin = sys.stdin.read() if "load-buffer" in argv else ""
    with open(STATE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load()
        entry = {"argv": argv, "stdin": stdin,
                 "leak": [k for k in os.environ if k.startswith(("CLAUDE", "BRIDGE_")) and k not in ALLOWED],
                 "head": sys.argv[1:5]}
        if os.environ.get("FAKE_TMUX_WATCH") and "paste-buffer" in argv:  # what that file held when the paste happened
            try:
                with open(os.environ["FAKE_TMUX_WATCH"]) as f:
                    entry["watch"] = f.read()
            except OSError:
                entry["watch"] = ""
        state["log"].append(entry)
        chain, current = [], []
        for arg in argv:
            if arg == ";":
                chain.append(current)
                current = []
            else:
                current.append(arg)
        chain.append(current)
        try:
            for command in chain:
                run(state, command, stdin)
        finally:
            save(state)


if __name__ == "__main__":
    main(sys.argv[1:])
