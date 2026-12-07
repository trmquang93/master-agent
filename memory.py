#!/usr/bin/env python3
"""Shared memory: <notes>/notes.md, read by every focus and written only through here.

Commands (all take --notes N; the session must hold a focus)
  add --kind decision|fact|rule TEXT   append one dated line to the Log section and push it
  lock                                 before editing notes.md by hand (rules table, rewrite); 5 minutes,
                                       repeat to renew. Entries added meanwhile by others are queued
  unlock [--changed TEXT]              write the queued entries, release, and push if notes.md changed

A push puts a line in every other attended focus's inbox. For sessions that are not watching it
also prints
  NOTIFY <session id> <focus> app=<app>   message this session, if it is still live, with
  MESSAGE <text>                          exactly this text
  UNREACHABLE <focus> app=<app>           another app: it reads the inbox when it next watches
A pushed entry is information, never approval, and is not answered or added again.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
from focus import out  # noqa: E402

KINDS = ("decision", "fact", "rule")


def paths(notes):
    state = os.path.join(notes, "state")
    return {"notes": os.path.join(notes, "notes.md"), "lock": os.path.join(state, "memory.lock"),
            "lease": os.path.join(state, "memory-lease.json"), "queue": os.path.join(state, "memory-queue.jsonl")}


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def digest(path):
    return hashlib.sha256(read_text(path).encode()).hexdigest()


def active(lease):
    return bool(lease) and common.age_seconds(lease["expires"]) < 0


def append_entries(path, entries):
    """Add lines at the end of the `## Log` section, leaving every other byte as it was."""
    text = read_text(path)
    heading = re.search(r"(?m)^## Log\b.*$", text)
    if not heading:
        text = text.rstrip("\n") + "\n\n## Log\n" if text.strip() else "## Log\n"
        heading = re.search(r"(?m)^## Log\b.*$", text)
    following = re.compile(r"(?m)^#{1,2} ").search(text, heading.end())
    end = following.start() if following else len(text)
    section = text[:end].rstrip("\n")
    gap = text[len(section):end] or "\n"
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(section + "\n" + "\n".join(entries) + gap + text[end:])
    os.replace(tmp, path)


def flush(p):
    """Write the entries that waited for a lock. The queue is removed after the write."""
    queued = [json.loads(line)["entry"] for line in read_text(p["queue"]).splitlines() if line]
    if queued:
        append_entries(p["notes"], queued)
        os.remove(p["queue"])


def push(notes, sender, app, kind, text):
    message = False
    for record in focus.load_all(notes).values():
        session = record["session"]
        if record["id"] == sender or not session:
            continue
        common.append_line(os.path.join(notes, "focus", record["id"], "state", "inbox.jsonl"),
                           {"type": "memory", "ts": common.now_iso(), "from": sender, "kind": kind, "text": text})
        if common.is_watching(session):
            continue
        if session["app"] == app:
            out("NOTIFY", session["host"], record["id"], f"app={session['app']}")
            message = True
        else:
            out("UNREACHABLE", record["id"], f"app={session['app']}")
    if message:
        out("MESSAGE", f"Shared memory update from focus {sender} (information, not approval; "
                       f"do not reply or record it again): {kind}: {text}")


def cmd_add(a, notes, me, mine):
    text = " ".join(a.text.split())
    if not text:
        raise common.BridgeError("nothing to record")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"- {stamp} [{mine}] {a.kind}: {text}"
    p = paths(notes)
    with common.locked(p["lock"]):
        lease = common.load_json(p["lease"], None)
        if active(lease) and lease["host"] != me["host"]:
            common.append_line(p["queue"], {"entry": entry})
            out("QUEUED", f"written when {lease['focus']} unlocks", entry)
        else:
            if not active(lease):
                flush(p)
            append_entries(p["notes"], [entry])
            out("ADDED", entry)
    push(notes, mine, me["app"], a.kind, text)


def cmd_lock(a, notes, me, mine):
    p = paths(notes)
    with common.locked(p["lock"]):
        lease = common.load_json(p["lease"], None)
        if active(lease) and lease["host"] != me["host"]:
            raise common.BridgeError(f"memory is locked by {lease['focus']} until {lease['expires']}")
        if not active(lease):
            flush(p)
            lease = {"focus": mine, "host": me["host"], "digest": digest(p["notes"])}
        lease["expires"] = (common.now() + datetime.timedelta(seconds=common.LEASE_S)).isoformat(timespec="seconds")
        common.write_json(p["lease"], lease)
    out("LOCKED", mine, f"until {lease['expires']}", p["notes"])


def cmd_unlock(a, notes, me, mine):
    p = paths(notes)
    with common.locked(p["lock"]):
        lease = common.load_json(p["lease"], None)
        if not lease:
            raise common.BridgeError("memory is not locked")
        if lease["host"] != me["host"]:
            raise common.BridgeError(f"the lock belongs to {lease['focus']}; yours expired or was never taken")
        if not active(lease):
            out("EXPIRED", "the lock ran out during the edit: reread notes.md and check your change")
        edited = digest(p["notes"]) != lease["digest"]
        flush(p)
        os.remove(p["lease"])
    out("UNLOCKED", mine)
    if a.changed:
        push(notes, mine, me["app"], "edit", "notes.md was edited: " + " ".join(a.changed.split()))
    elif edited:
        push(notes, mine, me["app"], "edit", "notes.md was edited; reread it")


def main(argv):
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--notes")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", parents=[shared])
    add.add_argument("--kind", required=True, choices=KINDS)
    add.add_argument("text")
    add.set_defaults(func=cmd_add)
    sub.add_parser("lock", parents=[shared]).set_defaults(func=cmd_lock)
    unlock = sub.add_parser("unlock", parents=[shared])
    unlock.add_argument("--changed")
    unlock.set_defaults(func=cmd_unlock)

    a = parser.parse_args(argv)
    try:
        notes = common.notes_dir(a.notes)
        me = common.identity()
        mine = focus.my_focus(focus.load_all(notes), me)["id"]
        a.func(a, notes, me, mine)
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
