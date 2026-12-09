#!/usr/bin/env python3
"""Pending starts, unanswered asks and Away-mode agents of one focus.

A start the app refused on an automated turn waits here. The user may be away (Away mode is opt-in):
  - the user writes next             -> the bridge starts it as a SESSION (user_asked)
  - 2 sweeps pass with no user message -> Away mode: the bridge starts it as a background AGENT
    (agents die with the engine process that hosts them, so every
    agent is also recorded in a ledger and a dead one is re-dispatched from its branch)
Away mode also turns on when something needs the user and they do not act: an open items.py entry of
kind ask (a question, an approval such as a PR merge) that stays open for 2 sweeps with no user message.
Then the master stops repeating it and goes on with everything that needs no user; merges, deletes,
credentials and third-party approvals stay held. The user writing (owner) turns Away off.

Usage: pending-start.py --notes N <command> (--notes may also follow the command). State in <notes>/focus/<this session's focus>/state:
  pending-starts.json   name -> {brief, title, checks}
  agent-ledger.json     name -> {brief, branch, started, host_pid, host_started}
  away-state.json       {"on": bool, "since": iso, "asks": {item id: sweeps open}, "by_ask": bool}   Away mode flag;
                        by_ask = it was turned on by an unanswered ask (it then also turns off when no ask is open any more)

Commands:
  add <name> <brief-file> [title...]          record a refused start (checks = 0)
  tick                                        a sweep ran with no user message (counts pending starts and open asks)
  owner                                       the user wrote: pending -> SESSION, ask sweeps reset, Away off
  reset-asks                                  the user wrote in a worker's chat (USER_MSG; the watch runs it
                                              itself): ask sweeps reset, Away off if only an ask turned it on
  done <name>                                 started (session or agent): remove from pending
  agent-start <name> <branch> <brief-file>    record a running agent (also removes it from pending)
  agent-done <name>                           the agent finished or was replaced: remove from the ledger
  list                                        show all state

tick and owner print one line per item:
  WAIT        <name> checks=<n> brief=<file>               pending, keep waiting
  AGENT       <name> brief=<file>                          (tick, checks >= 2) start a background agent now, then agent-start
  SESSION     <name> brief=<file>                          (user) start_session user_asked now, then done
  RUNNING     <name> branch=<b> age=<h>h                   agent recorded and its host process is alive
  REDISPATCH  <name> branch=<b> brief=<file>               agent's host process is gone: continue from the branch
  HOLD        <id> <text>                                  (tick) an ask just reached 2 unanswered sweeps: Away is on
  HELD        <id> sweeps=<n> <text>                       an ask waiting on the user (tick: from the sweep after HOLD; owner: the list of what waited)
  AWAY        on|off                                       Away mode flag (tick prints on; the owner command prints off)
Prints "none" when there is nothing to report.
"""
import datetime
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402

AWAY_AFTER_CHECKS = 2


def open_asks(state):
    """id -> text of the open items of kind ask in this focus (items.py), the ones that wait on the user.
    An ask whose session is archived is skipped: nobody can answer it (the sweep reports it as STALE_ITEM)."""
    try:
        data = common.load_json(os.path.join(os.path.dirname(state), "items.json"), {"items": []})
    except common.BridgeError:
        return {}  # a corrupt items file must not stop pending starts or the owner reset
    notes = os.path.dirname(os.path.dirname(os.path.dirname(state)))  # <notes>/focus/<id>/state
    rows = common.cached_sessions(notes, max_age=24 * 3600) or []
    archived = {s.get("sessionId") for s in rows if s.get("isArchived")}
    return {i["id"]: i["text"] for i in data.get("items", [])
            if i.get("kind") == "ask" and i.get("session") not in archived}


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def ps_field(pid, field):
    try:
        r = subprocess.run(["ps", "-o", field + "=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        return r.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return ""


def find_host():
    """(pid, start time) of the Claude Code engine process that runs this command, or None.
    Background agents live inside that process: when it ends, they end."""
    pid = os.getpid()
    for _ in range(12):
        ppid = ps_field(pid, "ppid")
        if not ppid or ppid in ("0", "1"):
            return None
        command = ps_field(ppid, "command")
        if "claude-code/" in command and "/MacOS/claude" in command:
            return int(ppid), ps_field(ppid, "lstart")
        pid = int(ppid)
    return None


def host_alive(entry):
    if not entry.get("host_pid"):
        return True  # host unknown at start: never claim it is dead
    return ps_field(entry["host_pid"], "lstart") == entry.get("host_started")


def age_hours(entry):
    try:
        started = datetime.datetime.fromisoformat(entry["started"])
        return round((now() - started).total_seconds() / 3600, 1)
    except (KeyError, ValueError):
        return "?"


def ledger_lines(ledger):
    lines = []
    for name, e in ledger.items():
        if host_alive(e):
            lines.append(f"RUNNING    {name} branch={e['branch']} age={age_hours(e)}h")
        else:
            lines.append(f"REDISPATCH {name} branch={e['branch']} brief={e['brief']}")
    return lines


USAGE = "pending-start.py --notes <notes> <command> ...   e.g. --notes <notes> add <name> <brief-file> [title...]"
NAMED = ("add", "done", "agent-start", "agent-done")  # commands whose first argument is a name


def take_notes(argv):
    """(--notes value or None, the rest): the option may stand before or after the command."""
    rest, given, i = [], None, 0
    while i < len(argv):
        if argv[i] == "--notes" and i + 1 < len(argv):
            given, i = argv[i + 1], i + 2
        elif argv[i].startswith("--notes="):
            given, i = argv[i][len("--notes="):], i + 1
        else:
            rest.append(argv[i])
            i += 1
    return given, rest


def main(argv):
    given, argv = take_notes(argv)
    if not argv:
        sys.exit(__doc__)
    if argv[0] in NAMED and len(argv) > 1 and argv[1].startswith("-"):
        print(f"ERROR\tunknown option {argv[1]} where the name goes. Usage: {USAGE}")
        sys.exit(2)
    argv = [None, None] + argv  # keeps the command at argv[2]
    try:
        notes = common.notes_dir(given)
        me = common.identity()
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            mine = focus.my_focus(focus.load_all(notes), me)
            run(os.path.join(notes, "focus", mine["id"], "state"), argv[2], argv[3:])
    except common.BridgeError as e:
        print(f"ERROR\t{e}")
        sys.exit(2)


def run(state, cmd, args):
    pending_path = os.path.join(state, "pending-starts.json")
    ledger_path = os.path.join(state, "agent-ledger.json")
    away_path = os.path.join(state, "away-state.json")
    pending, ledger = common.load_json(pending_path, {}), common.load_json(ledger_path, {})
    away = common.load_json(away_path, {"on": False})
    save = common.write_json

    if cmd == "add" and len(args) >= 2:
        pending[args[0]] = {"brief": args[1], "title": " ".join(args[2:]), "checks": 0}
        save(pending_path, pending)
        print(f"WAIT        {args[0]} checks=0 brief={args[1]}")
    elif cmd == "tick":
        lines = []
        asks = open_asks(state)
        # sweeps each ask has been open with no user message; a closed ask drops out
        counts = {i: away.get("asks", {}).get(i, 0) + 1 for i in asks}
        held = [i for i, n in counts.items() if n >= AWAY_AFTER_CHECKS]
        away = dict(away, asks=counts)
        for name, item in pending.items():
            item["checks"] += 1
            if item["checks"] >= AWAY_AFTER_CHECKS:
                if not away.get("on"):
                    away = dict(away, on=True, since=now().isoformat(timespec="seconds"), by_ask=False)
                away["by_ask"] = False
                lines.append(f"AGENT       {name} brief={item['brief']}")
            else:
                lines.append(f"WAIT        {name} checks={item['checks']} brief={item['brief']}")
        if held and not away.get("on"):
            away = dict(away, on=True, since=now().isoformat(timespec="seconds"), by_ask=True)
        elif away.get("on") and away.get("by_ask") and not counts:
            away = {"on": False, "asks": counts}  # the asks were answered or closed: nothing waits any more
        for i in held:
            if counts[i] == AWAY_AFTER_CHECKS:
                lines.append(f"HOLD        {i} {asks[i]}")
            else:
                lines.append(f"HELD        {i} sweeps={counts[i]} {asks[i]}")
        save(pending_path, pending)
        save(away_path, away)
        lines += ledger_lines(ledger)
        if away.get("on"):
            lines.append("AWAY        on since " + away.get("since", "?"))
        print("\n".join(lines) if lines else "none")
    elif cmd == "owner":
        asks = open_asks(state)
        waited = {i: n for i, n in away.get("asks", {}).items() if i in asks and n >= AWAY_AFTER_CHECKS}
        lines = [f"SESSION     {name} brief={item['brief']}" for name, item in pending.items()]
        lines += [f"HELD        {i} sweeps={n} {asks[i]}" for i, n in waited.items()]
        lines += ledger_lines(ledger)
        save(away_path, {"on": False, "asks": {}})
        lines.append("AWAY        off")
        print("\n".join(lines))
    elif cmd == "reset-asks":
        print("AWAY        off" if common.reset_asks(state) else "none")
    elif cmd == "done" and len(args) == 1:
        if pending.pop(args[0], None) is None:
            sys.exit(f"unknown pending start: {args[0]}")
        save(pending_path, pending)
        print(f"removed {args[0]}")
    elif cmd == "agent-start" and len(args) == 3:
        name, branch, brief = args
        host = find_host()
        ledger[name] = {"brief": brief, "branch": branch, "started": now().isoformat(timespec="seconds"),
                        "host_pid": host[0] if host else None, "host_started": host[1] if host else None}
        pending.pop(name, None)
        save(ledger_path, ledger)
        save(pending_path, pending)
        print(f"RUNNING    {name} branch={branch} host={'pid ' + str(host[0]) if host else 'unknown'}")
    elif cmd == "agent-done" and len(args) == 1:
        if ledger.pop(args[0], None) is None:
            sys.exit(f"unknown agent: {args[0]}")
        save(ledger_path, ledger)
        print(f"removed {args[0]}")
    elif cmd == "list":
        print(json.dumps({"pending": pending, "agents": ledger, "away": away}, ensure_ascii=False, indent=1))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
