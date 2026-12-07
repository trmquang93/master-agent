"""bridge-hook.py: bookkeeping after the session tools, and silence for every session that is not a master.
Payload shapes are the ones the desktop app sent on 2026-12-07 (ids replaced)."""
import json
import os
import time
import unittest

from helpers import A, B, W1, W2, ProjectCase, lines

EVENTS = ("session-start", "prompt", "pre-tool", "post-tool", "wait")


def blocks(text):
    return [{"type": "text", "text": text}]


def post(tool, given, response):
    return json.dumps({"session_id": "cli", "cwd": "/x", "hook_event_name": "PostToolUse",
                       "tool_name": tool, "tool_input": given, "tool_response": response,
                       "mcp_server": {"name": tool.split("__")[1], "source": "sdk"}})


def started(sid, name):
    return post("mcp__ccd_session__start_session",
                {"initiation": "user_asked", "title": "Fix it", "name": name, "prompt": "brief"},
                blocks(f'Started session "Fix it" (session_id: {sid}, name: {name}-1). It runs on its own.'))


def listed(*rows):
    return post("mcp__ccd_session_mgmt__list_sessions", {"include_archived": True, "limit": 200},
                blocks(json.dumps(list(rows), indent=2)))


def archived(sid, ok=True):
    text = f'Archived session {sid} ("Fix it").' if ok else "Session is still working; not archived."
    return post("mcp__ccd_session_mgmt__archive_session", {"session_id": sid, "reason": "merged"}, blocks(text))


def row(sid, **kw):
    return {"sessionId": sid, "title": "t", "cwd": "/r", "isArchived": False, "isRunning": False,
            "state": "idle", "lastActivityAt": "2026-12-07T04:09:31.498Z", **kw}


class HookCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()

    def hook(self, event, payload, me=A, extra_env=None):
        return self.run_script("bridge-hook.py", [event], me=me, stdin=payload, extra_env=extra_env)

    def context(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""


class IsolationTest(HookCase):
    """The hooks are installed for every session on the machine: only a master may see any effect."""

    def silent(self, me, extra_env=None):
        for event in EVENTS:
            for payload in (listed(row(W1, isArchived=True)), started(W1, "x"), "{}", "not json"):
                started_at = time.time()
                r = self.hook(event, payload, me=me, extra_env=extra_env)
                took = time.time() - started_at
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), event)
                self.assertLess(took, 0.5, event)

    def test_non_master_outputs_nothing_for_every_event(self):
        self.silent(me=None)  # no host id at all (CLI, other harness)
        fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, me=A)
        self.silent(me=B)  # another app session: not in the master index
        self.assertEqual([w["id"] for w in self.record(fid)["workers"]], [W1])

    def test_stale_master_index_is_inert(self):
        fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, me=A)
        self.focus("attach", fid, "--force", me=B)  # A's index entry is now stale
        r = self.hook("post-tool", listed(row(W1, isArchived=True)), me=A)
        self.assertEqual(r.stdout, "")
        self.assertEqual([w["id"] for w in self.record(fid)["workers"]], [W1])

    def test_off_switch_silences_every_event(self):
        self.create("web", me=A)
        self.silent(me=A, extra_env={"BRIDGE_HOOKS": "off"})
        with open(os.path.join(os.path.dirname(self.registry), "hooks-off"), "w"):
            pass
        self.silent(me=A)

    def test_never_emits_allow_or_ask(self):
        self.create("web", me=A)
        for event in EVENTS[:4]:
            for payload in (listed(row(W1)), started(W1, "x")):
                self.assertNotRegex(self.hook(event, payload).stdout, r'"(allow|ask)"|"continue"')


class PostToolTest(HookCase):
    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)

    def workers(self):
        return {w["id"]: w for w in self.record(self.fid)["workers"]}

    def test_start_session_hook_owns_worker(self):
        self.focus("claim", "--name", "fix-it", "--path", "apps/web")
        out = self.context(self.hook("post-tool", started(W1, "fix-it")))
        self.assertEqual(lines(out, "OWNED")[0][1:3], [W1, "fix-it"])
        self.assertEqual(self.workers()[W1]["name"], "fix-it")
        self.assertEqual(self.record(self.fid)["claims"][0]["worker"], W1)

    def test_refused_start_owns_nothing(self):
        refused = post("mcp__ccd_session__start_session", {"title": "x"}, "Permission for this action was denied")
        self.assertEqual(self.context(self.hook("post-tool", refused)), "")
        self.assertEqual(self.workers(), {})

    def test_list_hook_prunes_records_and_reads(self):
        self.focus("own", "--worker", W1, "--name", "one")
        self.focus("own", "--worker", W2, "--name", "two")
        tree = os.path.join(self.repo, ".claude", "worktrees", "two")
        out = self.context(self.hook("post-tool", listed(
            row(W1, isArchived=True), row(W2, branch="fix/two", worktreePath=tree, prNumber=12), row(B))))
        self.assertEqual([l[1] for l in lines(out, "PRUNED")], [W1])
        self.assertEqual([l[1] for l in lines(out, "READ")], [W2])
        self.assertEqual({k: self.workers()[W2][k] for k in ("branch", "worktree", "prs")},
                         {"branch": "fix/two", "worktree": tree, "prs": [12]})
        self.assertEqual(len(self.data("state", "sessions.json")["sessions"]), 3)
        again = self.context(self.hook("post-tool", listed(row(W2, branch="fix/two", prNumber=12))))
        self.assertEqual(again, "")  # read once; nothing new

    def test_archive_hook_releases(self):
        self.focus("claim", "--name", "two", "--path", "apps/web")
        self.focus("own", "--worker", W2, "--name", "two")
        self.assertEqual(self.context(self.hook("post-tool", archived(W2, ok=False))), "")
        self.assertIn(W2, self.workers())
        out = self.context(self.hook("post-tool", archived(W2)))
        self.assertEqual(lines(out, "REMOVED")[0][1], W2)
        self.assertEqual(self.workers(), {})
        self.assertEqual(self.record(self.fid)["claims"], [])

    def test_hook_never_raises_on_garbage(self):
        for payload in ("not json", "[]", json.dumps({"tool_name": "mcp__ccd_session_mgmt__list_sessions",
                                                      "tool_response": {"weird": 1}}),
                        post("mcp__ccd_session__start_session", None, None)):
            r = self.hook("post-tool", payload)
            self.assertEqual((r.returncode, r.stderr), (0, ""))


class InstallerTest(HookCase):
    FOREIGN = {
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "env": {"X": "1"},
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 strip.py"}]},
                           {"matcher": "*", "hooks": [{"type": "command", "command": "orca hook", "timeout": 3}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "python3 -I ~/x/bridge-inbox.py hook"}]}],
            "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "date.py"}]}],
            "Notification": [{"hooks": [{"type": "command", "command": "cc-status"}]}],
        },
        "model": "opus",
    }

    def setUp(self):
        super().setUp()
        self.settings = os.path.join(self._tmp.name, "settings.json")
        self.original = json.dumps(self.FOREIGN, indent=2, ensure_ascii=False) + "\n"
        with open(self.settings, "w") as f:
            f.write(self.original)

    def bridge(self, *args, ok=True):
        return self.tool("bridge.py", *args, ok=ok, extra_env={"BRIDGE_SETTINGS": self.settings})

    def current(self):
        with open(self.settings) as f:
            return f.read()

    def test_install_then_uninstall_is_byte_identical(self):
        self.bridge("hooks", "install")
        self.assertNotEqual(self.current(), self.original)
        self.bridge("hooks", "uninstall")
        self.assertEqual(self.current(), self.original)

    def test_install_keeps_foreign_entries_and_order(self):
        self.bridge("hooks", "install")
        now = json.loads(self.current())
        for event, groups in self.FOREIGN["hooks"].items():
            self.assertEqual(now["hooks"][event][:len(groups)], groups, event)
        self.assertEqual({k: v for k, v in now.items() if k != "hooks"},
                         {k: v for k, v in self.FOREIGN.items() if k != "hooks"})
        ours = [g for groups in now["hooks"].values() for g in groups if "bridge-hook.py" in json.dumps(g)]
        self.assertEqual(len(ours), 5)
        self.assertTrue(all(g.get("matcher") != "*" for g in ours))
        self.assertIn("INSTALLED", self.bridge("hooks", "status").splitlines()[0])

    def test_install_twice_adds_once(self):
        self.bridge("hooks", "install")
        first = self.current()
        self.assertIn("unchanged", self.bridge("hooks", "install"))
        self.assertEqual(self.current(), first)

    def test_invalid_settings_json_is_not_written(self):
        with open(self.settings, "w") as f:
            f.write("{ broken")
        self.assertIn("not valid JSON", self.bridge("hooks", "install", ok=False))
        self.assertEqual(self.current(), "{ broken")

    def test_backup_written_before_change(self):
        out = self.bridge("hooks", "install")
        backup = lines(out, "BACKUP")[0][1]
        with open(backup) as f:
            self.assertEqual(f.read(), self.original)


if __name__ == "__main__":
    unittest.main()
