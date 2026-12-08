#!/usr/bin/env python3
"""Master agent entry points.

Commands (start/stop/doctor/footer take [--notes N]: default <repo of the cwd>/.claude/session-bridge-notes)
  start [--title T] [--new] [--attach ID [--force]]
                                  become (or stay) the master of a focus: join or attach, register the
                                  watch, keep the notes out of git, check the hooks, render the open items. Ends with
                                  NEXT lines. ASK / NEW_NEEDS_TITLE: answer it, then run start again
  stop                            stop being a master: watch off, hooks inert for this session, waiter ended
  doctor                          one line per moving part: OK or the fix
  footer                          the worker footer the start_session hook appends (for a harness without it)
  hooks install [--skill-dir D]   add the master hooks to the harness settings (separate entries,
                                  tagged by their script path; nothing else in the file changes;
                                  a backup is written first). Idempotent.
  hooks uninstall                 remove only the tagged entries
  hooks status                    INSTALLED | PARTIAL | NOT_INSTALLED, one line per entry

Env: BRIDGE_SETTINGS (default ~/.claude/settings.json), BRIDGE_REGISTRY (its folder holds backups).
Refusals print `ERROR <reason>` and exit 2.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))

TAG = "bridge-hook.py"
DEFAULT_SKILL_DIR = os.path.dirname(os.path.abspath(__file__))  # the path it was run by (a symlink stays one)
SESSION_TOOLS = ("mcp__ccd_session__start_session|mcp__ccd_session_mgmt__list_sessions"
                 "|mcp__ccd_session_mgmt__get_session|mcp__ccd_session_mgmt__archive_session"
                 "|SendMessage|mcp__ccd_session_mgmt__send_message")
# (event, matcher, hook argument, extra fields). Exact tool names only, never `*`.
ENTRIES = (
    ("SessionStart", "startup|resume|clear|compact", "session-start", {"timeout": 10}),
    ("UserPromptSubmit", None, "prompt", {"timeout": 5}),
    ("PreToolUse", "mcp__ccd_session__start_session|mcp__ccd_session_mgmt__archive_session"
                   "|mcp__ccd_session_mgmt__delete_session|Edit|Write|NotebookEdit|Bash", "pre-tool", {"timeout": 5}),
    ("PostToolUse", SESSION_TOOLS, "post-tool", {"timeout": 10}),
    ("Stop", None, "wait", {"asyncRewake": True, "timeout": 86400}),
)


def out(*fields):
    print("\t".join(str(f) for f in fields))


def settings_path():
    return os.environ.get("BRIDGE_SETTINGS") or os.path.expanduser("~/.claude/settings.json")


def read_settings(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}, None
    try:
        data = json.loads(text)
    except ValueError as e:
        raise common.BridgeError(f"{path} is not valid JSON ({e}); nothing written")
    if not isinstance(data, dict):
        raise common.BridgeError(f"{path} is not a JSON object; nothing written")
    return data, text


def backup_path():
    """A new file every time: two runs in the same second never overwrite the first backup."""
    stamp = common.now().strftime('%Y%m%d-%H%M%S-%f')
    for n in range(100):
        path = os.path.join(common.bridge_home(), f"settings-backup-{stamp}{f'-{n}' if n else ''}.json")
        if not os.path.exists(path):
            return path
    raise common.BridgeError("no free backup name; nothing written")


def current_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def write_settings(path, text, original):
    """Write `text` (None: remove the file) only if the file still holds `original`: a change made by the app
    or /config since it was read is never lost."""
    if original is not None:
        backup = backup_path()
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(path, backup)
        out("BACKUP", backup)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    if text is not None:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
    if current_text(path) != original:
        if text is not None:
            os.remove(tmp)
        raise common.BridgeError(f"{path} changed while it was being updated; nothing written, run it again")
    if text is None:
        os.remove(path)
    else:
        os.replace(tmp, path)


def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def install_state_path():
    return os.path.join(common.bridge_home(), "hooks-install.json")


def install_state(path):
    """What install recorded for this settings file: original text, installed text, containers it created."""
    return common.load_json(install_state_path(), {}).get(os.path.realpath(path))


def set_install_state(path, state):
    states = common.load_json(install_state_path(), {})
    if state is None:
        states.pop(os.path.realpath(path), None)
    else:
        states[os.path.realpath(path)] = state
    common.write_json(install_state_path(), states)


def is_ours(hook):
    return isinstance(hook, dict) and TAG in str(hook.get("command", ""))


def strip_ours(hooks, created=()):
    """Remove our hook entries; a group left empty by that is removed, foreign groups are untouched.
    An event list left empty is removed only when install created it (`created` holds `hooks.<event>`)."""
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            inner = group.get("hooks", []) if isinstance(group, dict) else []
            if inner and all(is_ours(h) for h in inner):
                continue
            if any(is_ours(h) for h in inner):
                group["hooks"] = [h for h in inner if not is_ours(h)]
            kept.append(group)
        if kept or f"hooks.{event}" not in created:
            hooks[event] = kept
        else:
            del hooks[event]


def hook_script(skill_dir):
    return os.path.join(os.path.expanduser(skill_dir), TAG)


def wanted(skill_dir):
    """A missing or moved skill folder must never block a session: the command exits 0 without the script."""
    script = shlex.quote(hook_script(skill_dir))
    command = f"test -f {script} || exit 0; python3 -I {script}"
    groups = []
    for event, matcher, arg, extra in ENTRIES:
        group = {"matcher": matcher} if matcher else {}
        group["hooks"] = [{"type": "command", "command": f"{command} {arg}", **extra}]
        groups.append((event, group))
    return groups


def has_ours(data):
    hooks = data.get("hooks")
    return isinstance(hooks, dict) and any(is_ours(h) for groups in hooks.values() if isinstance(groups, list)
                                           for g in groups if isinstance(g, dict) for h in g.get("hooks", []))


def cmd_install(a):
    if not os.path.isfile(hook_script(a.skill_dir)):
        raise common.BridgeError(f"no {TAG} in {a.skill_dir}: pass --skill-dir <the master-agent skill folder>")
    path = settings_path()
    data, original = read_settings(path)
    state = install_state(path)
    if state and original == state["installed"]:
        state = dict(state)  # a reinstall over our own install keeps the pre-install text
    elif has_ours(data):
        state = {"original": None, "created": (state or {}).get("created", [])}  # edited since: no exact restore
    else:
        hooks = data.get("hooks")
        created = ([] if isinstance(hooks, dict) else ["hooks"]) + [
            f"hooks.{event}" for event, *_ in ENTRIES if not isinstance(hooks, dict) or event not in hooks]
        state = {"original": original, "missing": original is None, "created": created}
    hooks = data.setdefault("hooks", {})
    strip_ours(hooks, state["created"])
    for event, group in wanted(a.skill_dir):
        hooks.setdefault(event, []).append(group)
    text = dump(data)
    if original is not None and text == original:
        out("INSTALLED", "unchanged", path)
        return
    write_settings(path, text, original)
    state["installed"] = text
    set_install_state(path, state)
    out("INSTALLED", path)


def cmd_uninstall(a):
    path = settings_path()
    data, original = read_settings(path)
    state = install_state(path)
    if not has_ours(data):
        out("NOT_INSTALLED", path)
        return
    if state and original == state["installed"] and (state["original"] is not None or state.get("missing")):
        write_settings(path, state["original"], original)  # nothing else changed: the exact pre-install file
    else:
        created = (state or {}).get("created", [])
        strip_ours(data["hooks"], created)
        if not data["hooks"] and "hooks" in created:
            del data["hooks"]
        write_settings(path, dump(data), original)
    set_install_state(path, None)
    out("UNINSTALLED", path)


def installed_args(data):
    """(event, matcher, hook argument) of our entries: an install from an older version has other matchers."""
    found = set()
    for event, groups in (data.get("hooks") or {}).items():
        for group in groups if isinstance(groups, list) else []:
            for hook in group.get("hooks", []) if isinstance(group, dict) else []:
                if is_ours(hook):
                    found.add((event, group.get("matcher") or "", str(hook["command"]).rsplit(" ", 1)[-1]))
    return found


def needed():
    return {(event, matcher or "", arg) for event, matcher, arg, _ in ENTRIES}


def cmd_status(a):
    data, _ = read_settings(settings_path())
    found = installed_args(data)
    need = needed()
    state = "INSTALLED" if need <= found else "PARTIAL" if found else "NOT_INSTALLED"
    out(state, settings_path())
    present = {(event, arg) for event, _, arg in found}
    for event, matcher, arg in sorted(need):
        ok = "yes" if (event, matcher, arg) in found else "stale (run hooks install)" if (event, arg) in present else "no"
        out("HOOK", event, arg, ok)


# -- master life cycle ----------------------------------------------------------
def script(name, *args):
    """Run a sibling script as the skill does; (exit code, output lines)."""
    r = subprocess.run([sys.executable, "-I", os.path.join(HERE, name), *args], capture_output=True, text=True)
    return r.returncode, [line for line in (r.stdout + r.stderr).splitlines() if line]


def notes_repo(notes):
    return common.load_json(os.path.join(notes, "config.json"), {}).get("repo") or os.path.dirname(
        os.path.dirname(notes))


def notes_ignored(notes):
    repo = notes_repo(notes)
    if not os.path.exists(os.path.join(repo, ".git")):
        return True  # no git here: nothing tracks the notes
    r = subprocess.run(["git", "-C", repo, "check-ignore", "-q", notes], capture_output=True)
    return r.returncode == 0


def exclude(notes):
    """Keep the notes out of git with the clone's own exclude file (untracked, nothing to commit)."""
    repo = common.ensure_config(notes)["repo"]
    found = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"], capture_output=True, text=True)
    if found.returncode or not found.stdout.strip():
        return None
    path = os.path.join(repo, found.stdout.strip(), "info", "exclude")
    entry = "/" + os.path.relpath(os.path.realpath(notes), os.path.realpath(repo)) + "/"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"\n# master-agent notes\n{entry}\n")
    return f"{entry} added to {path}"


def held(notes):
    return focus.held_by(focus.load_all(notes), common.identity()["host"])


def cmd_start(a):
    notes = common.notes_dir(a.notes, create=not a.attach)
    base = ["--notes", notes]
    if a.attach:
        code, lines = script("focus.py", "attach", a.attach, *base, *(["--force"] if a.force else []))
    else:
        code, lines = script("focus.py", "join", *base, *(["--title", a.title] if a.title else []),
                             *(["--new"] if a.new else []))
    for line in lines:
        print(line)
    if code or not any(line.split("\t")[0] in ("MINE", "CREATED", "ATTACHED") for line in lines):
        return code or 0  # ASK / NEW_NEEDS_TITLE / ERROR: the master answers, then runs start again
    for name, args in (("bridge-inbox.py", ["register", *base]), ("items.py", ["render", *base])):
        code, lines = script(name, *args)
        for line in lines if code or name != "items.py" else []:
            print(line)
        if code:
            return code
    if not notes_ignored(notes):
        done = exclude(notes)
        out("EXCLUDED", done) if done else out("EXCLUDE_SKIPPED", "not a git repository: nothing to exclude")
    elif not os.path.exists(os.path.join(notes_repo(notes), ".git")):
        out("EXCLUDE_SKIPPED", "no .git in the project: nothing to exclude")
    if not hooks_complete():
        out("HOOKS_MISSING", f"run `python3 -I {DEFAULT_SKILL_DIR}/bridge.py hooks install` (the user's go-ahead "
                             f"first; --skill-dir <folder> when the hooks should run the skill from another path)")
    mine = held(notes)
    out("NEXT", f"read {notes}/notes.md (top) and {notes}/focus/{mine['id']}/open-items.md")
    out("NEXT", f"python3 -I {HERE}/sweep.py --notes {notes} --all   (once, after a restart)")
    return 0


def waiter_pid(notes, fid):
    try:
        with open(os.path.join(notes, "focus", fid, "state", "waiter.pid")) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def waiter_alive(pid):
    if not pid:
        return False
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return "bridge-hook.py" in r.stdout


def cmd_stop(a):
    notes = common.notes_dir(a.notes)
    mine = held(notes)
    code, lines = script("bridge-inbox.py", "unregister", "--notes", notes)
    for line in lines:
        print(line)
    common.drop_master(common.identity()["host"])
    if mine:
        pid = waiter_pid(notes, mine["id"])
        if waiter_alive(pid):
            os.kill(pid, signal.SIGTERM)
            out("WAITER_STOPPED", pid)
    out("STOPPED", "the hooks ignore this session now; `bridge.py start` makes it a master again")
    return code


def hooks_complete():
    try:
        data, _ = read_settings(settings_path())
    except common.BridgeError:
        return False
    return needed() <= installed_args(data)


def guard_bash_ok(patterns):
    if patterns is None:
        return True
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        return False
    try:
        for p in patterns:
            re.compile(p)
    except re.error:
        return False
    return True


def cmd_doctor(a):
    notes = common.notes_dir(a.notes)
    host = common.identity()["host"]
    checks = []
    checks.append(("hooks", hooks_complete(), f"python3 -I {HERE}/bridge.py hooks install"))
    off = os.environ.get("BRIDGE_HOOKS") == "off" or os.path.exists(os.path.join(common.bridge_home(), "hooks-off"))
    checks.append(("hooks-on", not off, f"rm {os.path.join(common.bridge_home(), 'hooks-off')} / unset BRIDGE_HOOKS"))
    index = common.load_json(common.masters_path(), {})
    checks.append(("master-index", index.get(host) == notes, f"python3 -I {HERE}/bridge.py start"))
    mine = held(notes)
    checks.append(("focus", bool(mine), f"python3 -I {HERE}/bridge.py start"))
    registry = common.load_json(common.registry_path(), {}).get("bridges", [])
    watched = bool(mine) and any(b.get("focus") == mine["id"] and os.path.realpath(b.get("notes", "")) ==
                                 os.path.realpath(notes) for b in registry)
    checks.append(("watch", watched, f"python3 -I {HERE}/bridge.py start"))
    if mine and watched:
        checks.append(("waiter", waiter_alive(waiter_pid(notes, mine["id"])),
                       "ends the next turn (Stop hook); none yet is normal right after start"))
    checks.append(("sessions-cache", common.cached_sessions(notes) is not None,
                   "call List sessions (include_archived) once: the hook caches it"))
    checks.append(("gitignore", notes_ignored(notes), f"python3 -I {HERE}/bridge.py start (adds it to .git/info/exclude)"))
    patterns = common.load_json(os.path.join(notes, "config.json"), {}).get("guard_bash")
    checks.append(("guard_bash", guard_bash_ok(patterns), "config.json guard_bash: a list of valid regexes "
                                                          "(the hook uses the default list until then)"))
    guards = os.environ.get("BRIDGE_GUARDS") == "warn" or os.path.exists(os.path.join(common.bridge_home(),
                                                                                       "guards-warn"))
    for name, ok, fix in checks:
        out("OK" if ok else "FIX", name, "" if ok else fix)
    out("GUARDS", "warn" if guards else "deny")
    return 0


def cmd_footer(a):
    notes = common.notes_dir(a.notes)
    mine = held(notes)
    if not mine:
        raise common.BridgeError("NOT_ATTACHED: run bridge.py start first")
    with open(os.path.join(HERE, "templates", "worker-footer.md"), encoding="utf-8") as f:
        text = f.read()
    agents = os.path.join(notes, "focus", mine["id"], "agents", f"{a.name}.md")
    print(text.replace("{master}", common.identity()["host"]).replace("{agents}", agents).rstrip())
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    hooks = sub.add_parser("hooks").add_subparsers(dest="action", required=True)
    install = hooks.add_parser("install")
    install.add_argument("--skill-dir", default=DEFAULT_SKILL_DIR)
    install.set_defaults(func=cmd_install)
    hooks.add_parser("uninstall").set_defaults(func=cmd_uninstall)
    hooks.add_parser("status").set_defaults(func=cmd_status)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--notes")
    start = sub.add_parser("start", parents=[shared])
    start.add_argument("--title")
    start.add_argument("--new", action="store_true")
    start.add_argument("--attach", metavar="ID")
    start.add_argument("--force", action="store_true")
    start.set_defaults(func=cmd_start)
    sub.add_parser("stop", parents=[shared]).set_defaults(func=cmd_stop)
    sub.add_parser("doctor", parents=[shared]).set_defaults(func=cmd_doctor)
    footer = sub.add_parser("footer", parents=[shared])
    footer.add_argument("--name", default="worker", help="the worker's session name (its file fallback)")
    footer.set_defaults(func=cmd_footer)
    a = parser.parse_args(argv)
    try:
        sys.exit(a.func(a) or 0)
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
