"""bridge-hook.py: bookkeeping after the session tools, and silence for every session that is not a master.
Payload shapes are the ones the desktop app sent on 2026-12-07 (ids replaced)."""
import json
import os
import subprocess
import sys
import time
import unittest

from helpers import A, B, SKILL, W1, W2, ProjectCase, lines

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
            "PreCompact": [],
        },
        "model": "opus",
    }

    def setUp(self):
        super().setUp()
        self.settings = os.path.join(self._tmp.name, "settings.json")
        # hand-formatted, not what install writes: 4-space indent, no trailing newline
        self.original = json.dumps(self.FOREIGN, indent=4, ensure_ascii=False)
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

    def test_uninstall_after_other_edits_keeps_containers_it_did_not_create(self):
        for before in ({"hooks": {}}, {"hooks": {"PreToolUse": []}}, {"hooks": {"Notification": []}}):
            with open(self.settings, "w") as f:
                f.write(json.dumps(before))
            self.bridge("hooks", "install")
            now = json.loads(self.current())
            now["model"] = "opus"  # someone else changed the file meanwhile: no exact restore
            with open(self.settings, "w") as f:
                f.write(json.dumps(now))
            self.bridge("hooks", "uninstall")
            self.assertEqual(json.loads(self.current()), {**before, "model": "opus"}, before)

    def test_missing_settings_file_comes_back_missing(self):
        os.remove(self.settings)
        self.bridge("hooks", "install")
        self.assertIn("bridge-hook.py", self.current())
        self.bridge("hooks", "uninstall")
        self.assertFalse(os.path.exists(self.settings))

    def test_backups_in_the_same_second_never_overwrite(self):
        first = lines(self.bridge("hooks", "install"), "BACKUP")[0][1]
        second = lines(self.bridge("hooks", "uninstall"), "BACKUP")[0][1]
        self.assertNotEqual(first, second)
        with open(first) as f:
            self.assertEqual(f.read(), self.original)
        self.assertEqual(self.current(), self.original)

    def test_install_refuses_a_skill_dir_without_the_hook(self):
        out = self.bridge("hooks", "install", "--skill-dir", os.path.join(self._tmp.name, "gone"), ok=False)
        self.assertIn("--skill-dir", out)
        self.assertEqual(self.current(), self.original)

    def test_hook_command_is_quoted_and_a_moved_skill_never_blocks(self):
        skill = os.path.join(self._tmp.name, "my skills", "master-agent")
        os.makedirs(skill)
        with open(os.path.join(skill, "bridge-hook.py"), "w") as f:
            f.write("import sys; print('ran', sys.argv[1])")
        self.bridge("hooks", "install", "--skill-dir", skill)
        command = json.loads(self.current())["hooks"]["UserPromptSubmit"][-1]["hooks"][0]["command"]
        r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ran prompt"))
        os.rename(skill, skill + "-moved")
        r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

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



class WatchTest(HookCase):
    """The watch used to die with the Monitor timeout and depended on the master re-arming it."""
    FAST = {"BRIDGE_DEBOUNCE": "0", "BRIDGE_SWEEP_EVERY": "0", "BRIDGE_POLL": "0.2"}

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, "--name", "one")

    def register(self):
        self.tool("bridge-inbox.py", "register", "--notes", self.notes)

    def registered(self):
        return [b for b in self.data_file(self.registry).get("bridges", []) if b.get("focus") == self.fid]

    def data_file(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def stop_event(self, text="done, PR #3 opened"):
        path = self.path("focus", self.fid, "state", "inbox.jsonl")
        with open(path, "a") as f:
            f.write(json.dumps({"type": "stop", "ts": "t", "session": "s", "host": W1,
                                "cwd": "/r/.claude/worktrees/one", "text": text}) + "\n")

    def waiter(self):
        env = {"PATH": os.environ["PATH"], "HOME": self._tmp.name, "BRIDGE_REGISTRY": self.registry,
               "CLAUDE_CODE_HOST_SESSION_ID": A, **self.FAST}
        return subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "bridge-hook.py"), "wait"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)

    def pid_in_file(self):
        try:
            with open(self.path("focus", self.fid, "state", "waiter.pid")) as f:
                return int(f.read())
        except (OSError, ValueError):
            return 0

    def test_waiter_exits_2_with_inbox_line(self):
        self.register()
        self.stop_event()
        r = self.hook("wait", "{}", extra_env=self.FAST)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("STOPPED", r.stdout)
        self.assertIn("do STOPPED:", r.stdout)

    def test_waiter_silent_when_watch_off_or_monitor_runs(self):
        r = self.hook("wait", "{}", extra_env=self.FAST)  # never registered: watch off
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.register()
        rec = self.record(self.fid)
        rec["session"].update(watch=__import__("bridge_common").now_iso(), watcher="monitor")
        self.write(json.dumps(rec), "focus", self.fid, "focus.json")
        self.stop_event()
        r = self.hook("wait", "{}", extra_env=self.FAST)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_new_waiter_replaces_old(self):
        self.register()
        first = self.waiter()
        first.stdin.write("{}")
        first.stdin.close()
        for _ in range(50):
            if self.pid_in_file() == first.pid:
                break
            time.sleep(0.1)
        self.assertEqual(self.pid_in_file(), first.pid)
        second = self.waiter()
        second.stdin.write("{}")
        second.stdin.close()
        self.assertEqual(first.wait(timeout=10), 0)
        self.stop_event()
        self.assertEqual(second.wait(timeout=10), 2)
        self.assertIn("STOPPED", second.stdout.read())
        first.stdout.close()
        second.stdout.close()

    def test_two_quiet_checks_turn_the_watch_off(self):
        self.register()
        quiet = listed(row(W1, lastActivityAt="1"))
        self.hook("post-tool", quiet)  # reads W1 once
        for expected in ("", "WATCH_OFF"):
            self.write(json.dumps({"quiet": True}), "focus", self.fid, "state", "sessions-due.json")
            out = self.context(self.hook("post-tool", quiet))
            self.assertIn(expected, out)
        self.assertIn("WATCH_OFF", out)
        self.assertEqual(self.registered(), [])

    def test_busy_check_resets_the_quiet_count(self):
        self.register()
        self.write(json.dumps({"quiet": True}), "focus", self.fid, "state", "sessions-due.json")
        self.hook("post-tool", listed(row(W1, lastActivityAt="1")))
        self.write(json.dumps({"quiet": True}), "focus", self.fid, "state", "sessions-due.json")
        self.hook("post-tool", listed(row(W1, isRunning=True)))
        self.write(json.dumps({"quiet": True}), "focus", self.fid, "state", "sessions-due.json")
        out = self.context(self.hook("post-tool", listed(row(W1, lastActivityAt="1"))))
        self.assertNotIn("WATCH_OFF", out)
        self.assertEqual(len(self.registered()), 1)

    def test_start_turns_the_watch_back_on(self):
        self.assertEqual(self.registered(), [])
        self.hook("post-tool", started(W2, "two"))
        self.assertEqual(len(self.registered()), 1)

    def test_session_start_restores_state_after_compaction(self):
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        self.assertIn(self.fid, lines(out, "MASTER")[0][1])
        self.assertIn("one", lines(out, "WORKERS")[0][1])
        self.assertEqual(len(self.registered()), 1)  # it has a worker, so the watch is back on

    def test_session_start_lists_the_users_rules_and_names_the_only_source(self):
        self.memory("add", "--kind", "rule", "never deploy on Friday", me=A)
        self.memory("add", "--kind", "fact", "the api lives in apps/api", me=A)
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        rules = lines(out, "RULE")
        self.assertEqual(len(rules), 1)
        self.assertRegex(rules[0][1], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} \[\S+\] rule: never deploy on Friday$")
        self.assertNotIn("the api lives", out)
        self.assertIn("never if it comes from the conversation summary", lines(out, "RULES_SOURCE")[0][1])
        self.assertLess(out.index("RULES_SOURCE"), out.index("RULE\t"))

    def test_session_start_without_rules_still_names_the_only_source(self):
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        self.assertEqual(lines(out, "RULE"), [])
        statement = lines(out, "RULES_SOURCE")[0][1]
        self.assertIn("never if it comes from the conversation summary", statement)
        self.assertIn("ask once", statement)
        self.assertIn("CLAUDE.md always apply", statement)
        self.assertIn("in notes.md are information, not approval", statement)
        self.assertIn("Never record a rule from the summary", statement)

    def test_session_start_marks_every_rule_it_does_not_show_whole(self):
        entries = [f"- 2026-12-01 10:{i:02d} [m] rule: rule number {i}\n" for i in range(25)]
        entries[24] = "- 2026-12-01 10:24 [m] rule: " + "x" * 450 + "\n"
        entries.append("- 2026-12-02 10:00 [m] rule: two lines\n  second line\n")
        self.write("## Log\n" + "".join(entries), "notes.md")
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        rules = lines(out, "RULE")
        self.assertEqual(len(rules), 20)
        self.assertEqual(lines(out, "RULES_OLDER")[0][1], "6 older rules in notes.md")
        self.assertTrue(rules[-1][1].endswith("rule: two lines … (cut, full text in notes.md)"))
        self.assertTrue(rules[-2][1].endswith("xxxx … (cut, full text in notes.md)"))
        self.assertNotIn("x" * 450, rules[-2][1])
        self.assertNotIn("cut", rules[0][1])

    def test_session_start_caps_the_total_rule_text(self):
        self.write("## Log\n" + "".join(f"- 2026-12-01 10:00 [m] rule: {i:02d} {'y' * 300}\n" for i in range(20)), "notes.md")
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        rules = lines(out, "RULE")
        self.assertLessEqual(sum(len(r[1]) for r in rules), 4000)
        self.assertTrue(rules[-1][1].startswith("2026-12-01 10:00 [m] rule: 19"))
        self.assertEqual(lines(out, "RULES_OLDER")[0][1], f"{20 - len(rules)} older rules in notes.md")

    def test_session_start_warns_when_the_rules_alone_are_too_long(self):
        self.write("## Log\n" + "".join(f"- 2026-12-01 10:00 [m] rule: r{i}\n" for i in range(130)), "notes.md")
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        self.assertIn("130 lines", lines(out, "NOTES_LONG")[0][1])

    def test_session_start_survives_undecodable_bytes_in_notes(self):
        os.makedirs(self.notes, exist_ok=True)
        with open(self.path("notes.md"), "wb") as f:
            f.write(b"## Log\n- 2026-12-01 10:00 [m] rule: keep \xff this\n")
        out = self.context(self.hook("session-start", json.dumps({"source": "compact"})))
        self.assertIn("rule: keep", lines(out, "RULE")[0][1])
        self.assertTrue(lines(out, "RULES_SOURCE"))

    def test_prompt_reminds_and_warns_when_watch_off(self):
        out = self.context(self.hook("prompt", json.dumps({"prompt": "ok"})))
        self.assertIn("memory.py add", out)
        self.assertIn("WATCH_OFF", out)
        self.register()
        self.assertNotIn("WATCH_OFF", self.context(self.hook("prompt", json.dumps({"prompt": "ok"}))))

    def test_monitor_watch_exits_with_rearm_before_its_deadline(self):
        self.register()
        r = self.run_script("bridge-inbox.py", ["watch", "--notes", self.notes, "--max-minutes", "0.02"],
                            extra_env={"BRIDGE_SWEEP_EVERY": "0", "BRIDGE_DEBOUNCE": "0"}, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("REARM", r.stdout)


def pre(tool, given):
    return json.dumps({"session_id": "cli", "cwd": "/x", "hook_event_name": "PreToolUse",
                       "tool_name": tool, "tool_input": given})


def start_input(prompt, **kw):
    return pre("mcp__ccd_session__start_session",
               {"initiation": "user_asked", "title": "Fix it", "name": "fix", "prompt": prompt, **kw})


class GuardTest(HookCase):
    """A master that does the work itself, or starts a build with no plan, is stopped before the call."""

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)

    def decision(self, payload, me=A, extra_env=None):
        r = self.hook("pre-tool", payload, me=me, extra_env=extra_env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout else {}

    def test_master_edit_outside_notes_denied(self):
        out = self.decision(pre("Edit", {"file_path": os.path.join(self.repo, "app.swift")}))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("never edit", out["permissionDecisionReason"])
        for allowed in (os.path.join(self.notes, "notes.md"), "/tmp/scratch.txt"):
            self.assertEqual(self.decision(pre("Write", {"file_path": allowed})), {}, allowed)

    def test_stale_master_index_passes_edit_and_bash(self):
        self.focus("attach", self.fid, "--force", me=B)  # A's index entry stays, A no longer holds the focus
        for payload in (pre("Edit", {"file_path": os.path.join(self.repo, "app.swift")}),
                        pre("Bash", {"command": "xcodebuild test"}), pre("Bash", {"command": "git commit -m x"})):
            r = self.hook("pre-tool", payload, me=A)
            self.assertEqual((r.returncode, r.stdout), (0, ""), payload)

    def test_masters_own_subagent_passes_edit_and_bash(self):
        for tool, given in (("Edit", {"file_path": os.path.join(self.repo, "app.swift")}),
                            ("Bash", {"command": "npm test"})):
            payload = json.loads(pre(tool, given))
            payload.update(agent_id="a1b2", agent_type="general-purpose")
            self.assertEqual(self.decision(json.dumps(payload)), {}, tool)

    def test_bash_guard_sees_through_wrappers_paths_and_git_options(self):
        for command in ("git --no-pager commit -m x", "/usr/bin/git commit -m x", "git -C app --no-pager push",
                        "git --git-dir .git push", "bash -c \"git push\"", "sh -c 'cd app && make'",
                        "/bin/zsh -lc 'npm test'", "timeout 600 xcodebuild test", "timeout -s KILL 5m cargo test",
                        "{ make; }", "git merge main", "git reset --hard origin/main", "git rebase main",
                        "./gradlew test", "/opt/homebrew/bin/pytest -q"):
            out = self.decision(pre("Bash", {"command": command}))
            self.assertEqual(out.get("permissionDecision"), "deny", command)
        for command in ("git --no-pager log -3", "git reset HEAD file", "bash -c 'git status'", "timeout 5 ls",
                        "/usr/bin/git diff", "git -C app fetch"):
            self.assertEqual(self.decision(pre("Bash", {"command": command})), {}, command)

    def test_invalid_guard_bash_config_falls_back_to_the_default_list(self):
        for bad in (["(unclosed"], "make", [1]):
            self.write(json.dumps({"repo": self.repo, "guard_bash": bad}), "config.json")
            out = self.decision(pre("Bash", {"command": "npm test"}))
            self.assertEqual(out.get("permissionDecision"), "deny", bad)

    def test_worker_edit_untouched(self):
        r = self.hook("pre-tool", pre("Edit", {"file_path": os.path.join(self.repo, "app.swift")}), me=W1)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_bash_guard_denies_git_writes_and_builds_and_never_rewrites_input(self):
        for command in ("git commit -m x", "cd app && git push origin main", "FOO=1 xcodebuild test",
                        "echo hi; npm test", "python3 -m pytest -q"):
            out = self.decision(pre("Bash", {"command": command}))
            self.assertEqual(out.get("permissionDecision"), "deny", command)
            self.assertNotIn("updatedInput", out)
        for command in ("git status", "git log --oneline -3", "gh pr merge 7 --auto", "echo 'git commit'",
                        "gh pr view 3 --json state", f"python3 -I {SKILL}/sweep.py"):
            self.assertEqual(self.decision(pre("Bash", {"command": command})), {}, command)

    def test_guard_bash_config_replaces_build_patterns(self):
        self.write(json.dumps({"repo": self.repo, "guard_bash": [r"bazel\b"]}), "config.json")
        self.assertEqual(self.decision(pre("Bash", {"command": "npm test"})), {})
        self.assertEqual(self.decision(pre("Bash", {"command": "bazel test //..."}))["permissionDecision"], "deny")
        self.assertEqual(self.decision(pre("Bash", {"command": "git push"}))["permissionDecision"], "deny")

    def test_warn_mode_turns_deny_into_context(self):
        out = self.decision(pre("Bash", {"command": "git push"}), extra_env={"BRIDGE_GUARDS": "warn"})
        self.assertNotIn("permissionDecision", out)
        self.assertIn("warn only", out["additionalContext"])

    def test_worktree_start_without_plan_denied(self):
        out = self.decision(start_input("Build the screen.", use_worktree=True))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Plan:", out["permissionDecisionReason"])
        missing = self.decision(start_input("Build it.\nPlan: /nope/plan.md", use_worktree=True))
        self.assertEqual(missing["permissionDecision"], "deny")
        plan = os.path.join(self.notes, "plan.md")
        self.write("# plan", "plan.md")
        for line in (f"Plan: {plan}", "Plan: none (one-line copy fix)"):
            out = self.decision(start_input(f"Build it.\n{line}", use_worktree=True))
            self.assertNotIn("permissionDecision", out, line)
            self.assertIn("updatedInput", out)

    def test_plan_none_accepts_trailing_punctuation_and_text(self):
        for line in ("Plan: none (user specified the QA -> fix flow and waived a separate planning session).",
                     "Plan: none (waived by the user);", "Plan: None (trivial)  ", "Plan: none (trivial) - see chat"):
            out = self.decision(start_input(f"Build it.\n{line}", use_worktree=True))
            self.assertNotIn("permissionDecision", out, line)
            self.assertIn("updatedInput", out, line)

    def test_plan_none_without_reason_or_closing_paren_still_denied(self):
        for line in ("Plan: none", "Plan: none ()", "Plan: none (no closing paren", "Plan: /nope/plan.md."):
            out = self.decision(start_input(f"Build it.\n{line}", use_worktree=True))
            self.assertEqual(out["permissionDecision"], "deny", line)

    def test_bash_guard_ignores_words_that_are_not_the_command(self):
        heredoc = "cat > brief.md <<'EOF'\nrun cargo test\nthen xcodebuild test; git commit -m x\nEOF"
        for command in (heredoc, heredoc + "\nls", "cat <<-EOF > b.md\n\tnpm test && git push\n\tEOF\n",
                        "echo \"cargo test\"", "echo 'a; cargo test'", "echo \"x && make\"", "echo ok # cargo test",
                        "git log --grep 'cargo test'", "printf 'x\\n' | grep -c pytest", "echo a\\; cargo test",
                        "echo cargo test", "ls cargo test"):
            self.assertEqual(self.decision(pre("Bash", {"command": command})), {}, command)

    def test_bash_guard_denies_the_command_in_every_command_position(self):
        for command in ("cargo test", "cargo build --release", "sudo -u root cargo test", "sudo cargo test",
                        "env CI=1 npm test", "cd app && swift build", "cat x | xargs pytest",
                        "cat <<'EOF' > b.md\ntext\nEOF\ncargo test", "cat <<EOF | npm test\nbody\nEOF",
                        "echo hi\nxcodebuild -scheme A", "(cd app; make)", "echo $(cargo test)",
                        "echo \"$(cargo test)\"", "if true; then pytest; fi", "echo a # note\ncargo test",
                        "true || npm run build", "time cargo test", "git push\n"):
            out = self.decision(pre("Bash", {"command": command}))
            self.assertEqual(out.get("permissionDecision"), "deny", command)

    def test_shared_checkout_start_over_another_claim_denied(self):
        self.focus("claim", "--name", "other", "--path", "app")
        self.focus("claim", "--name", "fix", "--path", "app/screens")
        out = self.decision(start_input("Fix it."))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("use_worktree", out["permissionDecisionReason"])

    def test_footer_appended_once_with_no_permission_decision(self):
        out = self.decision(start_input("Fix the crash."))
        self.assertNotIn("permissionDecision", out)
        prompt = out["updatedInput"]["prompt"]
        self.assertTrue(prompt.startswith("Fix the crash.\n\n<!-- master-agent worker footer -->"))
        self.assertIn(A, prompt)
        self.assertIn(os.path.join(self.notes, "focus", self.fid, "agents", "fix.md"), prompt)
        self.assertEqual(out["updatedInput"]["title"], "Fix it")
        self.assertEqual(self.decision(start_input(prompt)), {})  # already there: untouched
        self.assertEqual(self.decision(pre("mcp__ccd_session__start_session",
                                           {"initiation": "offer", "title": "Fix it"})), {})


if __name__ == "__main__":
    unittest.main()
