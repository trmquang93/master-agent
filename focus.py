#!/usr/bin/env python3
"""Focuses: one master session's share of a project (its workers, claims, open items and state).

A focus outlives its session. Layout: <notes>/focus/<id>/{focus.json, open-items.md, briefs/, state/}.

Commands (all take --notes N; --sessions is the JSON array from
`list_sessions {"include_archived": true, "limit": 200}`, a file or `-` for stdin)
  join [--title T] [--new] [--sessions F]   at start. Prints MINE (already attached), or the focuses and
                                            ASK <ids> when unattended ones have open work (nothing is
                                            created: attach one, or repeat with --new), or CREATED <id>.
                                            In the plain CLI a focus held by another cli_ session counts
                                            too (it is never provably dead): after a restart the old
                                            focus is asked about, not left behind
  list [--sessions F]                       FOCUS id status title items= workers= heartbeat=
                                            status: live | closed | released | unseen
  attach ID [--force] [--sessions F]        take over a focus; prunes archived workers (PRUNED), prints
                                            its WORKER lines. A CLI focus held by another cli_ session
                                            within the heartbeat window needs --force (the user's word)
  prune [--sessions F]                      archived workers -> past_work (PRUNED sid name); past_work
                                            older than 14 days is forgotten. A `cli_` worker (worker.py)
                                            that ended and did nothing for 7 days goes there too (no
                                            session list shows it archived); join and sweep.py do the
                                            same, so a stale one never keeps a focus in the ASK list.
                                            In the plain CLI no session list is needed
  --sessions defaults to the cache the List sessions hook keeps (<notes>/state/sessions.json, fresh for
  10 minutes; in the plain CLI 1 minute, then `claude agents` is read again); a given list also refreshes that cache
  own --worker SID [--name N] [--worktree P] [--branch B] [--repo P] [--pr N]... [--docs-pr N]... [--remove]
                                            --repo: absolute path of the repo the worker works in, for a worker
                                            with no worktree (or a worktree the sweep cannot place); the sweep
                                            monitors the PRs of every repo its workers work in (the repo of
                                            a worktree is found by itself and remembered in the record as
                                            repo + repo_auto, so it survives the worktree's removal), not only
                                            the notes repo
                                            a removed worker's PRs stay with the focus (past_work); a
                                            planning worker whose plan is not approved or dropped (plan.py)
                                            is refused
  move --worker SID --to ID                 hand a worker and its claims to another focus
  claim --name N --path P [--path P]...     before starting a writer: record what it will edit (N is the
                                            session name). OVERLAP focus holder their-path your-path,
                                            then USE_WORKTREE: warns, never blocks
  release --name N | --worker SID           the claim is over (PR merged, worker archived, start failed)
  heartbeat                                 refresh; prints TAKEN_OVER when another session has the focus
  duty                                      DUTY <id> mine=yes|no | NO_DUTY: the longest-attached live
                                            focus, which handles what no focus owns

Refusals print `ERROR <reason>` and exit 2.
"""
import argparse
import glob
import json
import os
import re
import shutil
import sys
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402

LEGACY_STATE = ("sweep-state.json", "reports-seen.json", "pending-starts.json", "agent-ledger.json",
                "away-state.json", "inbox.jsonl", "inbox.offset", "quiet-count")
FOCUS_ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def out(*fields):
    print("\t".join(str(f) for f in fields))


# -- records ----------------------------------------------------------------
def record_path(notes, fid):
    if not FOCUS_ID.fullmatch(fid):
        raise common.BridgeError(f"not a focus id: {fid}")
    return os.path.join(notes, "focus", fid, "focus.json")


def load_all(notes):
    records = {}
    for path in sorted(glob.glob(os.path.join(glob.escape(notes), "focus", "*", "focus.json"))):
        record = common.load_json(path, None)
        records[record["id"]] = record
    return records


def save(notes, record):
    common.write_json(record_path(notes, record["id"]), record)


def make_folders(notes, fid):
    for sub in ("briefs", "state"):
        os.makedirs(os.path.join(notes, "focus", fid, sub), exist_ok=True)


def new_session(me):
    stamp = common.now_iso()
    return {**me, "attached": stamp, "heartbeat": stamp}


def held_by(records, host):
    return next((r for r in records.values() if r["session"] and r["session"]["host"] == host), None)


def taken_from(records, host):
    return [r for r in records.values() if any(p["host"] == host for p in r["past_sessions"])]


def release(record):
    if record["session"]:
        record["past_sessions"] = [p for p in record["past_sessions"] if p["host"] != record["session"]["host"]]
        record["past_sessions"].append(record["session"])
        record["session"] = None


def touch(record, me):
    record["session"].update(cli=me["cli"], app=me["app"], heartbeat=common.now_iso())


def raw_id(worker):
    """A CLI worker's bare session id: its hook host is `cli_<id>`, older records hold `<id>`."""
    return worker[4:] if worker.startswith("cli_") else worker


def owner_of(records, worker):
    return next((r for r in records.values() if any(w["id"] == worker for w in r["workers"])), None)


# -- status -----------------------------------------------------------------
AGENTS_TIMEOUT_S = 8


def is_cli_host():
    return common.host_id().startswith("cli_")


def claude_sessions(timeout=AGENTS_TIMEOUT_S):
    """The plain CLI has no List sessions: `claude agents --json --all` lists its live sessions. Rows in the
    list_sessions shape, or None on any failure (no claude, timeout, bad JSON): the caller goes on without."""
    import datetime
    import shlex
    import shutil
    import subprocess
    cmd = shlex.split(os.environ.get("BRIDGE_CLAUDE") or "claude")
    if len(cmd) == 1 and "/" not in cmd[0]:
        cmd = [shutil.which(cmd[0]) or cmd[0]]
    try:
        r = subprocess.run(cmd + ["agents", "--json", "--all"], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        data = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    rows = []
    for a in data:
        if not isinstance(a, dict) or not a.get("sessionId"):
            continue
        row = {"sessionId": a["sessionId"], "name": a.get("name") or "", "title": a.get("name") or "",
               "cwd": a.get("cwd") or "", "isArchived": False, "isRunning": a.get("status") == "busy"}
        stamp = a.get("startedAt") / 1000 if isinstance(a.get("startedAt"), (int, float)) else None
        try:  # the transcript grows with every turn, startedAt never changes: READ fires once per turn
            stamp = os.path.getmtime(common.find_transcript(a["sessionId"]))
        except (OSError, TypeError):
            pass
        if stamp is not None:
            row["lastActivityAt"] = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).isoformat()
        # A CLI worker is owned (and its hook reports) as cli_<id>: key the row that way too; the bare id stays.
        rows += [row, {**row, "sessionId": "cli_" + a["sessionId"]}]
    return rows


def refresh_cli_sessions(notes):
    """claude_sessions() into the sessions cache; the rows, or None when `claude agents` gave none."""
    rows = claude_sessions()
    if rows is not None:
        common.save_sessions(notes, rows)
    return rows


CLI_FRESH_S = 60  # `claude agents` is cheap; busy -> idle must show within a minute, not ten


def cli_sessions_cache(notes):
    """The plain CLI's session rows: the cache when under a minute old, else `claude agents` again; when that
    fails, an older cache (or None)."""
    rows = common.cached_sessions(notes, max_age=CLI_FRESH_S)
    if rows is None:
        rows = refresh_cli_sessions(notes)
    return rows if rows is not None else common.cached_sessions(notes)


def read_sessions(source, notes):
    """{sessionId: archived} from list_sessions JSON (a file or `-`), else from the fresh cache (the plain CLI:
    `claude agents` when there is none); None when none of them is there."""
    if source is None:
        rows = cli_sessions_cache(notes) if is_cli_host() else common.cached_sessions(notes)
        return None if rows is None else {s["sessionId"]: bool(s.get("isArchived")) for s in rows
                                          if isinstance(s, dict) and s.get("sessionId")}
    try:
        if source == "-":
            text = sys.stdin.read()
        else:
            with open(source) as f:
                text = f.read()
        rows = json.loads(text)
        listed = {s["sessionId"]: bool(s.get("isArchived")) for s in rows}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise common.BridgeError(f"--sessions is not the list_sessions JSON array: {e}")
    common.save_sessions(notes, rows)
    return listed


PAST_WORK_S = 14 * 24 * 3600


def retire(record, worker):
    """A worker leaves the focus; its PRs stay attributable (past_work) for a while."""
    worker["removed"] = common.now_iso()
    record.setdefault("past_work", []).append(worker)
    record["workers"] = [w for w in record["workers"] if w["id"] != worker["id"]]
    record["claims"] = [c for c in record["claims"] if c.get("worker") != worker["id"]]


def prune(record, listed):
    """Retire the workers the session list shows archived; forget old past_work. Returns the retired."""
    gone = [w for w in record["workers"] if listed.get(w["id"]) is True]
    for worker in gone:
        retire(record, worker)
    if "past_work" in record:
        for worker in record["past_work"]:
            worker.setdefault("removed", common.now_iso())  # entries from before this field
        record["past_work"] = [w for w in record["past_work"] if common.age_seconds(w["removed"]) < PAST_WORK_S]
    return gone


STALE_CLI_S = 7 * 24 * 3600


def cli_idle_seconds(notes, meta):
    """Seconds since a CLI worker last did anything: its newest file in workers/<name>/ or its transcript."""
    d = os.path.join(notes, "workers", meta.get("name", ""))
    paths = [os.path.join(d, n) for n in ("meta.json", "sent.jsonl", "out.jsonl")]
    paths += [common.find_transcript(meta.get("session_id")) or ""]
    stamps = []
    for path in paths:
        try:
            stamps.append(os.path.getmtime(path))
        except OSError:
            pass
    return (time.time() - max(stamps)) if stamps else 0


def cli_worker_ended(meta):
    """True when a CLI worker's process or pane is surely gone (stopped, dead or its pane missing). A tmux that
    cannot be asked (not installed) proves nothing: not ended."""
    if meta.get("stopped"):
        return True
    try:
        if meta.get("backend") in ("tmux", "native"):  # a pane, not a pid
            import worker_tmux
            return worker_tmux.available() and worker_tmux.state_and_busy(meta)[0] in ("dead", "gone", "stopped")
        import worker_headless
        return worker_headless.state_of(meta) in ("dead", "stopped")
    except Exception:  # a probe that fails proves nothing
        return False


def retire_stale_cli(notes, record):
    """Retire the `cli_` workers that ended and did nothing for STALE_CLI_S (7 days): no session list ever shows
    them archived, so nothing else would, and a stale one keeps its focus in join's ASK list. Returns them."""
    gone = []
    for worker in list(record["workers"]):
        name = worker.get("name") or ""
        if not worker["id"].startswith("cli_") or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", name):
            continue
        try:
            meta = common.load_json(os.path.join(notes, "workers", name, "meta.json"), None)
        except common.BridgeError:
            continue
        if meta and cli_idle_seconds(notes, meta) > STALE_CLI_S and cli_worker_ended(meta):
            retire(record, worker)
            gone.append(worker)
    return gone


def status_of(record, listed, me):
    session = record["session"]
    if not session:
        return "released"
    if session["host"] == me["host"]:
        return "live"  # list_sessions leaves out the session that calls it
    if listed is not None and session["app"] == me["app"] and session["host"] in listed:
        return "closed" if listed[session["host"]] else "live"
    return "unseen"  # no list, another app, or not in the list


def is_stale(record):
    return common.age_seconds(record["session"]["heartbeat"]) > common.HEARTBEAT_STALE_S


def unattended(record, status):
    return status in ("released", "closed") or (status == "unseen" and is_stale(record))


def cli_rival(record, me):
    """A CLI master's view of a focus another CLI session holds: the CLI has no session list, so that
    session is never provably dead (it may be a second master in the same project). Never taken silently."""
    session = record["session"]
    return bool(session) and me["host"].startswith("cli_") and session["host"].startswith("cli_") \
        and session["host"] != me["host"]


def open_items(notes, fid):
    """Open entries of a focus: the items of items.py plus the rows of the hand-written legacy file;
    without items.json, the rows of a hand-written open-items.md."""
    base = os.path.join(notes, "focus", fid)
    items = common.load_json(os.path.join(base, "items.json"), None)
    if items is None:
        path = os.path.join(base, "open-items.md")
        try:
            with open(path, encoding="utf-8") as f:
                generated = "<!-- generated by items.py" in f.read()
        except FileNotFoundError:
            return 0
        if not generated:  # hand-written
            return count_rows(path)
        items = {}  # rendered with no items.json yet: its worker rows are not open items
    return len(items.get("items", [])) + count_rows(os.path.join(base, "open-items.legacy.md"))


def count_rows(path):
    """Table rows (without headers) and unticked tasks of a markdown file."""
    try:
        with open(path) as f:
            lines = [line.strip() for line in f]
    except FileNotFoundError:
        return 0
    count, in_body = 0, False
    for line in lines:
        if line.startswith("|"):
            if re.fullmatch(r"\|[\s:|-]+\|?", line) and "-" in line:
                in_body = True
            elif in_body and line.strip("| "):
                count += 1
        else:
            in_body = False
            if line.startswith("- [ ]"):
                count += 1
    return count


def describe(notes, record, status):
    beat = record["session"]["heartbeat"] if record["session"] else None
    ago = f"{int(common.age_seconds(beat) // 60)}m" if beat else "-"
    out("FOCUS", record["id"], status, record["title"], f"items={open_items(notes, record['id'])}",
        f"workers={len(record['workers'])}", f"heartbeat={ago}")


def duty_focus(records):
    """Who handles what nobody owns: the longest-attached session that is live and still watching."""
    live = [r for r in records.values() if r["session"] and not is_stale(r) and not r["session"].get("off")]
    return min(live, key=lambda r: (r["session"]["attached"], r["id"]))["id"] if live else None


# -- migration ----------------------------------------------------------------
def migrate(notes):
    """Move a single-bridge notes folder into focus `main`, after backing it up. Runs once."""
    legacy = [p for p in ["open-items.md"] + [os.path.join("state", n) for n in LEGACY_STATE]
              if os.path.isfile(os.path.join(notes, p))]
    if not legacy:
        return
    if os.path.isfile(record_path(notes, "main")):
        out("LEGACY_FILES", "written after the migration (is an old bridge still running?)", ", ".join(legacy))
        return
    here = os.path.realpath(notes)
    for entry in common.load_json(common.registry_path(), {}).get("bridges", []):
        if not entry.get("focus") and os.path.realpath(entry.get("notes", "")) == here:
            raise common.BridgeError("LEGACY_BRIDGE still registered for these notes: stop it and unregister first")

    stamp = common.now().strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(notes, "archive", f"pre-focus-{stamp}")
    main = os.path.join(notes, "focus", "main")
    make_folders(notes, "main")
    for path in legacy:
        for target in (backup, main):
            os.makedirs(os.path.dirname(os.path.join(target, path)), exist_ok=True)
            shutil.copy2(os.path.join(notes, path), os.path.join(target, path))
    # The sessions the old bridge was reading reports from are its workers.
    seen = common.load_json(os.path.join(notes, "state", "reports-seen.json"), {})
    workers = [{"id": sid, "name": "", "worktree": "", "branch": "", "prs": [], "app": None} for sid in seen]
    # The originals are removed last, so an interrupted run loses nothing.
    save(notes, {"id": "main", "title": "Previous bridge", "session": None, "past_sessions": [],
                 "workers": workers, "claims": []})
    for path in legacy:
        os.remove(os.path.join(notes, path))
    out("MIGRATED", "main", f"{len(legacy)} file(s), backup in {backup}")


# -- commands ----------------------------------------------------------------
def cmd_join(a, notes, me):
    listed = read_sessions(a.sessions, notes)
    common.ensure_config(notes)
    migrate(notes)
    records = load_all(notes)
    mine = held_by(records, me["host"])
    if mine:
        touch(mine, me)
        save(notes, mine)
        common.set_master(me["host"], notes)
        out("MINE", mine["id"], mine["title"])
        return
    lost = taken_from(records, me["host"])
    for record in lost:
        holder = record["session"]["host"] if record["session"] else "-"
        out("TAKEN_OVER", record["id"], f"by={holder}")
    waiting = []
    for record in records.values():
        if retire_stale_cli(notes, record):
            save(notes, record)
        status = status_of(record, listed, me)
        describe(notes, record, status)
        if (unattended(record, status) or cli_rival(record, me)) and (record["workers"] or open_items(notes, record["id"])):
            waiting.append(record["id"])
    if (waiting or lost) and not a.new:
        out("ASK", ",".join(waiting) or "-", "attach one, or join again with --new --title")
        return
    if not a.title:
        out("NEW_NEEDS_TITLE")
        return
    create(notes, records, me, a.title)


def create(notes, records, me, title):
    ascii_title = unicodedata.normalize("NFKD", title.replace("đ", "d").replace("Đ", "D"))
    ascii_title = ascii_title.encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title)[:24].strip("-") or "focus"
    tail = re.sub(r"[^a-z0-9]", "", re.sub(r"^(local|cli)_", "", me["host"].lower())) or "0000"
    size = 4
    fid = f"{slug}-{tail[:size]}"
    while fid in records:
        size += 1
        fid = f"{slug}-{tail[:size]}" if size <= len(tail) else f"{slug}-{tail}-{size}"
    make_folders(notes, fid)
    with open(os.path.join(notes, "focus", fid, "open-items.md"), "a") as f:
        f.write(f"# Open items: {title}\n")
    save(notes, {"id": fid, "title": title, "session": new_session(me), "past_sessions": [],
                 "workers": [], "claims": []})
    common.set_master(me["host"], notes)
    out("CREATED", fid, title)


def cmd_list(a, notes, me):
    listed = read_sessions(a.sessions, notes)
    for record in load_all(notes).values():
        describe(notes, record, status_of(record, listed, me))


def cmd_attach(a, notes, me):
    listed = read_sessions(a.sessions, notes)
    record_path(notes, a.id)  # validates the id
    records = load_all(notes)
    target = records.get(a.id)
    if not target:
        raise common.BridgeError(f"no such focus: {a.id}")
    if not (target["session"] and target["session"]["host"] == me["host"]):
        status = status_of(target, listed, me)
        if not a.force and cli_rival(target, me) and not unattended(target, status):
            raise common.BridgeError(f"{a.id} is held by another CLI session ({target['session']['host']}), which may still "
                                     "be running; attaching it needs the user's go-ahead: --force")
        if not a.force and not unattended(target, status):
            raise common.BridgeError(f"{a.id} is {status} (session {target['session']['host']}); "
                                     "--force only if the user says to take it over")
        for record in records.values():  # one session holds one focus
            if record is not target and record["session"] and record["session"]["host"] == me["host"]:
                release(record)
                save(notes, record)
        release(target)
        target["past_sessions"] = [p for p in target["past_sessions"] if p["host"] != me["host"]]
        target["session"] = new_session(me)
    else:
        touch(target, me)
    gone = prune(target, listed) if listed is not None else []
    save(notes, target)
    common.set_master(me["host"], notes)
    out("ATTACHED", target["id"], target["title"])
    for w in gone:
        out("PRUNED", w["id"], w["name"])
    if any(w["app"] not in (None, me["app"]) for w in target["workers"]):
        out("OTHER_APP", "workers of another app cannot be read or messaged: start a new worker from the branch")
    for w in target["workers"]:
        out("WORKER", w["id"], w["name"], w["branch"], f"app={w['app'] or 'unknown'}",
            f"prs={','.join(map(str, w['prs']))}", w["worktree"])


def my_focus(records, me):
    mine = held_by(records, me["host"])
    if mine:
        return mine
    lost = taken_from(records, me["host"])
    if lost:
        common.drop_master(me["host"])
        raise common.BridgeError(f"TAKEN_OVER: {lost[0]['id']} belongs to another session now")
    raise common.BridgeError("NOT_ATTACHED: run join first")


# -- claims -----------------------------------------------------------------
def claim_path(raw, repo):
    """A repo-relative folder or file; a wildcard cuts the path at the folder before it."""
    path = raw.strip()
    if not path:
        raise common.BridgeError("empty --path")
    if os.path.isabs(path):
        relative = os.path.relpath(os.path.realpath(path), os.path.realpath(repo))
        if relative != ".." and not relative.startswith("../"):
            path = relative
    kept = []
    for part in os.path.normpath(path).split("/"):
        if "*" in part or "?" in part:
            break
        if part not in ("", "."):
            kept.append(part)
    joined = "/".join(kept)
    return ("/" + joined if os.path.isabs(path) else joined) or "."


def overlaps(one, other):
    one, other = one.casefold(), other.casefold()  # the Mac's file system ignores case
    return "." in (one, other) or one == other or one.startswith(other + "/") or other.startswith(one + "/")


def cmd_claim(a, notes, me):
    records = load_all(notes)
    mine = my_focus(records, me)
    repo = common.ensure_config(notes)["repo"]
    wanted = list(dict.fromkeys(claim_path(p, repo) for p in a.path))
    claim = next((c for c in mine["claims"] if c["name"] == a.name), None)
    found = [(r["id"], c["name"] or c["worker"], theirs, ours)
             for r in records.values() for c in r["claims"] if c is not claim
             for theirs in c["paths"] for ours in wanted if overlaps(theirs, ours)]
    if not claim:
        worker = next((w["id"] for w in mine["workers"] if w["name"] == a.name), "")
        claim = {"name": a.name, "worker": worker, "paths": []}
        mine["claims"].append(claim)
    claim["paths"] = list(dict.fromkeys(claim["paths"] + wanted))
    touch(mine, me)
    save(notes, mine)
    out("CLAIMED", a.name, ",".join(wanted))
    for line in found:
        out("OVERLAP", *line)
    if found:
        out("USE_WORKTREE", "tell the user; start it with use_worktree true and name the other worker in the brief")


def cmd_release(a, notes, me):
    mine = my_focus(load_all(notes), me)
    key, value = ("name", a.name) if a.name else ("worker", a.worker)
    kept = [c for c in mine["claims"] if c[key] != value]
    if len(kept) == len(mine["claims"]):
        raise common.BridgeError(f"no claim with {key} {value} in {mine['id']}")
    mine["claims"] = kept
    touch(mine, me)
    save(notes, mine)
    out("RELEASED", value, mine["id"])


def deliver_early_stop(notes, records, mine, worker):
    """A short worker can end its turn before its ownership is recorded. The hook then gave that
    stop to the duty focus; print the latest one, and queue it for the user unless the user is
    the duty focus (it is in that inbox already, as UNOWNED)."""
    early, queued = None, False
    for fid in records:
        try:
            with open(os.path.join(notes, "focus", fid, "state", "inbox.jsonl"), encoding="utf-8") as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "unowned" and raw_id(event.get("host") or "") == raw_id(worker) \
                    and (not early or event.get("ts", "") >= early.get("ts", "")):
                early, queued = event, fid == mine["id"]
    if early:
        if not queued:
            common.append_line(os.path.join(notes, "focus", mine["id"], "state", "inbox.jsonl"),
                               {**early, "type": "stop"})
        out("EARLIER_STOP", worker, early.get("ts", ""), early.get("text", ""))


def cmd_own(a, notes, me):
    records = load_all(notes)
    mine = my_focus(records, me)
    other = owner_of(records, a.worker)
    if other and other is not mine:
        raise common.BridgeError(f"{a.worker} is owned by focus {other['id']}; use move")
    worker = next((w for w in mine["workers"] if w["id"] == a.worker), None)
    new = not worker and not a.remove
    if a.remove:
        import plan
        problem = plan.gate_problem(notes, mine["id"], worker) if worker else None
        if problem:  # the archive hook would no longer see this worker
            raise common.BridgeError(problem)
        if worker:  # its PRs may merge or deploy after the session is archived
            retire(mine, worker)
        mine["claims"] = [c for c in mine["claims"] if c.get("worker") != a.worker]
    else:
        if not worker:
            worker = {"id": a.worker, "name": "", "worktree": "", "branch": "", "prs": [], "app": me["app"]}
            mine["workers"].append(worker)
        if a.repo is not None and not os.path.isabs(a.repo):
            raise common.BridgeError("--repo needs an absolute path")
        for key in ("name", "worktree", "branch", "repo"):
            if getattr(a, key) is not None:
                worker[key] = getattr(a, key)
        if a.repo is not None:
            worker.pop("repo_auto", None)  # said by hand: no longer a guess the sweep may update
        worker["prs"] = sorted(set(worker["prs"]) | set(a.pr or []))
        if a.docs_pr:
            worker["docs_prs"] = sorted(set(worker.get("docs_prs", [])) | set(a.docs_pr))
        for claim in mine["claims"]:  # claimed by name before the session existed
            if worker["name"] and claim["name"] == worker["name"] and not claim["worker"]:
                claim["worker"] = a.worker
    touch(mine, me)
    save(notes, mine)
    out("REMOVED" if a.remove else "OWNED", a.worker, mine["id"])
    if new:
        deliver_early_stop(notes, records, mine, a.worker)


def cmd_move(a, notes, me):
    record_path(notes, a.to)  # validates the id
    records = load_all(notes)
    source, target = owner_of(records, a.worker), records.get(a.to)
    if not source:
        raise common.BridgeError(f"no focus owns {a.worker}")
    if not target:
        raise common.BridgeError(f"no such focus: {a.to}")
    if source is not target:
        for key, field in (("workers", "id"), ("claims", "worker")):
            target[key] += [x for x in source[key] if x.get(field) == a.worker]
            source[key] = [x for x in source[key] if x.get(field) != a.worker]
        save(notes, target)  # first, so an interrupted move never leaves the worker unowned
        save(notes, source)
    out("MOVED", a.worker, source["id"], target["id"])


def cmd_prune(a, notes, me):
    listed = read_sessions(a.sessions, notes)
    if listed is None:
        if not me["host"].startswith("cli_"):
            raise common.BridgeError("NEED_SESSIONS: call List sessions (include_archived true, limit 200) first")
        out("NOTICE", "no session list (`claude agents` gave none): only the CLI workers were checked")
    mine = my_focus(load_all(notes), me)
    gone = prune(mine, listed or {}) + retire_stale_cli(notes, mine)
    touch(mine, me)
    save(notes, mine)
    for w in gone:
        out("PRUNED", w["id"], w["name"])


def cmd_heartbeat(a, notes, me):
    records = load_all(notes)
    mine = held_by(records, me["host"])
    if mine:
        touch(mine, me)
        save(notes, mine)
        out("HEARTBEAT", mine["id"])
        return
    for record in taken_from(records, me["host"]):
        holder = record["session"]["host"] if record["session"] else "-"
        out("TAKEN_OVER", record["id"], f"by={holder}")
        return
    out("NOT_ATTACHED")


def cmd_duty(a, notes, me):
    records = load_all(notes)
    duty = duty_focus(records)
    if not duty:
        out("NO_DUTY")
        return
    out("DUTY", duty, "mine=" + ("yes" if records[duty]["session"]["host"] == me["host"] else "no"))


def main(argv):
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--notes")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name, func):
        p = sub.add_parser(name, parents=[shared])
        p.set_defaults(func=func)
        return p

    join = command("join", cmd_join)
    join.add_argument("--title")
    join.add_argument("--new", action="store_true")
    join.add_argument("--sessions")
    command("list", cmd_list).add_argument("--sessions")
    attach = command("attach", cmd_attach)
    attach.add_argument("id")
    attach.add_argument("--force", action="store_true")
    attach.add_argument("--sessions")
    own = command("own", cmd_own)
    own.add_argument("--worker", required=True)
    for flag in ("--name", "--worktree", "--branch", "--repo"):
        own.add_argument(flag)
    own.add_argument("--pr", type=int, action="append")
    own.add_argument("--docs-pr", type=int, action="append")
    own.add_argument("--remove", action="store_true")
    move = command("move", cmd_move)
    move.add_argument("--worker", required=True)
    move.add_argument("--to", required=True)
    claim = command("claim", cmd_claim)
    claim.add_argument("--name", required=True)
    claim.add_argument("--path", required=True, action="append")
    release_group = command("release", cmd_release).add_mutually_exclusive_group(required=True)
    release_group.add_argument("--name")
    release_group.add_argument("--worker")
    command("prune", cmd_prune).add_argument("--sessions")
    command("heartbeat", cmd_heartbeat)
    command("duty", cmd_duty)

    a = parser.parse_args(argv)
    try:
        notes = common.notes_dir(a.notes, create=a.cmd == "join")
        me = common.identity()
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            a.func(a, notes, me)
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
