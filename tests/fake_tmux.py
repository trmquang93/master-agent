"""A stand-in for tmux, for worker_tmux.py tests: the subset it uses, state in the JSON file FAKE_TMUX_STATE.

Use it as BRIDGE_TMUX="python3 fake_tmux.py". The state holds panes (id, session, window, screen, input typed so
far, submitted messages, @options, dead flags), named buffers, attached clients, set hooks and a log of every call
(argv and stdin) so a test can assert what was passed where. It also keeps each window's height and active pane,
the session's current window (a new window or split without `-d` takes them over, as in tmux) and pane heights
(a split halves the target; `select-layout even-vertical` stacks evenly), so a test can see what moved under the user. A test plays claude by editing a pane's `screen`:
`initial_screen` is what a new pane shows, `submit_screen` (a busy status line by default; null: nothing
happens) replaces the screen when Enter is pressed. FAKE_TMUX_WATCH (a file) is copied into the log entry of each paste-buffer. `;` as a separate argument chains commands, as tmux does.
Master mode (the tool inside the user's own tmux, `-S <path>` instead of `-L`): panes also have left/top/width, a tty
(`/dev/ttys777`, what fake_ps.py answers) and pane-level hooks; windows have a width and a `zoomed` flag a test sets;
`split-window -h -l N%`, `select-layout -E` (evens the column of the target pane), `break-pane`, `join-pane`,
`set-option -p -u`, `show-environment` (the lines of state["server_env"]) and `$N` session ids work as in tmux, and
a pane leaving a two-column window gives its space to its neighbours. `select-layout <layout string>` (the checksum is
verified) gives the leaves to the window's panes in pane order, as tmux does; a pane that is split or joined comes
right after its target in that order; window options (`set-option -w`) are kept per window; `select-window`; a window
that loses its last pane is gone (the session's current window moves on).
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
           "n_pane": 0, "n_window": 0, "session_ids": {}, "server_env": [], "initial_screen": "Welcome\n❯ ", "submit_screen": "✻ Working… (3s · esc to interrupt)\n", "windows": {}}


def load():
    try:
        with open(STATE) as f:
            state = {**DEFAULT, **json.load(f)}
        for pane in state["panes"]:  # a test may add a bare pane
            for key, value in (("left", 0), ("top", 0), ("width", 200), ("tty", "/dev/ttys777"), ("hooks", {})):
                pane.setdefault(key, value)
        return state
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


CUR = {}


def session_id(name):
    return CUR["session_ids"].setdefault(name, "$%d" % len(CUR["session_ids"]))


def session_of(target):
    """tmux's target-session: a leading `=` asks for an exact name (the fake always matches exact); `$N` is an id."""
    target = target.lstrip("=").rstrip(":")
    return next((n for n, i in CUR["session_ids"].items() if i == target), target)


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
                     "pane_dead": "1" if pane["dead"] else "0", "pane_current_path": pane["cwd"], "pane_dead_status": str(pane["dead_status"]) if pane["dead"] else "",
                     "pane_title": pane["title"], "pane_top": str(pane["top"]), "pane_left": str(pane["left"]),
                     "pane_width": str(pane["width"]), "pane_tty": pane["tty"], "session_id": session_id(pane["session"]),
                     "window_width": str(win.get("width", 0)), "window_zoomed_flag": "1" if win.get("zoomed") else "0"}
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


def make_pane(state, session, window, cwd, command, name, height=0, width=200):
    session_id(session)
    pane = {"height": height, "width": width, "left": 0, "top": 0, "tty": "/dev/ttys777", "hooks": {}, "id": f"%{state['n_pane']}", "session": session, "window": window, "cwd": cwd, "command": command,
            "name": name, "screen": state["initial_screen"], "input": "", "submitted": [], "opts": {}, "dead": False,
            "dead_status": 0, "title": ""}
    state["n_pane"] += 1
    state["panes"].append(pane)
    win = state["windows"].setdefault(window, {"height": height, "width": width, "active": pane["id"]})
    win["active"] = win["active"] if len([p for p in state["panes"] if p["window"] == window]) > 1 else pane["id"]
    return pane


def stack(state, window):
    """select-layout even-vertical: the panes of the window one above the other, heights differing by at most 1."""
    panes = [p for p in state["panes"] if p["window"] == window]
    room = state["windows"][window]["height"] - (len(panes) - 1)
    for i, pane in enumerate(panes):
        pane["height"] = room // len(panes) + (1 if i < room % len(panes) else 0)


def even_column(column, total):
    """Stack the panes of one column (top to bottom) evenly in `total` rows, a separator line between them."""
    room = total - (len(column) - 1)
    top = column[0]["top"]
    for i, pane in enumerate(column):
        pane["height"] = room // len(column) + (1 if i < room % len(column) else 0)
        pane["top"] = top
        top += pane["height"] + 1


def place(target, pane, horizontal, percent=None):
    """tmux's split: the new pane takes `percent` of the target's width (else half) or half its height."""
    if horizontal:
        new = target["width"] * percent // 100 if percent else (target["width"] - 1) // 2
        target["width"] -= new + 1
        pane.update(left=target["left"] + target["width"] + 1, top=target["top"], width=new, height=target["height"])
    else:
        new = (target["height"] - 1) // 2
        target["height"] -= new + 1
        pane.update(left=target["left"], width=target["width"], top=target["top"] + target["height"] + 1, height=new)


def leave_layout(state, pane, window_height):
    """`pane` is gone from its window (killed, broken out, joined elsewhere): in a two-column window the rest of its
    column grows, or the column on its left when it was alone (a one-column legacy window keeps its heights)."""
    rest = [p for p in state["panes"] if p["window"] == pane["window"] and p is not pane]
    if not any(p["left"] for p in rest + [pane]):
        return
    column = sorted((p for p in rest if p["left"] == pane["left"] and p["width"] == pane["width"]), key=lambda p: p["top"])
    if column:
        even_column(column, window_height)
    else:
        for p in rest:
            if p["left"] + p["width"] + 1 == pane["left"]:
                p["width"] += pane["width"] + 1


def checksum(body):
    csum = 0
    for ch in body:
        csum = (csum >> 1) + ((csum & 1) << 15)
        csum = (csum + ord(ch)) & 0xFFFF
    return "%04x" % csum


def parse_layout(text):
    """tmux's layout string -> the leaves [(left, top, width, height)] in order; the checksum must be right."""
    csum, _, body = text.partition(",")
    if csum != checksum(body):
        fail("invalid layout: " + text)
    leaves = []

    def cell(i):
        m = re.compile(r"(\d+)x(\d+),(\d+),(\d+)").match(body, i)
        if not m:
            fail("invalid layout: " + text)
        w, h, x, y = (int(g) for g in m.groups())
        i = m.end()
        if i < len(body) and body[i] in "{[":
            close = "}" if body[i] == "{" else "]"
            i += 1
            while True:
                i = cell(i)
                if body[i] == ",":
                    i += 1
                    continue
                break
            if body[i] != close:
                fail("invalid layout: " + text)
            i += 1
        else:
            m = re.compile(r",(\d+)").match(body, i)
            if m and body[m.end():m.end() + 1] != "x":
                i = m.end()
            leaves.append((x, y, w, h))
        return i

    if cell(0) != len(body):
        fail("invalid layout: " + text)
    return leaves


def drop_window_if_empty(state, window):
    """A window that lost its last pane is gone; the session's current window moves to another one."""
    if any(p["window"] == window for p in state["panes"]):
        return
    state["windows"].pop(window, None)
    for session, current in list(state.get("current", {}).items()):
        if current == window:
            rest = [p["window"] for p in state["panes"] if p["session"] == session]
            if rest:
                state["current"][session] = rest[-1]


def after_target(state, pane, target):
    """tmux puts a split or joined pane right after its target in the window's pane order."""
    state["panes"].remove(pane)
    state["panes"].insert(state["panes"].index(target) + 1, pane)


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
        if "-w" in flags:
            state.setdefault("woptions", {}).setdefault(flags["-t"], {})[rest[0]] = rest[1]
        elif "-p" in flags and "-u" in flags:
            pane_by(state, flags["-t"])["opts"].pop(rest[0], None)
        elif "-p" in flags:
            pane_by(state, flags["-t"])["opts"][rest[0]] = rest[1]
        else:
            state["options"][rest[0]] = rest[1]
    elif cmd in ("show-options", "show"):
        flags, rest = opts(args, ("-t",))
        if "-w" in flags:
            value = state.get("woptions", {}).get(flags["-t"], {}).get(rest[0])
        else:
            value = pane_by(state, flags["-t"])["opts"].get(rest[0]) if "-p" in flags else state["options"].get(rest[0])
        if value is not None:
            print(value)
    elif cmd == "delete-buffer":
        flags, _ = opts(args, ("-b",))
        state["buffers"].pop(flags["-b"], None)
    elif cmd == "set-hook":
        flags, rest = opts(args, ("-t",))
        if "-p" in flags:
            pane_by(state, flags["-t"])["hooks"][rest[0]] = rest[1]
        else:
            state["hooks"][rest[0]] = rest[1]
    elif cmd in ("new-session", "new-window", "split-window"):
        flags, rest = opts(args, ("-s", "-n", "-c", "-x", "-y", "-F", "-t", "-l"))
        command = rest[0] if rest else ""
        if cmd == "new-session":
            state["server"] = True
            window = new_window_id(state)
            pane = make_pane(state, flags["-s"], window, flags.get("-c", ""), command, flags.get("-n"), int(flags.get("-y", 24)),
                             int(flags.get("-x", 200)))
            state.setdefault("current", {})[flags["-s"]] = window
        elif cmd == "new-window":
            session = session_of(flags["-t"])
            window = new_window_id(state)
            size = next((state["windows"][p["window"]] for p in state["panes"] if p["session"] == session), {})
            height, width = size.get("height", 24), size.get("width", 200)
            pane = make_pane(state, session, window, flags.get("-c", ""), command, flags.get("-n"), height, width)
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
            pane = make_pane(state, target["session"], target["window"], flags.get("-c", ""), command, None, 0)
            after_target(state, pane, target)
            pct = int(flags["-l"].rstrip("%")) if "-l" in flags else None
            place(target, pane, "-h" in flags, pct)
            if "-d" not in flags:
                win["active"] = pane["id"]
        if "-P" in flags:
            print(expand(flags.get("-F", "#{pane_id}"), pane, state=state))
        if state.get("vanish"):  # a claude that exits at once: the pane is gone before the next command
            state["panes"].remove(pane)
    elif cmd == "list-panes":
        flags, _ = opts(args, ("-F", "-t"))
        for pane in state["panes"]:
            target = flags.get("-t", "")
            if "-a" in flags or session_of(target) == pane["session"] or target == pane["window"]:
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
        if "-E" in flags:  # even the column of the target pane, nothing else
            pane = pane_by(state, flags["-t"])
            column = sorted((p for p in state["panes"] if p["window"] == pane["window"] and p["left"] == pane["left"]
                             and p["width"] == pane["width"]), key=lambda p: p["top"])
            even_column(column, sum(p["height"] for p in column) + len(column) - 1)
        elif rest and rest[0] == "even-vertical":
            stack(state, flags["-t"])
        elif rest:
            window = flags["-t"]
            panes_here = [p for p in state["panes"] if p["window"] == window]
            leaves = parse_layout(rest[0])
            if len(leaves) != len(panes_here):
                fail("can't set layout: size mismatch")
            for pane, (x, y, w, h) in zip(panes_here, leaves):
                pane.update(left=x, top=y, width=w, height=h)
    elif cmd == "select-window":
        flags, _ = opts(args, ("-t",))
        pane = next(p for p in state["panes"] if p["window"] == flags["-t"])
        state.setdefault("current", {})[pane["session"]] = flags["-t"]
    elif cmd == "has-session":
        flags, _ = opts(args, ("-t",))
        if not any(p["session"] == session_of(flags["-t"]) for p in state["panes"]):
            fail(f"can't find session: {flags['-t']}")
    elif cmd == "display-message":
        flags, rest = opts(args, ("-t", "-F"))
        if flags["-t"].startswith("%"):
            print(expand(rest[0], pane_by(state, flags["-t"]), state=state))
        else:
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
        pane = pane_by(state, flags["-t"])
        state["panes"].remove(pane)
        leave_layout(state, pane, state["windows"][pane["window"]]["height"])
        drop_window_if_empty(state, pane["window"])
    elif cmd == "break-pane":
        flags, _ = opts(args, ("-s", "-n"))
        pane = pane_by(state, flags["-s"])
        old = state["windows"][pane["window"]]
        flags_window = pane["window"]
        state["panes"].remove(pane)
        leave_layout(state, pane, old["height"])
        state["panes"].append(pane)
        drop_window_if_empty(state, flags_window)
        window = new_window_id(state)
        state["windows"][window] = {"height": old["height"], "width": old["width"], "active": pane["id"]}
        pane.update(window=window, left=0, top=0, width=old["width"], height=old["height"], name=flags.get("-n"))
    elif cmd == "join-pane":
        flags, _ = opts(args, ("-s", "-t", "-l"))
        pane, target = pane_by(state, flags["-s"]), pane_by(state, flags["-t"])
        source_window = pane["window"]
        state["panes"].remove(pane)
        leave_layout(state, pane, state["windows"][pane["window"]]["height"])
        state["panes"].append(pane)
        after_target(state, pane, target)
        pane.update(window=target["window"], session=target["session"])
        drop_window_if_empty(state, source_window)
        place(target, pane, "-h" in flags, int(flags["-l"].rstrip("%")) if "-l" in flags else None)
    elif cmd == "show-environment":
        print("\n".join(state["server_env"]))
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
    while argv[:1] in (["-L"], ["-f"], ["-S"]):
        argv = argv[2:]
    if argv == ["-V"]:
        print("tmux " + os.environ.get("FAKE_TMUX_VERSION", "3.8a"))
        return
    stdin = sys.stdin.read() if "load-buffer" in argv else ""
    with open(STATE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load()
        CUR.update(state)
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
