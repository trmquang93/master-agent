#!/usr/bin/env python3
"""Master inbox: wake the master session that owns a worker the moment that worker ends a turn.

Why: the app continues a session only when NO session it started is still working, so turn-end
reports queue up unread. A Stop hook (every Claude Code session runs it) drops a line into the
inbox of the focus that owns the stopping session; that focus's Monitor prints it, which wakes
its master. A session that no focus owns goes to the duty focus. Master sessions are ignored.
For an owned worker it also forwards what the user typed in that worker's own chat: transcript
records with turnOrigin "human" (and question-card answers) since the last stop, read at the Stop.

Commands (the focus is the one this session holds)
  hook                        Stop hook entry (JSON on stdin). Always exits 0, prints nothing.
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
                              Between sweeps, every BRIDGE_PR_POLL_EVERY seconds (default 60, 0 = off) it runs
                              `sweep.py --fast` (the PR lane: one gh call per GitHub root) and prints the same
                              ROUTE, CONFLICT, CI_RED and MERGED lines for what changed, so a bot review or a merge
                              does not wait for the next sweep. The Stop-hook waiter does the same (bridge-hook.py).
                              MEMORY from kind text | STOPPED|UNOWNED worktree session time text
                              | USER_MSG worker session time text (what the user typed in an owned
                              worker's own chat, 300 chars, secrets redacted; before its STOPPED)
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
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
try:
    import bridge_common as common  # noqa: E402
    import focus  # noqa: E402
except Exception:
    if sys.argv[1:2] == ["hook"]:
        sys.exit(0)  # a broken install must never get in a session's way
    raise

SWEEP_EVERY_S = 600
SWEEP_TIMEOUT_S = 300
PR_POLL_EVERY_S = 60   # the PR lane (sweep.py --fast): BRIDGE_PR_POLL_EVERY overrides, 0 = off
PR_POLL_TIMEOUT_S = 40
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


def route(notes, repo, root, ids, event):
    """The one focus of this project that should see the event: (focus id, "stop"|"unowned", worker
    record or None), or (None, None, None) for a master session or a session nobody here owns."""
    records = focus.load_all(notes)
    host = event["host"]
    for record in records.values():
        masters = record["past_sessions"] + ([record["session"]] if record["session"] else [])
        if any((host and m["host"] == host) or m.get("cli") in ids for m in masters):
            return None, None, None
    owner = focus.owner_of(records, host) if host else None
    if owner:
        return owner["id"], "stop", next(w for w in owner["workers"] if w["id"] == host)
    raw = focus.raw_id(host)  # a CLI worker recorded by its bare session id (older `worker.py`, `focus.py own`)
    owner = focus.owner_of(records, raw) if raw != host else None
    if owner:
        return owner["id"], "stop", next(w for w in owner["workers"] if w["id"] == raw)
    fid = owner_by_worktree(records, event["cwd"])
    if fid:
        return fid, "stop", None
    if root == repo:
        return focus.duty_focus(records), "unowned", None
    return None, None, None


# -- what the user typed in a worker's own chat (USER_MSG) -------------------------------------
USER_MSG_CHARS = 300
USER_MSG_MAX = 5  # per worker per stop; the rest is one "+k earlier messages" line
FIRST_SCAN_BYTES = 2_000_000
SEEN_KEEP = 50
REMINDER = re.compile(r"<system-reminder>.*?(</system-reminder>|$)", re.S)
# What `! cmd` or a local command printed: kept out, only the command line is forwarded.
SHELL_OUTPUT = re.compile(r"<(bash-stdout|bash-stderr|local-command-stdout|local-command-stderr)>.*?(</\1>|$)", re.S)
SHELL_INPUT = re.compile(r"<bash-input>(.*?)(</bash-input>|$)", re.S)
COMMAND = re.compile(r"<command-name>\s*(.*?)\s*</command-name>.*?(?:<command-args>(.*?)</command-args>|$)", re.S)
SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), "[redacted]"),
    # name = value, name: value, "my password is value"; also DB_PASSWORD=, GITHUB_TOKEN=, AWS_SECRET_ACCESS_KEY=
    (re.compile(r"(?i)((?<![a-z0-9])\w*(?:pass(?:word|wd)?|pwd|token|secret|api[_-]?key|access[_-]?key|credentials?)"
                r"\w*)(\s*[:=]\s*|\s+is\s+)\S+"), r"\1\2[redacted]"),
    (re.compile(r"(?i)\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1\2[redacted]"),
    # an HTTP auth header whatever its scheme (curl -H "Authorization: Token abc"), and a flag that names a
    # secret with its value after a space (--token abc, --password abc)
    (re.compile(r"(?i)(\bauthorization\s*[:=]\s*)(?:(?:bearer|basic|token|digest)\s+)?[^\s\"']+"), r"\1[redacted]"),
    (re.compile(r"(?i)(--?[\w-]*(?:token|secret|pass(?:word|wd)?|api[_-]?key|auth)[\w-]*)(\s+)(?!-)[^\s\"']+"),
     r"\1\2[redacted]"),
    (re.compile(r"(?i)((?:\s|^)(?:-u|--user))(\s+)[^\s:]+:[^\s\"']+"), r"\1\2[redacted]"),
    (re.compile(r"(://[^:/@\s]+:)[^@\s]+@"), r"\1[redacted]@"),  # user:password@host in a URL
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[redacted]"),
    (re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"), "[redacted]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[redacted]"),
    # A long run of mixed case and digits (base64-like). '/' is left out so paths stay readable.
    (re.compile(r"(?<![A-Za-z0-9+=_-])(?=[A-Za-z0-9+=_-]*[0-9])(?=[A-Za-z0-9+=_-]*[a-z])"
                r"(?=[A-Za-z0-9+=_-]*[A-Z])[A-Za-z0-9+=_-]{32,}"), "[redacted]"),
]


def redact(text):
    """Best effort: blank out what looks like a key, token or password."""
    for pattern, repl in SECRETS:
        text = pattern.sub(repl, text)
    return text


def excerpt(text):
    text = redact(one_line(text, 4 * USER_MSG_CHARS))
    return text if len(text) <= USER_MSG_CHARS else text[:USER_MSG_CHARS - 1] + "…"


def user_text(record):
    """What the user typed into this transcript record, or None when the record is not that."""
    if not isinstance(record, dict) or record.get("type") != "user":
        return None
    if any(record.get(k) for k in ("isCompactSummary", "isVisibleInTranscriptOnly", "isMeta", "isSidechain")):
        return None
    answered = record.get("toolUseResult")
    if isinstance(answered, dict) and isinstance(answered.get("answers"), dict) and "questions" in answered:
        pairs = [f'"{q}" = "{a}"' for q, a in answered["answers"].items()]  # a question card the user answered
        return "answered: " + "; ".join(pairs) if pairs else None
    origin = record.get("turnOrigin")
    if origin is None and isinstance(record.get("origin"), dict):
        origin = record["origin"].get("kind")
    if origin != "human":  # a brief, a session's message, a notification, or a schema we do not know
        return None
    content = record.get("message", {}).get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    if not isinstance(blocks, list):
        return None
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = SHELL_OUTPUT.sub("", REMINDER.sub("", str(block.get("text", ""))))
            text = SHELL_INPUT.sub(lambda m: "! " + m.group(1).strip(), text)
            command = COMMAND.search(text)
            if command:
                text = f"{command.group(1)} {command.group(2) or ''}"
            parts.append(text.strip())
        elif block.get("type") == "image":
            parts.append("[image]")
    text = " ".join(p for p in parts if p)
    return text or None


def typed_messages(transcript, cursor):
    """New user-typed messages since the cursor: ([(key, timestamp, text)], new cursor)."""
    seen = list(cursor.get("seen", [])) if isinstance(cursor.get("seen"), list) else []
    offset = cursor.get("offset", 0) if cursor.get("transcript") == transcript else 0
    found = []
    with open(transcript, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        if not isinstance(offset, int) or offset > size:
            offset = 0  # rewritten or a different file: `seen` keeps it from sending twice
        position = offset or max(0, size - FIRST_SCAN_BYTES)
        f.seek(position)
        if position != offset:
            position += len(f.readline())  # a first scan of a long file starts mid-line
        # Line by line, so a turn with huge tool results never sits in memory at once.
        for line in iter(f.readline, b""):
            if not line.endswith(b"\n"):
                break  # a line still being written waits for the next stop
            position += len(line)
            if b'"user"' not in line or (b'"tool_result"' in line and b'"answers"' not in line):
                continue  # assistant turns, attachments, tool output (bar question cards): not worth parsing
            try:
                record = json.loads(line)
            except ValueError:
                continue
            text = user_text(record)
            key = isinstance(record, dict) and (record.get("uuid") or record.get("promptId"))
            if text and key and key not in seen:
                seen.append(key)
                found.append((key, record.get("timestamp", ""), text))
    return found, {"transcript": transcript, "offset": position, "seen": seen[-SEEN_KEEP:]}


def local_time(stamp):
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime(
            "%Y-%m-%dT%H:%M:%S%z")
    except (AttributeError, ValueError):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")


SENT_WINDOW_S = 600  # a typed message shows in the transcript within this long of the ledger entry
SENT_EARLY_S = 120  # clock slack: the transcript stamp may come a little before the ledger's
SENT_KEEP_S = 24 * 3600  # an entry nobody matched is dropped after this long
SENT_MAX = 200  # and the file keeps at most this many entries


def stamp_epoch(stamp):
    """Seconds since the epoch of an ISO stamp (a transcript's), or None."""
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def drop_echoes(notes, worker, found):
    """The messages of `found` ((key, timestamp, text)) that the user typed: those `worker.py` typed into the
    pane (workers/<name>/sent.jsonl, hash and time) are the master's own words, not the user's. Each ledger
    entry covers one message, once, and only within SENT_WINDOW_S of its time: a later `ok` the user types
    after the master sent `ok` still arrives. Entries without a time (older ledgers) match once at any time.
    The file is rewritten without the used and the expired entries, and capped at SENT_MAX."""
    name = (worker or {}).get("name") or ""
    path = os.path.join(notes, "workers", name, "sent.jsonl")
    if not found or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", name) or not os.path.exists(path):
        return found
    try:
        with common.locked(path + ".lock"):
            with open(path, encoding="utf-8") as f:
                entries = []
                for line in f:
                    try:
                        entry = json.loads(line) if line.strip().startswith("{") else None
                    except ValueError:
                        entry = None
                    if isinstance(entry, dict) and isinstance(entry.get("h"), str):
                        entries.append(entry)
            kept, now = list(entries), time.time()
            typed = []
            for key, ts, text in found:
                when, h = stamp_epoch(ts) or now, common.echo_hash(text)
                match = next((e for e in kept if e["h"] == h and (not isinstance(e.get("t"), (int, float))
                                                                  or -SENT_EARLY_S <= when - e["t"] <= SENT_WINDOW_S)), None)
                if match:
                    kept.remove(match)  # used: the master's message
                else:
                    typed.append((key, ts, text))
            kept = [e for e in kept if not isinstance(e.get("t"), (int, float)) or now - e["t"] < SENT_KEEP_S][-SENT_MAX:]
            if kept != entries:
                tmp = f"{path}.{os.getpid()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(json.dumps(e) + "\n" for e in kept)
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            return typed
    except (OSError, ValueError, AttributeError, common.BridgeError):
        return found


def user_messages(notes, fid, worker, event, transcript):
    """The user_msg inbox events of this stop and the cursor to save once they are written."""
    who = event["host"] or event["session"]
    if not transcript or not who:
        return [], None
    name = re.sub(r"[^\w.-]", "_", who) + ".json"
    path = os.path.join(notes, "state", "user-msg", name)  # not per focus: a moved worker keeps its cursor
    cursor = {}
    for candidate in (path, os.path.join(notes, "focus", fid, "state", "user-msg", name)):  # 2nd: older layout
        try:
            cursor = common.load_json(candidate, None)
        except common.BridgeError:
            cursor = None
        if cursor is not None:
            break
    found, cursor = typed_messages(transcript, cursor if isinstance(cursor, dict) else {})
    found = drop_echoes(notes, worker, found)  # `worker.py send` and the brief, typed by the tool
    name = (worker or {}).get("name") or os.path.basename(str(event["cwd"]).rstrip("/"))
    base = {"type": "user_msg", "host": event["host"], "session": event["session"], "cwd": event["cwd"],
            "name": name}
    events = [{**base, "ts": local_time(ts), "prompt_id": key, "text": excerpt(text)} for key, ts, text in found]
    if len(events) > USER_MSG_MAX:
        more = len(events) - USER_MSG_MAX
        events = [{**base, "ts": events[0]["ts"], "prompt_id": "",
                   "text": f"+{more} earlier messages: read the worker's turn"}] + events[-USER_MSG_MAX:]
    return events, (path, cursor)


def cmd_hook():
    data = json.load(sys.stdin)
    bridges = load_registry()
    if not bridges:
        return
    cwd = data.get("cwd") or os.getcwd()
    sid = data.get("session_id") or ""
    transcript = data.get("transcript_path") or ""
    ids = {sid, os.path.splitext(os.path.basename(transcript))[0]} - {""}
    text = one_line(data.get("last_assistant_message")) or (last_text(transcript) if transcript else "")
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": sid,
             "host": common.host_id(), "cwd": cwd, "text": text}
    root = repo_root(cwd)
    projects = {}
    for entry in bridges:
        try:
            if entry.get("focus"):
                projects[entry["notes"]] = os.path.realpath(entry["repo"])
            elif os.path.realpath(entry["repo"]) == root and entry.get("session") not in ids:
                common.append_line(os.path.join(entry["notes"], "state", "inbox.jsonl"), event)
        except Exception:
            pass
    for notes, repo in projects.items():
        try:  # one broken project must not silence the others
            fid, kind, worker = route(notes, repo, root, ids, event)
            if not fid:
                continue
            inbox = os.path.join(notes, "focus", fid, "state", "inbox.jsonl")
            typed, cursor = [], None
            if kind == "stop":
                try:  # what the user typed in the worker; never at the cost of the stop line
                    typed, cursor = user_messages(notes, fid, worker, event, transcript)
                except Exception:
                    typed, cursor = [], None
            for line in typed:  # before the stop line: a drain never sees the stop without them
                common.append_line(inbox, line)
            common.append_line(inbox, {"type": kind, **event})
            if cursor:
                common.write_json(*cursor)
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


def print_events(chunk):
    """Print the events; True when one of them was something the user typed (USER_MSG)."""
    stopped, typed = {}, False
    for line in chunk.splitlines():
        try:
            event = json.loads(line)
            if event.get("type") == "memory":
                out("MEMORY", event.get("from", ""), event.get("kind", ""), one_line(event.get("text"), 2000))
            elif event.get("type") == "user_msg":  # every one, in order: unlike stops, none replaces another
                typed = True
                out("USER_MSG", event.get("name", ""), event.get("host", ""), event.get("ts", ""),
                    one_line(event.get("text"), 2 * USER_MSG_CHARS))
            else:
                stopped[event.get("host") or event.get("session") or event.get("cwd")] = event
        except (ValueError, AttributeError):
            continue
    for event in stopped.values():
        out("UNOWNED" if event.get("type") == "unowned" else "STOPPED",
            os.path.basename(str(event.get("cwd", "?")).rstrip("/")), event.get("host", ""),
            event.get("ts", ""), redact(event.get("text", "")))
    return typed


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
    if print_events(chunk.decode("utf-8", "replace")):
        # The user wrote in a worker's chat: asks they left open have not gone unanswered since.
        state = os.path.dirname(os.path.abspath(inbox))  # <notes>/focus/<id>/state
        try:
            with common.locked(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(state))), "state",
                                            "focus.lock")):
                common.reset_asks(state)
        except (OSError, common.BridgeError):
            pass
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


def pr_poll_every():
    try:
        return float(os.environ.get("BRIDGE_PR_POLL_EVERY", PR_POLL_EVERY_S))
    except ValueError:
        return PR_POLL_EVERY_S


def run_pr_poll(notes):
    """The PR lane: `sweep.py --fast` prints the new bot reviews, merges, red checks and conflicts of the PRs the focus
    watches, from one gh call per GitHub root, and nothing when there is no change. Any failure is silent: the
    full sweep reports on its own schedule. Its one network use is that gh call."""
    script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "sweep.py")
    try:
        r = subprocess.run([sys.executable, "-I", script, "--notes", notes, "--fast"], capture_output=True,
                           text=True, timeout=PR_POLL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    return [l for l in r.stdout.splitlines() if l.strip()]


def cmd_watch(a, notes):
    me = common.identity()
    deadline = time.time() + a.max_minutes * 60 if a.max_minutes else None
    quiet_s = min(float(os.environ.get("BRIDGE_DEBOUNCE", "10")), DEBOUNCE_MAX_S)
    sweep_s = float(os.environ.get("BRIDGE_SWEEP_EVERY", SWEEP_EVERY_S))
    next_sweep = time.time() + sweep_s  # the master runs the first sweep by hand
    poll_s = pr_poll_every()
    next_poll = time.time() + poll_s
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
        if poll_s > 0 and time.time() >= next_poll:  # before the full sweep: what it finds is not left waiting for it
            for line in common.with_do(run_pr_poll(notes)):
                print(line, flush=True)
            next_poll = time.time() + poll_s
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
