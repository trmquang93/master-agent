"""worker.py --backend native on fake tmux and a fake `claude agents --json`: the address (`target`), the permission
modes of the master and the worker, and every case where a SendMessage would be held or blocked (NEEDS_USER, never a
refusal to start). Nothing here starts a real tmux server, claude or iTerm; HOME is a temp folder, so the transcripts
the code reads (the master's, the worker's) are fakes written by the test."""
import datetime
import importlib.util
import json
import os
import re
import shlex
import sys
import unittest

from helpers import A, B, SKILL, lines

import bridge_common  # noqa: E402 (helpers puts the skill folder on sys.path)
from test_worker_tmux import BUSY, FAKE_TMUX, IDLE, PY, TRUST, TRUST_REAL, TmuxCase

FAKE_CLAUDE = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_claude.py'))}"
# The held-message dialog as claude 2.1.347 draws it (captured from a real worker; its options are not numbered), with
# the banner it leaves above it and a short message body between the dashed lines.
DASH = "╌" * 100
HELD_BANNER = ("∷ Held peer message — from uds:/tmp/cc-socks/3176.sock [verified pid 3176] (peer claims name: x); preview: «<\\agent-message>» "
               "…[3 lines, 143 chars total — expand to review before approving] — not delivered to Claude (1 held). The sending "
               "session's permission mode class doesn't match this session's. Review it\n  below, or set \"crossSessionInbound\" to \"accept\".\n")
HELD_HEAD = ("─" * 100 + "\n Held message from another session\n"
             " Another Claude session sent a message: from uds:/tmp/cc-socks/3176.sock [verified pid 3176] (peer\n"
             " claims name: /master-agent bridge mode)\n"
             " The sending session's permission mode class doesn't match this session's, so it wasn't delivered\n"
             " automatically.\n Message body (this is what will be delivered):\n" + DASH + "\n")
HELD_TAIL = (DASH + "\n Deliver by default: /config → Messaging → Messages from your other sessions\n"
             " ❯ Deny — drop it and tell the sender it was declined\n   Deliver this message to Claude\n\n"
             " ctrl+x a to always deliver › · esc to cancel\n")
HELD = HELD_BANNER + HELD_HEAD + " │ <\\agent-message from=a5e2e5f1918a3a5d6>\n │ Smoke test: reply PONG\n │ <\\/agent-message>\n" + HELD_TAIL
LONG_HELD = (HELD_BANNER + HELD_HEAD + "\n".join(f" │ line {i} of the long message" for i in range(30)) + "\n"
             + " │ …[31 lines, 900 chars total — full body will be delivered on approve]\n" + HELD_TAIL)
HELD_NUMBERED = ("Another Claude session sent a message: from uds:/tmp/cc-socks/9.sock\n"
                 "❯ 1. Deliver it\n  2. Deny it")  # the form the first version guessed: still found
QUOTED = "Another Claude session sent a message: from x (a worker quoting the dialog)\ndone\n❯ "
RULE = "─" * 40
# A real permission prompt (default mode, Write tool): numbered options, and a worker row of `waiting` / `permission prompt`.
PERMISSION = ("─" * 100 + "\n Create file\n smoke-default.txt\n" + DASH + "\n  1 hi\n" + DASH + "\n Do you want to create smoke-default.txt?\n"
              " ❯ 1. Yes\n   2. Yes, and switch to accept edits (auto-approve file edits and common file commands) for this\n"
              "      session (shift+tab)\n   3. No\n\n tab to amend · ctrl+x r to report unwanted prompt · esc to cancel\n")
MODES = ("bypassPermissions", "auto", "acceptEdits", "plan", "default", "dontAsk")
MASTER_SESSION = "cli-aaaa"  # what helpers.run_script gives the master A as CLAUDE_CODE_SESSION_ID


def mode_record(mode):
    return {"type": "permission-mode", "permissionMode": mode, "sessionId": "x"}


class NativeCase(TmuxCase):
    def setUp(self):
        super().setUp()
        self.agents_file = os.path.join(self._tmp.name, "agents.json")
        self.env.update(BRIDGE_CLAUDE=FAKE_CLAUDE, FAKE_AGENTS=self.agents_file, BRIDGE_NATIVE_ROW_S="0.3")
        self.master("bypassPermissions")

    # -- fixtures ---------------------------------------------------------
    def master(self, mode):
        """The master's transcript gets a permission-mode record (it changes during a session: shift+tab)."""
        self.transcript(MASTER_SESSION, mode_record(mode))

    def rows(self, *rows):
        with open(self.agents_file, "w") as f:
            json.dump(list(rows), f)

    def pane_row(self, pane="%0", pid=4242, **fields):
        """A row for the session a pane runs: the fake fills sessionId and name from the pane's claude command."""
        return {"pane": pane, "pid": pid, "cwd": self.repo, "kind": "interactive", "status": "idle", **fields}

    def native(self, name="api", *extra, brief="the brief", ok=True, **kw):
        return self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", "--backend", "native",
                           "--viewer", "none", *extra, stdin=brief, ok=ok, **kw)

    def target(self, name="api", ok=True, **kw):
        return self.worker("target", "--name", name, ok=ok, **kw)

    def sid(self, name="api"):
        return self.meta(name)["session_id"]

    def argv(self, index=0):
        return shlex.split(self.pane(index)["command"])

    def assert_target(self, out, pid=4242, name="api"):
        row = lines(out, "TARGET")
        self.assertEqual(len(row), 1, out)
        fields = dict(f.split("=", 1) for f in row[0][1:])
        self.assertEqual(fields["to"], f"uds:/tmp/cc-socks/{pid}.sock", out)
        self.assertEqual(fields["session"], self.sid(name))
        self.assertEqual(fields["name"], self.meta(name)["agent_name"])
        return fields

    def assert_withheld(self, out, reason):
        self.assertNotIn("to=", out)
        self.assertEqual(lines(out, "TARGET"), [], out)
        found = [l for l in lines(out, "NEEDS_USER") if l[2] == reason]
        self.assertEqual(len(found), 1, out)
        return found[0]


class StartTest(NativeCase):
    def test_start_runs_claude_with_a_stable_name_and_no_settings_flags(self):
        self.rows(self.pane_row())
        out = self.native("api")
        started = lines(out, "STARTED")[0]
        sid = started[2]
        self.assertEqual((started[1], started[3], started[4]), ("api", "native", "%0"))
        argv = self.argv()
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        name = argv[argv.index("--name") + 1]
        self.assertEqual(name, "bw-api-" + sid.replace("-", "")[:4])
        self.assertRegex(name, r"^bw-api-[0-9a-f]{4}$")
        for flag in ("--settings", "--setting-sources"):  # no settings file, no dropped user settings
            self.assertNotIn(flag, argv)
        meta = self.meta()
        self.assertEqual((meta["backend"], meta["agent_name"], meta["session_id"]), ("native", name, sid))
        self.assertEqual([(w["id"], w["name"]) for w in self.record(self.fid)["workers"]], [("cli_" + sid, "api")])
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.assert_target(out)

    def test_the_new_workers_mode_is_the_masters_unless_asked(self):
        self.master("auto")
        self.rows(self.pane_row())
        out = self.native("api")
        self.assertEqual(self.argv()[self.argv().index("--permission-mode") + 1], "auto")
        self.assertEqual(self.assert_target(out)["class"], "prompting/prompting")
        self.rows(self.pane_row("%1"))
        self.native("b", "--permission-mode", "plan")
        self.assertEqual(self.argv(1)[self.argv(1).index("--permission-mode") + 1], "plan")

    def test_an_unreadable_master_mode_falls_back_to_bypass_for_the_default(self):
        os.remove(os.path.join(self._tmp.name, ".claude", "projects", "p", MASTER_SESSION + ".jsonl"))
        self.native("api")
        self.assertEqual(self.argv()[self.argv().index("--permission-mode") + 1], "bypassPermissions")

    def test_no_row_yet_is_a_notice_and_the_worker_still_runs(self):
        out = self.native("api")  # claude agents fails (no file): no row to wait for
        self.assertEqual(lines(out, "TARGET"), [])
        self.assertIn("NOTICE\tapi", out)
        self.assertEqual(self.meta()["backend"], "native")
        self.rows(self.pane_row())
        self.assert_target(self.target())

    def test_a_trust_dialog_keeps_the_brief_and_start_does_not_wait_for_a_row(self):
        for screen in (TRUST_REAL, TRUST):
            with self.subTest(screen=screen[:20]):
                self.edit(initial_screen=screen, log=[], buffers={})
                self.rows(self.pane_row())
                out = self.native("api")
                self.assertEqual(lines(out, "NEEDS_USER")[0][1:3], ["api", "trust"])
                self.assertEqual(lines(out, "TARGET"), [])
                self.assertIn("brief waits", out)
                self.assertEqual(self.calls("send-keys"), [])
                self.assertEqual(self.calls("paste-buffer"), [])
                self.worker("stop", "--name", "api")

    def test_native_needs_tmux(self):
        out = self.native("api", ok=False, env={"BRIDGE_TMUX": "/nonexistent/tmux"})
        self.assertIn("ERROR\ttmux not found", out)

    def test_bridge_backend_env_may_name_native(self):
        self.rows(self.pane_row())
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none",
                          stdin="x", env={"BRIDGE_BACKEND": "native"})
        self.assertEqual(lines(out, "STARTED")[0][3], "native")


class ModeTest(NativeCase):
    def test_same_class_every_mode_gets_a_target(self):
        for i, mode in enumerate(MODES):
            with self.subTest(mode=mode):
                self.master(mode)
                self.rows(*[self.pane_row(f"%{n}", pid=5000 + n) for n in range(2 * len(MODES))])  # the status board takes pane ids too
                out = self.native(f"w{i}", "--permission-mode", mode)
                fields = self.assert_target(out, pid=5000 + int(self.meta(f"w{i}")["pane"][1:]), name=f"w{i}")
                cls = "bypass" if mode == "bypassPermissions" else "prompting"
                self.assertEqual(fields["class"], f"{cls}/{cls}")
                self.assertEqual(lines(out, "NEEDS_USER"), [])

    def test_mixed_pairs_still_start_and_say_what_is_blocked(self):
        pairs = (("bypassPermissions", "auto"), ("auto", "bypassPermissions"), ("bypassPermissions", "plan"),
                 ("plan", "bypassPermissions"), ("acceptEdits", "bypassPermissions"), ("dontAsk", "bypassPermissions"))
        for i, (master, worker) in enumerate(pairs):
            with self.subTest(master=master, worker=worker):
                self.master(master)
                self.rows(*[self.pane_row(f"%{n}", pid=6000 + n) for n in range(len(pairs))])
                name = f"m{i}"
                out = self.native(name, "--permission-mode", worker)
                self.assertEqual(len(lines(out, "STARTED")), 1)  # the worker runs: no refusal for a mode
                self.assertEqual(self.pane(i)["submitted"], ["the brief"])
                line = self.assert_withheld(out, "mode-mismatch")
                cls = lambda m: "bypass" if m == "bypassPermissions" else "prompting"
                self.assertEqual(line[1], name)
                self.assertIn(f"master={master}/{cls(master)}", line)
                self.assertIn(f"worker={worker}/{cls(worker)}", line)
                self.assertIn("session=" + self.meta(name)["agent_name"], line)
                self.assertIn(f"worker.py resume --name {name} --permission-mode {master}", line[-1])
                self.assertIn("do NEEDS_USER:", out)

    def test_a_mode_nobody_can_read_is_asked_about_not_waited_on(self):
        path = os.path.join(self._tmp.name, ".claude", "projects", "p", MASTER_SESSION + ".jsonl")
        def write(record):
            with open(path, "w") as f:
                f.write(json.dumps(record) + "\n")
        for reason, setup in (("no transcript", lambda: os.remove(path)), ("no record", lambda: write({"type": "user"})),
                              ("unknown value", lambda: write(mode_record("zzz")))):
            with self.subTest(reason=reason):
                setup()
                self.rows(self.pane_row())
                out = self.native("api", "--permission-mode", "bypassPermissions")
                line = self.assert_withheld(out, "mode-unknown")
                self.assertIn("which=master", line)
                self.assertIn("reason=" + reason, line)
                self.assertIn("session=" + self.meta()["agent_name"], line)
                self.assertIn("send --name api --pane", line[-1])
                self.worker("stop", "--name", "api")
                self.edit(panes=[], n_pane=0)

    def test_an_unreadable_worker_mode_names_the_worker_and_the_resume_fix(self):
        self.rows(self.pane_row())
        out = self.native("api", "--permission-mode", "zzz")
        line = self.assert_withheld(out, "mode-unknown")
        self.assertIn("which=worker", line)
        self.assertIn("reason=unknown value", line)
        self.assertIn("resume --name api --permission-mode bypassPermissions", line[-1])
        self.assertIn("worker.py send --name api --pane", line[-1])  # the other way out stays named

    def test_the_masters_mode_shift_after_start_is_seen_by_target(self):
        self.rows(self.pane_row())
        self.native("api")
        self.assert_target(self.target())
        self.master("plan")  # shift+tab in the master
        out = self.target()
        line = self.assert_withheld(out, "mode-mismatch")
        self.assertIn("master=plan/prompting", line)
        self.assertIn("worker=bypassPermissions/bypass", line)
        self.master("bypassPermissions")
        self.assert_target(self.target())

    def test_a_worker_mode_record_written_after_its_start_wins_over_the_flag(self):
        self.rows(self.pane_row())
        self.native("api", "--permission-mode", "plan")
        self.assert_withheld(self.target(), "mode-mismatch")
        self.transcript(self.sid(), mode_record("bypassPermissions"))  # the user shifted the worker's mode
        self.assert_target(self.target())

    def test_resume_with_a_mode_restarts_the_idle_pane_and_removes_the_mismatch(self):
        self.rows(self.pane_row())
        self.native("api", "--permission-mode", "plan")
        self.transcript(self.sid(), mode_record("plan"))  # what the first pane wrote
        self.set_screen(IDLE)
        self.assert_withheld(self.target(), "mode-mismatch")
        self.rows(self.pane_row("%1", pid=777))
        out = self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions")
        self.assertEqual(lines(out, "STARTED")[0][3], "native")
        meta = self.meta()
        self.assertEqual(meta["permission_mode"], "bypassPermissions")
        panes = self.state()["panes"]
        self.assertEqual([p["id"] for p in panes], ["%1"])  # the old pane ended, the same session runs in a new one
        argv = self.argv(0)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--resume") + 1], meta["session_id"])
        self.assertEqual(argv[argv.index("--name") + 1], meta["agent_name"])
        self.assert_target(out, pid=777)  # resume printed it, the stale `plan` record before the restart is ignored
        self.assert_target(self.target(), pid=777)

    def test_resume_with_a_new_mode_waits_while_the_worker_is_busy(self):
        self.rows(self.pane_row())
        self.native("api", "--permission-mode", "plan")
        self.set_screen(BUSY)
        out = self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions", ok=False)
        self.assertIn("busy", out)
        self.assertEqual(self.meta()["permission_mode"], "plan")
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_resume_of_a_running_worker_without_a_new_mode_is_still_refused(self):
        self.rows(self.pane_row())
        self.native("api")
        self.set_screen(IDLE)
        self.assertIn("is running", self.worker("resume", "--name", "api", ok=False))
        self.assertIn("is running", self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions", ok=False))

    def test_the_printed_fix_runs_after_the_worker_was_shifted_to_another_mode(self):
        self.rows(self.pane_row())
        self.native("api")  # started bypass, master bypass
        self.set_screen(IDLE)
        self.transcript(self.sid(), mode_record("plan"))  # shift+tab in the worker: the flag in meta.json is stale now
        line = self.assert_withheld(self.target(), "mode-mismatch")
        fix = re.search(r"worker\.py (resume .*?) \(", line[-1]).group(1)  # the command as printed
        self.rows(self.pane_row("%1", pid=777))
        out = self.worker(*shlex.split(fix))
        self.assertEqual([p["id"] for p in self.state()["panes"]], ["%1"])
        self.assert_target(out, pid=777)

    def test_resume_never_takes_the_old_process_row_as_the_address(self):
        self.rows(self.pane_row())
        self.native("api", "--permission-mode", "plan")
        self.set_screen(IDLE)
        old = {"pid": 4242, "sessionId": self.sid(), "name": self.meta()["agent_name"], "status": "idle"}
        self.rows(old)  # the old process is still listed, the new one is not yet
        out = self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions")
        self.assertEqual(lines(out, "TARGET"), [], out)
        self.assertIn("NOTICE\tapi", out)

    def test_resume_with_a_new_mode_refuses_a_dialog_a_draft_or_background_work_unless_forced(self):
        self.rows(self.pane_row())
        self.native("api", "--permission-mode", "plan")
        for screen, word in ((TRUST, "dialog"), (TRUST_REAL, "dialog"), (HELD, "dialog"), ("done\n❯ half typed", "typed draft"),
                             ("done\n❯ \n  ⏵⏵ plan mode on (shift+tab to cycle) · 1 shell", "background work")):
            with self.subTest(word=word, screen=screen[:12]):
                self.set_screen(screen)
                out = self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions", ok=False)
                self.assertIn(word, out)
                self.assertEqual([p["id"] for p in self.state()["panes"]], ["%0"])  # nothing was killed
                self.assertEqual(self.meta()["permission_mode"], "plan")
        self.set_screen("done\n❯ half typed")
        self.assertIn("--force", out)
        self.rows(self.pane_row("%1", pid=777))
        self.worker("resume", "--name", "api", "--permission-mode", "bypassPermissions", "--force")
        self.assertEqual([p["id"] for p in self.state()["panes"]], ["%1"])


class WaitingTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.rows(self.pane_row())
        self.native("api")

    def test_a_held_message_dialog_is_found_and_target_withholds_the_address(self):
        self.rows(self.pane_row(status="waiting", waitingFor="permission prompt"))
        self.set_screen(HELD)
        out = self.target()
        line = self.assert_withheld(out, "held")
        self.assertIn("session=" + self.meta()["agent_name"], line)
        self.assertTrue(any(re.fullmatch(r"since=\d+s", f) for f in line), line)
        self.assertIn("worker.py viewer", line[-1])
        self.assertIn("5 min", line[-1])
        status = self.worker("status", "--name", "api")
        self.assertIn("held=yes", status)
        self.assertEqual(len(lines(status, "NEEDS_USER")), 1)  # the held line replaces the generic dialog line
        self.assertEqual(lines(status, "NEEDS_USER")[0][2], "held")

    def test_the_held_dialog_is_found_even_when_the_row_has_no_waiting_for(self):
        self.rows(self.pane_row(status="waiting"))
        self.set_screen(HELD)
        self.assert_withheld(self.target(), "held")

    def test_the_held_title_counts_only_in_the_dialog_at_the_bottom(self):
        self.rows(self.pane_row(status="waiting"))
        self.set_screen(QUOTED)  # the same words in the worker's output, no options under them
        self.assertEqual(lines(self.target(), "NEEDS_USER"), [])
        import worker_native
        self.assertEqual(worker_native.held_region(QUOTED.split("\n")[0] + "\n" + RULE + "\n" + PERMISSION), "")  # another box
        self.assertIn("Deny — drop it", worker_native.held_region(HELD))
        self.assertIn("Deliver it", worker_native.held_region(HELD_NUMBERED))
        self.assertEqual(worker_native.held_region(PERMISSION), "")  # a real permission prompt is not a held message

    def test_a_long_held_message_is_still_found(self):
        self.rows(self.pane_row(status="waiting", waitingFor="permission prompt"))
        self.set_screen(LONG_HELD)
        self.assert_withheld(self.target(), "held")

    def test_the_repo_settings_note_comes_only_from_the_dialog_itself(self):
        self.rows(self.pane_row(status="waiting"))
        self.set_screen("crossSessionInbound was mentioned earlier\n" + RULE + "\n" + HELD)
        self.assertNotIn("repo settings", self.assert_withheld(self.target(), "held")[-1])
        self.set_screen(HELD.replace("\n ❯ Deny", "\n repo settings hold this\n ❯ Deny"))
        self.assertIn("repo settings", self.assert_withheld(self.target(), "held")[-1])

    def test_a_held_pane_refuses_typing_into_it(self):
        self.set_screen(HELD)
        out = self.worker("send", "--name", "api", "--pane", "--text", "x", ok=False)
        self.assertIn("NEEDS_USER\tapi\theld", out)  # typing + Enter would pick the cursor option, Deny
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.set_screen(HELD_NUMBERED)
        self.assertIn("NEEDS_USER\tapi\theld", self.worker("send", "--name", "api", "--pane", "--text", "x", ok=False))

    def test_a_real_permission_prompt_is_a_permission_line_not_a_held_one(self):
        self.rows(self.pane_row(status="waiting", waitingFor="permission prompt"))
        self.set_screen(PERMISSION)
        out = self.target()
        self.assertEqual([l[2] for l in lines(out, "NEEDS_USER")], ["permission"], out)
        self.assertEqual(len(lines(out, "TARGET")), 1, out)

    def test_the_held_time_runs_from_the_first_sighting_and_resets(self):
        self.rows(self.pane_row(status="waiting"))
        self.set_screen(HELD)
        self.target()
        meta = self.meta()
        self.assertGreater(meta["held_since"], 0)
        self.set_screen(IDLE)
        self.rows(self.pane_row())
        self.assert_target(self.target())
        self.assertIsNone(self.meta()["held_since"])

    def test_waiting_on_its_own_permission_prompt_is_a_different_line(self):
        self.rows(self.pane_row(status="waiting", waitingFor="permission prompt"))
        self.set_screen(PERMISSION)
        status = self.worker("status", "--name", "api")
        found = [l for l in lines(status, "NEEDS_USER") if l[2] == "permission"]
        self.assertEqual(len(found), 1, status)
        self.assertEqual([l for l in lines(status, "NEEDS_USER") if l[2] == "held"], [])
        self.assertIn("held=no", status)
        out = self.target()  # not a blocked delivery: the address stays, the user is told
        self.assertEqual(self.assert_target(out)["agent"], "waiting")
        self.assertEqual(len([l for l in lines(out, "NEEDS_USER") if l[2] == "permission"]), 1)

    def test_a_waiting_row_without_waiting_for_does_not_crash(self):
        self.rows(self.pane_row(status="waiting"))
        self.set_screen(IDLE)
        out = self.target()
        self.assertEqual(self.assert_target(out)["agent"], "waiting")
        self.assertEqual(lines(out, "NEEDS_USER"), [])
        self.assertIn("NATIVE\tapi\tagent=waiting", self.worker("status", "--name", "api"))

    def test_agent_busy_is_shown_for_the_master_to_wait(self):
        self.rows(self.pane_row(status="busy"))
        self.assertEqual(self.assert_target(self.target())["agent"], "busy")

    def test_a_dropped_message_shows_as_an_old_last_peer(self):
        self.set_screen(IDLE)
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript(self.sid(), {"type": "user", "isMeta": True, "turnOrigin": "peer", "origin": {"kind": "peer"},
                                     "timestamp": old, "message": {"role": "user", "content": "earlier follow-up"}})
        status = lines(self.worker("status", "--name", "api"), "NATIVE")[0]
        age = int(next(f for f in status if f.startswith("last_peer=")).split("=")[1].rstrip("s"))
        self.assertGreaterEqual(age, 1200)
        fields = self.assert_target(self.target())  # target re-checks and prints the age too, still a valid TARGET
        self.assertGreaterEqual(int(fields["last_peer"][:-1]), 1200)

    def test_no_peer_message_yet_is_a_dash(self):
        self.assertEqual(self.assert_target(self.target())["last_peer"], "-")


class TargetErrorTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.rows(self.pane_row())
        self.native("api")
        self.set_screen(IDLE)

    def test_one_row_gives_its_exact_socket(self):
        self.rows(self.pane_row(pid=31337), {"pid": 1, "sessionId": "other", "name": "user-session", "status": "idle"})
        self.assertEqual(self.assert_target(self.target(), pid=31337)["agent"], "idle")

    def test_the_pid_is_read_again_each_time_after_a_restart(self):
        self.assert_target(self.target(), pid=4242)
        self.rows(self.pane_row(pid=5151))
        self.assert_target(self.target(), pid=5151)
        self.assertEqual(self.meta()["pid"], 5151)

    def test_no_row_is_an_error(self):
        self.rows({"pid": 1, "sessionId": "other", "name": "x", "status": "idle"})
        self.assertIn("ERROR\tno row for session", self.target(ok=False))
        self.rows()
        self.assertIn("ERROR\tno row", self.target(ok=False))

    def test_a_name_alone_never_gives_an_address_only_the_session_id_does(self):
        # Another live session that carries the worker's name (a user's rename, a clash) must not become the target.
        self.rows({"pid": 7, "sessionId": "someone-else", "name": self.meta()["agent_name"], "status": "idle"})
        out = self.target(ok=False)
        self.assertIn("ERROR\tno row for session", out)
        self.assertNotIn("to=", out)

    def test_claude_agents_failing_is_an_error_not_a_guess(self):
        os.remove(self.agents_file)
        self.assertIn("ERROR\t`claude agents --json` failed", self.target(ok=False))

    def test_two_rows_for_the_session_or_a_second_session_with_the_name_are_an_error(self):
        mine = self.pane_row()
        self.rows(mine, self.pane_row(pid=9999))
        self.assertIn("ERROR\ttwo live rows", self.target(ok=False))
        self.rows(mine, {"pid": 7, "sessionId": "someone-else", "name": self.meta()["agent_name"], "status": "idle"})
        out = self.target(ok=False)
        self.assertIn("ERROR\ttwo live rows", out)
        self.assertNotIn("to=", out)

    def test_a_dead_gone_stopped_or_dialog_pane_is_an_error(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        self.assertIn("is dead", self.target(ok=False))
        self.edit(panes=[])
        self.assertIn("is gone", self.target(ok=False))
        self.edit(panes=[])
        self.worker("stop", "--name", "api")
        self.assertIn("is stopped", self.target(ok=False))

    def test_a_dialog_pane_is_an_error_with_needs_user(self):
        self.set_screen(TRUST)
        out = self.target(ok=False)
        self.assertIn("NEEDS_USER\tapi\tdialog", out)
        self.assertIn("ERROR", out)
        self.assertNotIn("to=", out)

    def test_a_worker_of_another_focus_is_refused(self):
        self.create("ios", me=B)
        out = self.worker("target", "--name", "api", me=B, ok=False)
        self.assertIn("belongs to focus", out)
        self.assertNotIn("to=", out)

    def test_an_unknown_name_and_a_tmux_worker_are_errors(self):
        self.assertIn("no such worker", self.target("nope", ok=False))
        self.worker("start", "--name", "plain", "--cwd", self.repo, "--brief", "-", "--backend", "tmux",
                    "--viewer", "none", stdin="x")
        self.assertIn("not a native worker", self.target("plain", ok=False))


class SendAndLedgerTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.rows(self.pane_row())
        self.native("api")
        self.set_screen(IDLE)
        self.edit(submit_screen=BUSY)

    def test_send_without_pane_points_at_sendmessage_and_types_nothing(self):
        out = self.worker("send", "--name", "api", "--text", "next step", ok=False)
        self.assertIn("SendMessage", out)
        self.assertIn("worker.py target --name api", out)
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.assertNotIn(bridge_common.echo_hash("next step"), self.read("workers", "api", "sent.jsonl"))

    def test_send_pane_types_into_the_pane_and_keeps_the_ledger(self):
        out = self.worker("send", "--name", "api", "--pane", "--text", "next step")
        self.assertIn("SENT\tapi", out)
        self.assertEqual(self.pane()["submitted"][-1], "next step")
        self.assertIn(bridge_common.echo_hash("next step"), self.read("workers", "api", "sent.jsonl"))
        self.assertIn("ERROR\tbusy", self.worker("send", "--name", "api", "--pane", "--text", "again", ok=False))

    def test_a_buffered_brief_is_released_without_pane(self):
        self.edit(initial_screen=TRUST)
        self.native("held", brief="wait for me")  # the folder-trust dialog: the brief waits in tmux's memory
        self.set_screen(IDLE, 1)
        self.assertIn("SENT\theld", self.worker("send", "--name", "held", "--buffered"))
        self.assertEqual(self.pane(1)["submitted"][-1], "wait for me")

    def test_stop_ends_the_allowlist_entry(self):
        out = self.worker("stop", "--name", "api")
        self.assertIn("WORKER_STOPPED\tapi", out)
        self.assertTrue(self.meta()["stopped"])
        self.assertEqual(self.record(self.fid)["workers"], [])


class EndedTest(NativeCase):
    def prune(self):
        sessions = os.path.join(self._tmp.name, "sessions.json")
        with open(sessions, "w") as f:
            f.write("[]")
        return self.focus("prune", "--sessions", sessions, me=A, extra_env=self.env)

    def age(self, name):
        for root, _, names in os.walk(self.path("workers", name)):
            for n in names:
                os.utime(os.path.join(root, n), (1, 1))

    def test_a_native_worker_is_ended_by_its_pane_not_by_a_pid(self):
        self.rows(self.pane_row())
        self.native("live")
        self.set_screen(IDLE)
        meta_path = self.path("workers", "live", "meta.json")
        meta = self.meta("live")
        meta.pop("pid", None)  # no pid recorded: that is not "ended"
        with open(meta_path, "w") as f:
            json.dump(meta, f)
        self.age("live")
        self.assertNotIn("PRUNED", self.prune())
        self.assertEqual(len(self.record(self.fid)["workers"]), 1)
        self.edit(panes=[])  # the pane is gone: now it is ended
        self.age("live")
        self.assertIn("PRUNED\tcli_" + self.sid("live"), self.prune())


class RoutingTest(NativeCase):
    def load_inbox(self):
        spec = importlib.util.spec_from_file_location("bridge_inbox", os.path.join(SKILL, "bridge-inbox.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_peer_message_is_not_a_user_message_but_a_human_one_is(self):
        inbox = self.load_inbox()
        peer = {"type": "user", "isMeta": True, "turnOrigin": "peer", "origin": {"kind": "peer", "from": "uds:/tmp/cc-socks/1.sock"},
                "message": {"role": "user", "content": "from the master"}}
        self.assertIsNone(inbox.user_text(peer))
        self.assertIsNone(inbox.user_text({**peer, "isMeta": False}))  # the origin alone also keeps it out
        no_turn_origin = {k: v for k, v in peer.items() if k not in ("turnOrigin", "isMeta")}
        self.assertIsNone(inbox.user_text(no_turn_origin))
        human = {"type": "user", "turnOrigin": "human", "message": {"role": "user", "content": "use blue"}}
        self.assertEqual(inbox.user_text(human), "use blue")

    def test_a_stop_of_a_native_worker_reaches_its_focus_as_its_stop(self):
        self.rows(self.pane_row())
        self.native("api")
        sid = self.sid()
        self.tool("bridge-inbox.py", "register", "--notes", self.notes, me=A)
        data = {"session_id": sid, "cwd": self.repo, "last_assistant_message": "PR opened"}
        self.tool("bridge-inbox.py", "hook", me=None, cli=sid, stdin=json.dumps(data))
        event, = self.inbox(self.fid)
        self.assertEqual((event["type"], event["host"], event["text"]), ("stop", "cli_" + sid, "PR opened"))

    def test_a_pane_that_ended_reaches_the_owner_for_a_native_worker_too(self):
        self.rows(self.pane_row())
        self.native("api")
        r = self.run_script("worker.py", ["_died", "--pane", "%0", "--status=1"], me=None, extra_env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))  # a hook: never output, never a failure
        events = self.inbox(self.fid)
        self.assertEqual([e["text"] for e in events], ["[pane ended, exit status 1]"])


class HintTest(unittest.TestCase):
    def test_target_and_every_needs_user_reason_have_a_do_hint(self):
        hints = bridge_common.DO
        self.assertIn("exactly `to=`", hints["TARGET"])
        for word in ("held", "mode-mismatch", "mode-unknown", "permission", "dialog", "GitLab"):
            self.assertIn(word, hints["NEEDS_USER"])
        self.assertEqual(sorted(k for k in hints if k == "NEEDS_USER"), ["NEEDS_USER"])


class StatusTest(NativeCase):
    def test_status_adds_the_native_line_with_both_classes(self):
        self.rows(self.pane_row())
        self.native("api")
        self.set_screen(IDLE)
        status = self.worker("status", "--name", "api")
        self.assertEqual(lines(status, "CLI_WORKER")[0][3], "native")
        native = lines(status, "NATIVE")[0]
        self.assertEqual(native[1:4], ["api", "agent=idle", "class=bypass/bypass"])
        self.assertIn("held=no", native)
        self.master("auto")
        self.assertIn("class=prompting/bypass", self.worker("status", "--name", "api"))

    def test_status_of_a_gone_native_worker_has_no_native_line(self):
        self.rows(self.pane_row())
        self.native("api")
        self.edit(panes=[])
        out = self.worker("status", "--name", "api")
        self.assertIn("PANE_GONE\tapi\tgone", out)
        self.assertEqual(lines(out, "NATIVE"), [])


if __name__ == "__main__":
    unittest.main()
