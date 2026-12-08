#!/usr/bin/env python3
"""Master inbox: wake the master session that owns a worker the moment that worker ends a turn.

Why: the app continues a session only when NO session it started is still working, so turn-end
reports queue up unread. A Stop hook (every Claude Code session runs it) drops a line into the
inbox of the focus that owns the stopping session; that focus's Monitor prints it, which wakes
its master. A session that no focus owns goes to the duty focus. Master sessions are ignored.

Commands (the focus is the one this session holds)
  hook                        Stop hook entry (JSON on stdin). Always exits 0, prints nothing.
                              (StopFailure with matcher rate_limit|billing_error runs the same code as
                              `bridge-hook.py stop-failure`: a limit stop of an owned worker only.)
  register --notes N          Add this focus to the registry (repo from <notes>/config.json).
  unregister --notes N        This focus stops watching and gives up the duty.
  unregister --notes N --legacy
                              Remove the entry a single-bridge setup left for these notes.
  list                        Show the registry.
  watch --notes N [--once] [--max-minutes M]
                              For Monitor (harness without the Stop waiter hook): print every memory change and one line per session
                              that stopped (debounced), forever. Also this session's heartbeat,
                              and the sweep: every BRIDGE_SWEEP_EVERY seconds (default 600, 0 = off)
                              it runs sweep.py itself and prints what the sweep printed, nothing when
                              there is no change, so a quiet project costs the master no turn.
                              MEMORY from kind text | STOPPED|UNOWNED worktree session time text
                              | PAUSED worktree session reset-or-? text (a usage-limit stop; also adds a
                              wait item due at the reset, else in 15 minutes)
                              | the sweep's ACTION lines, SESSIONS, QUIET (only with SESSIONS)
                              Ends with ERROR TAKEN_OVER when another session takes the focus.
  quiet yes|no --notes N      Sweep bookkeeping. `yes` when the sweep printed QUIET and reports.py
                              printed SESSIONS_QUIET, else `no`. Prints STOP_WATCH on the second
                              `yes` in a row: stop the Monitor (it ends the sweep), unregister.

Files: registry ~/.claude/session-bridge/bridges.json; inbox <notes>/focus/<id>/state/inbox.jsonl.
Entries without a focus (single-bridge setups) are still served into <notes>/state/inbox.jsonl.
Env: BRIDGE_REGISTRY, BRIDGE_DEBOUNCE (quiet seconds before the watch prints, default 10).
Hook in ~/.claude/settings.json:
  "Stop": [{"hooks": [{"type": "command",
    "command": "python3 -I ~/.claude/skills/master-agent/bridge-inbox.py hook"}]}]
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
try:
    import bridge_common as common  # noqa: E402
    import focus  # noqa: E402
    import items  # noqa: E402
except Exception:
    if sys.argv[1:2] == ["hook"]:
        sys.exit(0)  # a broken install must never get in a session's way
    raise

SWEEP_EVERY_S = 600
SWEEP_TIMEOUT_S = 300
STAMP_EVERY_S = 30  # must stay well under common.WATCH_STALE_S, debounce included
DEBOUNCE_MAX_S = 45
POLL_S = 2


def out(*fields):
    print("\t".join(str(f) for f in fields), flush=True)


# -- registry ----------------------------------------------------------------
def load_registry():
    return common.load_json(common.registry_path(), {}).get("bridges", [])


def edit_registry(keep, add=None):
    """Drop the entries `keep` rejects and append `add`, safe against parallel writers."""
    path = common.registry_path()
    with common.locked(path + ".lock"):
        bridges = [b for b in load_registry() if keep(b)]
        if add:
            bridges.append(add)
        common.write_json(path, {"bridges": bridges})


def same_notes(entry, notes):
    return os.path.realpath(entry.get("notes", "")) == notes


# -- hook --------------------------------------------------------------------
def repo_root(cwd):
    """Main repo root of cwd; a worktree resolves to the repo it belongs to."""
    try:
        found = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=5,
        )
        if found.returncode == 0 and found.stdout.strip():
            return os.path.realpath(os.path.dirname(found.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.realpath(cwd)


def one_line(text, limit=240):
    return " ".join(str(text or "").split())[:limit]


def last_text(transcript):
    """Last assistant text of a transcript, one line."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 400_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("type") != "assistant":
            continue
        parts = record.get("message", {}).get("content", [])
        if not isinstance(parts, str):
            parts = " ".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
        text = one_line(parts)
        if text:
            return text
    return ""


def owner_by_worktree(records, cwd):
    """The focus whose worker has cwd inside its own worktree; a shared checkout identifies nobody."""
    here = os.path.realpath(cwd)
    found = []
    for record in records.values():
        for worker in record["workers"]:
            if not worker.get("worktree"):
                continue
            tree = os.path.realpath(worker["worktree"])
            if here == tree or here.startswith(tree + os.sep):
                found.append((tree, record["id"]))
    for tree, fid in sorted(found, key=lambda x: len(x[0]), reverse=True):
        if repo_root(tree) != tree:  # a main checkout resolves to itself
            return fid
    return None


def route(notes, repo, root, ids, event, owned_only=False):
    """Drop the event into the inbox of the one focus of this project that should see it."""
    records = focus.load_all(notes)
    host = event["host"]
    for record in records.values():
        masters = record["past_sessions"] + ([record["session"]] if record["session"] else [])
        if any((host and m["host"] == host) or m.get("cli") in ids for m in masters):
            return
    owner = focus.owner_of(records, host) if host else None
    fid = owner["id"] if owner else owner_by_worktree(records, event["cwd"])
    kind = "stop"
    if not fid and root == repo and not owned_only:
        fid, kind = focus.duty_focus(records), "unowned"
    if fid:
        common.append_line(os.path.join(notes, "focus", fid, "state", "inbox.jsonl"), {"type": kind, **event})


FAILURE_SKIP_KEYS = {"session_id", "transcript_path", "cwd", "hook_event_name", "permission_mode"}


def failure_text(data):
    """The readable strings of a StopFailure payload (its fields beyond the common ones are not
    documented, so every string value counts), one line."""
    found = []

    def walk(value, depth):
        if isinstance(value, str):
            found.append(value)
        elif depth < 3 and isinstance(value, dict):
            for key, inner in value.items():
                if key not in FAILURE_SKIP_KEYS:
                    walk(inner, depth + 1)
        elif depth < 3 and isinstance(value, list):
            for inner in value:
                walk(inner, depth + 1)

    walk(data, 0)
    return one_line(" ".join(found)) or "usage limit (StopFailure hook, no text)"


def cmd_hook(failure=False):
    """Stop hook; with failure=True the StopFailure hook (matcher rate_limit|billing_error): the same
    inbox line for a worker of a registered master, marked as a limit stop, and nothing for anyone else."""
    data = json.load(sys.stdin)
    if not isinstance(data, dict) or (failure and not data.get("session_id")):
        return
    bridges = load_registry()
    if not bridges:
        return
    cwd = data.get("cwd") or os.getcwd()
    sid = data.get("session_id") or ""
    transcript = data.get("transcript_path") or ""
    ids = {sid, os.path.splitext(os.path.basename(transcript))[0]} - {""}
    text = one_line(data.get("last_assistant_message")) or (last_text(transcript) if transcript else "")
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": sid,
             "host": os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", ""), "cwd": cwd, "text": text}
    if failure:
        event.update(text=failure_text(data), limit=True)
    root = repo_root(cwd)
    projects = {}
    for entry in bridges:
        try:
            if entry.get("focus"):
                projects[entry["notes"]] = os.path.realpath(entry["repo"])
            elif not failure and os.path.realpath(entry["repo"]) == root and entry.get("session") not in ids:
                common.append_line(os.path.join(entry["notes"], "state", "inbox.jsonl"), event)
        except Exception:
            pass
    for notes, repo in projects.items():
        try:  # one broken project must not silence the others
            route(notes, repo, root, ids, event, owned_only=failure)
        except Exception:
            pass


# -- registration --------------------------------------------------------------
def cmd_register(a, notes):
    me = common.identity()
    with common.locked(os.path.join(notes, "state", "focus.lock")):
        mine = focus.my_focus(focus.load_all(notes), me)
        repo = repo_root(common.ensure_config(notes)["repo"])
        focus.touch(mine, me)
        mine["session"].pop("off", None)
        focus.save(notes, mine)
    entry = {"repo": repo, "notes": notes, "focus": mine["id"], "session": me["host"],
             "registered": common.now_iso()}
    edit_registry(lambda b: not (same_notes(b, notes) and b.get("focus") == mine["id"]), entry)
    out("REGISTERED", f"focus={mine['id']}", f"repo={repo}", f"notes={notes}")


def cmd_unregister(a, notes):
    if a.legacy:
        edit_registry(lambda b: not (same_notes(b, notes) and not b.get("focus")))
        out("UNREGISTERED", "legacy", notes)
        return
    me = common.identity()
    with common.locked(os.path.join(notes, "state", "focus.lock")):
        mine = focus.held_by(focus.load_all(notes), me["host"])
        if mine:
            mine["session"]["off"] = True
            mine["session"].pop("watch", None)
            focus.save(notes, mine)
    if mine:
        edit_registry(lambda b: not (same_notes(b, notes) and b.get("focus") == mine["id"]))
    else:  # taken over: only what this session itself registered
        edit_registry(lambda b: not (same_notes(b, notes) and b.get("session") == me["host"]))
    out("UNREGISTERED", mine["id"] if mine else "-", notes)


# -- watch ---------------------------------------------------------------------
def stamp_watch(notes, me):
    """Heartbeat of the armed watch; raises when this session no longer holds a focus."""
    with common.locked(os.path.join(notes, "state", "focus.lock")):
        mine = focus.my_focus(focus.load_all(notes), me)
        focus.touch(mine, me)
        mine["session"]["watch"] = common.now_iso()
        mine["session"]["watcher"] = "monitor"
        mine["session"].pop("off", None)
        focus.save(notes, mine)
    return mine["id"]


def size_of(path):
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def read_offset(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0  # nothing read yet: events from before the first watch count


def stopped_at(event):
    """The moment the worker stopped, from the event's own stamp (now when it has none)."""
    try:
        return datetime.datetime.strptime(event.get("ts", ""), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return datetime.datetime.now().astimezone()


def pause_due(event):
    """(due string for items.py, reset to show): the parsed reset time, else 15 minutes from now."""
    reset = common.parse_reset(event["text"], stopped_at(event))
    if reset:
        due = reset.strftime("%Y-%m-%d %H:%M")
        return due, due
    later = datetime.datetime.now() + datetime.timedelta(minutes=common.PAUSE_DEFAULT_MINUTES)
    return later.strftime("%Y-%m-%d %H:%M"), "?"


def is_limit_stop(event):
    return event.get("type") != "unowned" and bool(event.get("limit") or common.is_usage_limit(event.get("text")))


def print_events(chunk, state):
    """`state` is <notes>/focus/<id>/state, the folder of the inbox being drained. A session that
    stopped twice prints its last stop; a pause never hides an earlier normal stop, which prints first."""
    stopped = {}
    earlier = []
    for line in chunk.splitlines():
        try:
            event = json.loads(line)
            if event.get("type") == "memory":
                out("MEMORY", event.get("from", ""), event.get("kind", ""), one_line(event.get("text"), 2000))
            else:
                key = event.get("host") or event.get("session") or event.get("cwd")
                before = stopped.get(key)
                if before and is_limit_stop(event) and not is_limit_stop(before):
                    earlier.append(before)
                stopped[key] = event
        except (ValueError, AttributeError):
            continue
    for event in earlier + list(stopped.values()):
        worktree = os.path.basename(str(event.get("cwd", "?")).rstrip("/"))
        if is_limit_stop(event):
            due, shown = pause_due(event)
            fid = os.path.basename(os.path.dirname(state))
            notes = os.path.dirname(os.path.dirname(os.path.dirname(state)))
            try:
                items.record_pause(notes, fid, event.get("host") or event.get("session", ""), due)
                out("PAUSED", worktree, event.get("host", ""), shown, event["text"])
                continue
            except Exception:
                pass  # no item, no PAUSED: the master sees the plain STOPPED
        out("UNOWNED" if event.get("type") == "unowned" else "STOPPED",
            worktree, event.get("host", ""), event.get("ts", ""), event.get("text", ""))


def drain(inbox, offset_path, quiet_s):
    """Print the complete lines added since the last read, once the inbox has been quiet."""
    offset, size = read_offset(offset_path), size_of(inbox)
    if size == offset:
        return
    if size < offset:
        offset = 0
    started = time.time()
    while quiet_s > 0 and time.time() - started < DEBOUNCE_MAX_S:
        time.sleep(quiet_s)
        before, size = size, size_of(inbox)
        if size == before:
            break
    try:
        with open(inbox, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except FileNotFoundError:
        return
    chunk = chunk[:chunk.rfind(b"\n") + 1]  # a line still being written waits
    if not chunk:
        return
    print_events(chunk.decode("utf-8", "replace"), os.path.dirname(inbox))
    with open(offset_path, "w") as f:
        f.write(str(offset + len(chunk)))


def sweep_events(text):
    """The lines of a sweep worth waking the master for. QUIET alone is bookkeeping for the
    sessions check, so it is forwarded only together with SESSIONS."""
    lines = [l for l in text.splitlines() if l.strip()]
    if "SESSIONS" not in lines:
        lines = [l for l in lines if l != "QUIET"]
    return lines


def run_sweep(notes):
    """Run sweep.py as the master would; returns (lines to print, True when the focus was taken over)."""
    script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "sweep.py")
    try:
        r = subprocess.run([sys.executable, "-I", script, "--notes", notes], capture_output=True,
                           text=True, timeout=SWEEP_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"ERROR\tsweep\t{one_line(str(e))}"], False
    lines = sweep_events(r.stdout)
    if r.returncode != 0 and not any(l.startswith(("ERROR", "CD_ALERT")) for l in lines):
        lines.append(f"ERROR\tsweep\t{one_line(r.stderr or 'exit ' + str(r.returncode))}")
    return lines, any("TAKEN_OVER" in l for l in lines)


def cmd_watch(a, notes):
    me = common.identity()
    deadline = time.time() + a.max_minutes * 60 if a.max_minutes else None
    quiet_s = min(float(os.environ.get("BRIDGE_DEBOUNCE", "10")), DEBOUNCE_MAX_S)
    sweep_s = float(os.environ.get("BRIDGE_SWEEP_EVERY", SWEEP_EVERY_S))
    next_sweep = time.time() + sweep_s  # the master runs the first sweep by hand
    stamped, fid = 0.0, None
    while True:
        if time.time() - stamped >= STAMP_EVERY_S - POLL_S:
            fid, stamped = stamp_watch(notes, me), time.time()
        state = os.path.join(notes, "focus", fid, "state")
        drain(os.path.join(state, "inbox.jsonl"), os.path.join(state, "inbox.offset"), quiet_s)
        if a.once:
            return
        if deadline and time.time() >= deadline:
            out("REARM", f"the watch ends before its host's time limit: run `python3 -I {__file__} watch "
                         f"--notes {notes} --max-minutes {a.max_minutes:g}` again in the background")
            return
        if sweep_s > 0 and time.time() >= next_sweep:
            lines, taken_over = run_sweep(notes)
            for line in common.with_do(lines):
                print(line, flush=True)
            if taken_over:
                return
            next_sweep = time.time() + sweep_s
        time.sleep(POLL_S)


def cmd_quiet(a, notes):
    """Count consecutive sweeps with nothing left to do; STOP_WATCH at the second."""
    me = common.identity()
    mine = focus.my_focus(focus.load_all(notes), me)
    path = os.path.join(notes, "focus", mine["id"], "state", "quiet-count")
    count = 0
    if a.state == "yes":
        try:
            with open(path) as f:
                count = int(f.read().strip())
        except (OSError, ValueError):
            pass
        count += 1
    if count == 1:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(str(count))
        print("QUIET 1/2")
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    print("STOP_WATCH" if count else "BUSY")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hook")
    sub.add_parser("list")
    commands = {"register": cmd_register, "unregister": cmd_unregister, "watch": cmd_watch, "quiet": cmd_quiet}
    for name in commands:
        p = sub.add_parser(name)
        p.add_argument("--notes")
        if name == "unregister":
            p.add_argument("--legacy", action="store_true")
        if name == "watch":
            p.add_argument("--once", action="store_true")
            p.add_argument("--max-minutes", type=float, default=0,
                           help="exit with REARM after this long (a host that kills long jobs)")
        if name == "quiet":
            p.add_argument("state", choices=["yes", "no"])
    a = parser.parse_args()
    if a.cmd == "hook":
        try:
            cmd_hook()
        except Exception:
            pass
        sys.exit(0)
    try:
        if a.cmd == "list":
            for entry in load_registry():
                out(*(f"{k}={v}" for k, v in entry.items()))
        else:
            legacy = getattr(a, "legacy", False)  # a registry entry whose folder may be gone
            if legacy and not os.path.isabs(a.notes or ""):
                raise common.BridgeError("--legacy needs --notes <absolute path>")
            commands[a.cmd](a, os.path.realpath(a.notes) if legacy else common.notes_dir(a.notes))
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main()
