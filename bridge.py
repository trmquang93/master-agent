#!/usr/bin/env python3
"""Master agent entry points.

Commands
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
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402

TAG = "bridge-hook.py"
DEFAULT_SKILL_DIR = "~/.claude/skills/master-agent"
SESSION_TOOLS = ("mcp__ccd_session__start_session|mcp__ccd_session_mgmt__list_sessions"
                 "|mcp__ccd_session_mgmt__get_session|mcp__ccd_session_mgmt__archive_session")
# (event, matcher, hook argument, extra fields). Exact tool names only, never `*`.
ENTRIES = (
    ("SessionStart", "startup|resume|clear|compact", "session-start", {"timeout": 10}),
    ("UserPromptSubmit", None, "prompt", {"timeout": 5}),
    ("PreToolUse", "mcp__ccd_session__start_session|Edit|Write|NotebookEdit|Bash", "pre-tool", {"timeout": 5}),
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


def write_settings(path, data, original):
    if original is not None:
        backup = os.path.join(common.bridge_home(), f"settings-backup-{common.now().strftime('%Y%m%d-%H%M%S')}.json")
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(path, backup)
        out("BACKUP", backup)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def is_ours(hook):
    return isinstance(hook, dict) and TAG in str(hook.get("command", ""))


def strip_ours(hooks):
    """Remove our hook entries; a group left empty by that is removed, foreign groups are untouched."""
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
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]


def wanted(skill_dir):
    command = f"python3 -I {skill_dir.rstrip('/')}/{TAG}"
    groups = []
    for event, matcher, arg, extra in ENTRIES:
        group = {"matcher": matcher} if matcher else {}
        group["hooks"] = [{"type": "command", "command": f"{command} {arg}", **extra}]
        groups.append((event, group))
    return groups


def cmd_install(a):
    path = settings_path()
    data, original = read_settings(path)
    hooks = data.setdefault("hooks", {})
    strip_ours(hooks)
    for event, group in wanted(a.skill_dir):
        hooks.setdefault(event, []).append(group)
    if original is not None and json.dumps(data, indent=2, ensure_ascii=False) + "\n" == original:
        out("INSTALLED", "unchanged", path)
        return
    write_settings(path, data, original)
    out("INSTALLED", path)


def cmd_uninstall(a):
    path = settings_path()
    data, original = read_settings(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or not any(is_ours(h) for groups in hooks.values() if isinstance(groups, list)
                                              for g in groups if isinstance(g, dict) for h in g.get("hooks", [])):
        out("NOT_INSTALLED", path)
        return
    strip_ours(hooks)
    if not hooks:
        del data["hooks"]
    write_settings(path, data, original)
    out("UNINSTALLED", path)


def installed_args(data):
    found = set()
    for event, groups in (data.get("hooks") or {}).items():
        for group in groups if isinstance(groups, list) else []:
            for hook in group.get("hooks", []) if isinstance(group, dict) else []:
                if is_ours(hook):
                    found.add((event, str(hook["command"]).rsplit(" ", 1)[-1]))
    return found


def cmd_status(a):
    data, _ = read_settings(settings_path())
    found = installed_args(data)
    need = {(event, arg) for event, _, arg, _ in ENTRIES}
    state = "INSTALLED" if need <= found else "PARTIAL" if found else "NOT_INSTALLED"
    out(state, settings_path())
    for event, arg in sorted(need):
        out("HOOK", event, arg, "yes" if (event, arg) in found else "no")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    hooks = sub.add_parser("hooks").add_subparsers(dest="action", required=True)
    install = hooks.add_parser("install")
    install.add_argument("--skill-dir", default=DEFAULT_SKILL_DIR)
    install.set_defaults(func=cmd_install)
    hooks.add_parser("uninstall").set_defaults(func=cmd_uninstall)
    hooks.add_parser("status").set_defaults(func=cmd_status)
    a = parser.parse_args(argv)
    try:
        a.func(a)
    except common.BridgeError as e:
        out("ERROR", e)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
