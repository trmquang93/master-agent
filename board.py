#!/usr/bin/env python3
"""Status board of the worker grid: a read-only pane in the grid's empty cell (worker_tmux.py starts it).

  board.py --notes N [--server SOCK] [--master %PANE] [--session S] [--once]

Redraws every BRIDGE_BOARD_S seconds (5), and at once when its pane is resized: the workers of this grid (`--master` pane of the user's tmux, else the bridge
`--session`; `--server` is that tmux's socket, empty = the bridge server) with their state (busy, idle, dialog = a
trust dialog waits for the user, ended), the time since their transcript last moved, and their PRs from focus.json;
then the number of open items of their focus. Plain text, no item text, no network, no input (the pane is
`select-pane -d`, echo is off). It ends when its window has no worker pane left. `--once` prints one frame without screen codes.
"""
import argparse
import collections
import glob
import os
import shutil
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import worker_tmux as wt  # noqa: E402

REFRESH_S = float(os.environ.get("BRIDGE_BOARD_S", "5"))
STATES = {"dead": "ended"}


def ago(seconds):
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def mine(meta, server, master, session):
    """A live tmux worker of this grid."""
    if not isinstance(meta, dict) or meta.get("backend") != "tmux" or meta.get("stopped"):
        return False
    if master:
        return meta.get("server") == server and meta.get("master_pane") == master
    return not meta.get("server") and meta.get("session") == session


def workers(notes, server, master, session):
    """[(name, state, last seconds, focus id, session id)] of the grid's workers whose pane exists."""
    rows = []
    for path in sorted(glob.glob(os.path.join(glob.escape(notes), "workers", "*", "meta.json"))):
        try:
            meta = common.load_json(path, None)
        except common.BridgeError:
            continue
        if not mine(meta, server, master, session):
            continue
        state, busy = wt.state_and_busy(meta)
        if state in ("gone", "stopped"):
            continue
        label = "busy" if busy else "idle" if state == "alive" else STATES.get(state, state)
        rows.append((meta.get("name", "?"), label, wt.last_activity(meta), meta.get("focus") or "", meta.get("session_id") or ""))
    return rows


def prs_of(record, sid):
    worker = next((w for w in (record or {}).get("workers", []) if w.get("id") in (sid, "cli_" + sid)), None)
    return ",".join("#%s" % n for n in (worker or {}).get("prs", [])) or "-"


def frame(notes, server, master, session, width=80, height=24):
    """The board's lines, each at most `width` characters, at most `height` of them."""
    rows = workers(notes, server, master, session)
    fid = collections.Counter(r[3] for r in rows if focus.FOCUS_ID.fullmatch(r[3])).most_common(1)
    try:
        record = focus.load_all(notes).get(fid[0][0]) if fid else None
        items = focus.open_items(notes, fid[0][0]) if fid else None
    except (common.BridgeError, OSError, KeyError, TypeError):
        record, items = None, None
    size = max([len(r[0]) for r in rows] + [6])
    lines = [f"WORKERS {len(rows)}   {time.strftime('%H:%M:%S')}", f"{'name':<{size}}  {'state':<6}  {'last':>4}  PRs"]
    room = max(0, height - 3)
    shown = rows if len(rows) <= room else rows[:max(0, room - 1)]
    lines += [f"{n:<{size}}  {s:<6}  {ago(t):>4}  {prs_of(record, sid)}" for n, s, t, _, sid in shown]
    if len(shown) < len(rows):
        lines.append(f"+{len(rows) - len(shown)} more")
    lines.append("OPEN ITEMS " + ("-" if items is None else str(items)) + (f"   focus {fid[0][0]}" if fid else ""))
    return [l[:width] for l in lines][:height]


def draw(lines):
    sys.stdout.write("\033[?25l\033[H" + "".join(l + "\033[K\r\n" for l in lines) + "\033[J")
    sys.stdout.flush()


def alone(server, pane):
    """The board's window has no worker pane left (closed by hand: no layout step ran): the board ends, so it does
    not keep a window, or half of the master's, to itself. An unreadable tmux is not "alone"."""
    if not pane:
        return False
    wt.bind(server)
    window = (wt.tmux("display-message", "-p", "-t", pane, "#{window_id}", check=False) or "").strip()
    text = wt.tmux("list-panes", "-t", window, "-F", "#{@worker}", check=False) if window else None
    return text is not None and not text.strip()


def quiet():
    """No echo of what is typed into the pane (it is disabled for input too)."""
    try:
        import termios
        attrs = termios.tcgetattr(0)
        attrs[3] &= ~(termios.ECHO | termios.ICANON)
        termios.tcsetattr(0, termios.TCSANOW, attrs)
    except Exception:
        pass


def main(argv):
    ap = argparse.ArgumentParser(prog="board.py")
    ap.add_argument("--notes", required=True)
    ap.add_argument("--server", default="")
    ap.add_argument("--master", default="")
    ap.add_argument("--session", default="")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    if a.once:
        print("\n".join(frame(a.notes, a.server, a.master, a.session, 10 ** 4, 10 ** 4)))
        return 0
    quiet()
    resized = []
    signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))  # the layout step resizes the pane after it started: draw at once
    while True:
        del resized[:]
        if alone(a.server, os.environ.get("TMUX_PANE", "")):
            return 0
        size = shutil.get_terminal_size((80, 24))
        try:
            lines = frame(a.notes, a.server, a.master, a.session, size.columns, size.lines)
        except Exception as e:  # a board never ends on a bad frame
            lines = ["board: " + str(e)[:200]]
        draw(lines)
        end = time.time() + REFRESH_S
        while time.time() < end and not resized:
            time.sleep(0.1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
