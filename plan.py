#!/usr/bin/env python3
"""Plans: which planning session's plan the owner approved, so a planning session is never archived first.

State per focus in <notes>/focus/<id>/plans.json, keyed by the plan file's absolute path:
  {"plans": {"/abs/x-plan.md": {"worker", "name", "state", "since", "relayed_at", "sha", "approved_at", "reason"}}}
States: open -> revising (the master relayed answers to the planning session) -> approved | dropped.
Entries outlive the worker record (the `Plan:` start check still finds them); approved and dropped entries
older than 60 days are pruned on write. The hooks mark a planning session from its brief's `Plan output:` line.
With no value after it the worker chooses where to write: the entry is a placeholder (key `pending:<sid>`) until
`attach` gives it the file the worker reported.

Commands (all take --notes N; TARGET = a session id, a worker name or a plan path of my focus)
  approve TARGET [--as-is "<why>"]   the owner said ok: state approved, the file's sha256 kept. Refused while the
                                     file is older than the last relayed answers (--as-is: the answers did not
                                     change the plan). PLAN_APPROVED sid name path
  approve --path FILE                a hand-written plan no worker owns: registered and approved
  attach TARGET --path FILE          the file the planning session reported (absolute, must exist): sets or moves the
                                     entry's key, keeps worker, name, state. PLAN_ATTACHED sid name path
  drop TARGET --reason "<words>"     the owner dropped it or said to archive it anyway. PLAN_DROPPED sid name path
  reopen TARGET                      the owner wants a revision after approval: back to open. PLAN_OPEN ...
  list                               PLAN state sid name path, one line per entry of my focus
  mark SID [--path P]                no hooks: what the start_session hook does for `Plan output: P` (no --path: the
                                     line has no value, the worker chooses; `attach` registers its file later)

Refusals print `ERROR <reason>` and exit 2.
"""
import argparse
import datetime
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402

PENDING = ("open", "revising")
UNREPORTED = "pending:"  # key prefix of a planning session whose plan file is not reported yet
KEEP_S = 60 * 24 * 3600


# -- state (callers hold <notes>/state/focus.lock) -------------------------------------
def plans_path(notes, fid):
    return os.path.join(notes, "focus", fid, "plans.json")


def load(notes, fid):
    data = common.load_json(plans_path(notes, fid), None) or {}
    data.setdefault("plans", {})
    return data


def save(notes, fid, data):
    data["plans"] = {p: e for p, e in data["plans"].items()
                     if e.get("state") in PENDING or common.age_seconds(e.get("since")) < KEEP_S}
    common.write_json(plans_path(notes, fid), data)


def stamp():
    """Microseconds: a rewrite in the same second as the relay must still compare right."""
    return common.now().isoformat()


def resolve(notes, raw, cwd=None):
    """Absolute, real path of a plan file; a relative one resolves against the project repo."""
    path = os.path.expanduser(raw.strip().strip("`'\""))
    if not os.path.isabs(path):
        path = os.path.join(cwd or common.ensure_config(notes)["repo"], path)
    return os.path.realpath(path)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def pending_key(sid):
    return UNREPORTED + sid


def shown(path):
    """A plan key as printed: the placeholder reads `<not reported>`."""
    return "<not reported>" if path.startswith(UNREPORTED) else path


def register(notes, fid, path, worker, name):
    """A planning session starts on `path` (a new session on a known file is a revision: open again)."""
    data = load(notes, fid)
    entry = data["plans"].get(path) or {}
    entry.update(worker=worker, name=name, state="open", since=common.now_iso(), relayed_at="",
                 approved_at="", reason="")
    entry.setdefault("sha", "")
    data["plans"][path] = entry
    save(notes, fid, data)
    return entry


def lookup(notes, path):
    """(focus id, entry) for a plan file in any focus, else (None, None)."""
    focus_dir = os.path.join(notes, "focus")
    for fid in sorted(os.listdir(focus_dir)) if os.path.isdir(focus_dir) else []:
        entry = load(notes, fid)["plans"].get(path)
        if entry:
            return fid, entry
    return None, None


def pending(notes, fid):
    return [(p, e) for p, e in load(notes, fid)["plans"].items() if e.get("state") in PENDING]


def gate_problem(notes, fid, worker):
    """Why this worker may not be archived, deleted or removed yet; None when it may."""
    path = worker.get("plan")
    entry = load(notes, fid)["plans"].get(path) if path else None
    if not entry or entry.get("state") not in PENDING:
        return None
    sid, name = worker["id"], worker.get("name") or worker["id"]
    where = f"its plan `{path}`" if path.startswith("/") else "its plan (file not reported yet: ask it, then `plan.py attach`)"
    return (f"`{name}` is a planning session and {where} is not approved yet (state `{entry['state']}`). "
            f"Keep it: relay the owner's answers to it so it rewrites the plan, show the owner the new version, "
            f"and on their ok run `plan.py approve {sid}`. Owner said to drop or archive it anyway: "
            f"`plan.py drop {sid} --reason \"<their words>\"`. Then archive.")


def relayed(notes, fid, path):
    """The master sent the planning session a message (the owner's answers): it must rewrite the plan."""
    data = load(notes, fid)
    entry = data["plans"].get(path)
    if not entry or entry.get("state") not in PENDING:
        return False
    entry.update(state="revising", relayed_at=stamp())
    save(notes, fid, data)
    return True


# -- commands -------------------------------------------------------------------
def out(*fields):
    print("\t".join(str(f) for f in fields))


def find(notes, fid, data, target):
    """The (path, entry) a target names: a session id, a worker name, or a plan path."""
    plans = data["plans"]
    if target.startswith("local_"):
        found = [(p, e) for p, e in plans.items() if e.get("worker") == target]
    else:
        found = [(p, e) for p, e in plans.items() if e.get("name") == target]
        if not found:
            path = resolve(notes, target)
            found = [(path, plans[path])] if path in plans else []
    if not found:
        raise common.BridgeError(f"no plan of focus {fid} for {target}: `plan.py list`; a hand-written plan: "
                                 f"`plan.py approve --path <file>`")
    found.sort(key=lambda pe: (pe[1].get("state") in PENDING, pe[1].get("since", "")))
    return found[-1]  # a pending one first, then the newest


def report(tag, path, entry):
    for line in common.with_do(["\t".join([tag, entry.get("worker") or "-", entry.get("name") or "-", shown(path)])]):
        print(line)


def cmd_attach(a, notes, mine):
    data = load(notes, mine["id"])
    old, entry = find(notes, mine["id"], data, a.target)
    raw = a.path.strip().strip("`'\"")
    if not os.path.isabs(os.path.expanduser(raw)):
        raise common.BridgeError(f"{a.path}: give the absolute path the planning session reported")
    path = resolve(notes, raw)
    if not os.path.isfile(path):
        raise common.BridgeError(f"no plan file at {path}: ask the planning session for the exact path it wrote")
    if entry.get("state") not in PENDING:
        raise common.BridgeError(f"the plan of {a.target} is {entry.get('state')}: `plan.py reopen {a.target}` first")
    data["plans"].pop(old)
    data["plans"][path] = entry
    save(notes, mine["id"], data)
    worker = next((w for w in mine["workers"] if w["id"] == entry.get("worker")), None)
    if worker:
        import focus
        worker["plan"] = path
        focus.save(notes, mine)
    report("PLAN_ATTACHED", path, entry)


def cmd_approve(a, notes, mine):
    data = load(notes, mine["id"])
    if a.path:
        path = resolve(notes, a.path)
        entry = data["plans"].setdefault(path, {"worker": "", "name": os.path.basename(path), "state": "open",
                                                "since": common.now_iso(), "relayed_at": "", "sha": "",
                                                "approved_at": "", "reason": ""})
    elif a.target:
        path, entry = find(notes, mine["id"], data, a.target)
    else:
        raise common.BridgeError("approve needs a target (session id, worker name, plan path) or --path <file>")
    if path.startswith(UNREPORTED):
        raise common.BridgeError(f"no plan file reported yet: ask the worker for its path, then "
                                 f"`plan.py attach {entry.get('worker') or a.target} --path <file>`")
    if not os.path.isfile(path):
        raise common.BridgeError(f"no plan file at {path}: the planning session has not written it yet")
    if entry.get("state") == "revising" and not a.as_is:
        written = datetime.datetime.fromtimestamp(os.path.getmtime(path), datetime.timezone.utc)
        if written <= datetime.datetime.fromisoformat(entry["relayed_at"]):
            raise common.BridgeError(
                f"plan not rewritten since the answers were relayed ({entry['relayed_at']}): {path}. Have the planning "
                f"session rewrite it to the final scope, show the owner, then approve. The answers did not change "
                f"the plan: --as-is \"<why>\"")
    entry.update(state="approved", sha=sha(path), approved_at=common.now_iso(), since=common.now_iso(),
                 reason=a.as_is or "")
    save(notes, mine["id"], data)
    report("PLAN_APPROVED", path, entry)


def cmd_drop(a, notes, mine):
    data = load(notes, mine["id"])
    path, entry = find(notes, mine["id"], data, a.target)
    if not a.reason.strip():
        raise common.BridgeError("--reason needs the owner's words")
    entry.update(state="dropped", reason=a.reason, since=common.now_iso())
    save(notes, mine["id"], data)
    report("PLAN_DROPPED", path, entry)


def cmd_reopen(a, notes, mine):
    data = load(notes, mine["id"])
    path, entry = find(notes, mine["id"], data, a.target)
    entry.update(state="open", since=common.now_iso(), relayed_at="", approved_at="", reason="")
    save(notes, mine["id"], data)
    report("PLAN_OPEN", path, entry)


def cmd_list(a, notes, mine):
    for path, entry in sorted(load(notes, mine["id"])["plans"].items(), key=lambda pe: pe[1].get("since", "")):
        out("PLAN", entry.get("state"), entry.get("worker") or "-", entry.get("name") or "-", shown(path))


def cmd_mark(a, notes, mine):
    import focus
    worker = next((w for w in mine["workers"] if w["id"] == a.sid), None)
    if not worker:
        raise common.BridgeError(f"{a.sid} is not a worker of {mine['id']}: `focus.py own --worker {a.sid}` first")
    path = resolve(notes, a.path) if a.path else pending_key(a.sid)
    worker["plan"] = path
    focus.save(notes, mine)
    report("PLAN_OPEN", path, register(notes, mine["id"], path, a.sid, worker.get("name", "")))


def main(argv):
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--notes")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name, func):
        p = sub.add_parser(name, parents=[shared])
        p.set_defaults(func=func)
        return p

    approve = command("approve", cmd_approve)
    approve.add_argument("target", nargs="?")
    approve.add_argument("--path")
    approve.add_argument("--as-is", metavar="WHY")
    attach = command("attach", cmd_attach)
    attach.add_argument("target")
    attach.add_argument("--path", required=True)
    drop = command("drop", cmd_drop)
    drop.add_argument("target")
    drop.add_argument("--reason", required=True)
    command("reopen", cmd_reopen).add_argument("target")
    command("list", cmd_list)
    mark = command("mark", cmd_mark)
    mark.add_argument("sid")
    mark.add_argument("--path")

    a = parser.parse_args(argv)
    import focus
    try:
        notes = common.notes_dir(a.notes)
        me = common.identity()
        with common.locked(os.path.join(notes, "state", "focus.lock")):
            a.func(a, notes, focus.my_focus(focus.load_all(notes), me))
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
