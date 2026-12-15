#!/usr/bin/env python3
"""Master sweep, part 2: which of this focus's workers ended a turn the master has not read yet.

The app wakes a session only when NO session it started is still working, so with several
sessions running their reports queue up unread (a finished worker can sit unread for a long time). The sweep therefore asks
for them itself.

Usage: paste the JSON array from `list_sessions {"include_archived": true, "limit": 200}` on stdin
(not `linked`: a worker taken over with its focus is not linked to this session):
  python3 -I reports.py --notes N <<'EOF'
  [ ...list_sessions output... ]
  EOF
  python3 -I reports.py --notes N --seen <sessionId> [...]   mark as read without printing

Prints one line per worker that is not running and whose lastActivityAt changed since the
master last read it:  READ <tab> sessionId <tab> name <tab> title
For each: list_events (limit 3), then act (relay, route, next step). A session is recorded as
read when its line is printed. No output = nothing new. SESSIONS_QUIET is printed when, besides
that, none of the workers is running: input for `bridge-inbox.py quiet`.
State: <notes>/focus/<id>/state/reports-seen.json.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402


def read_sessions(notes):
    """Rows from stdin (also refreshes the cache), else the cache the List sessions hook keeps."""
    text = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    if not text.strip():
        rows = common.cached_sessions(notes)
        if rows is None and focus.is_cli_host():  # the plain CLI has no List sessions: `claude agents`
            rows = focus.refresh_cli_sessions(notes)
            if rows is None:
                print("NOTICE\tno session list (`claude agents` gave none)")
                return []
        if rows is None:
            raise common.BridgeError("NEED_SESSIONS: call List sessions (include_archived true, limit 200) first")
        return rows
    try:
        sessions = [s for s in json.loads(text) if s.get("sessionId")]
    except (ValueError, AttributeError, TypeError) as e:
        raise common.BridgeError(f"stdin is not the list_sessions JSON array: {e}")
    common.save_sessions(notes, sessions)
    return sessions


def unread(notes, mine, sessions):
    """READ lines for this focus's workers with new activity, and whether any of them runs.
    Marks the printed ones as read. The caller holds the focus lock."""
    workers = {w["id"]: w for w in mine["workers"]}
    path = os.path.join(notes, "focus", mine["id"], "state", "reports-seen.json")
    # A session missing from the list keeps its mark; only former workers are forgotten.
    state = {sid: stamp for sid, stamp in common.load_json(path, {}).items() if sid in workers}
    lines, running = [], False
    for s in sessions:
        sid = s["sessionId"]
        if sid not in workers or s.get("isArchived"):
            continue
        if s.get("isRunning"):
            running = True
            continue
        stamp = s.get("lastActivityAt") or ""
        if state.get(sid) != stamp:
            lines.append(f"READ\t{sid}\t{s.get('name', '') or workers[sid].get('name', '')}\t{s.get('title', '')}")
            state[sid] = stamp
    common.write_json(path, state)
    return lines, running


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--notes")
    parser.add_argument("--seen", nargs="+")
    a = parser.parse_args(argv)
    notes = common.notes_dir(a.notes)
    me = common.identity()
    sessions = [] if a.seen else read_sessions(notes)
    with common.locked(os.path.join(notes, "state", "focus.lock")):
        mine = focus.my_focus(focus.load_all(notes), me)
        focus.touch(mine, me)
        focus.save(notes, mine)
        if a.seen:
            path = os.path.join(notes, "focus", mine["id"], "state", "reports-seen.json")
            workers = {w["id"] for w in mine["workers"]}
            state = {sid: stamp for sid, stamp in common.load_json(path, {}).items() if sid in workers}
            for sid in a.seen:
                state.setdefault(sid, "seen")
            common.write_json(path, state)
            return
        lines, running = unread(notes, mine, sessions)
    if lines:
        print("\n".join(lines))
    if not lines and not running:
        print("SESSIONS_QUIET")

if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except common.BridgeError as e:
        print(f"ERROR\t{e}")
        sys.exit(2)
