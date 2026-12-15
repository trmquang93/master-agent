"""worker.py with the tmux backend, on fake tmux and fake osascript: what is passed to tmux, when, and what the
master gets back. Nothing here starts a real tmux server, claude or iTerm."""
import json
import os
import shlex
import sys
import time
import unittest

from helpers import A, SKILL, ProjectCase, lines

import bridge_common  # noqa: E402 (helpers puts the skill folder on sys.path)

PY = shlex.quote(sys.executable)
FAKE_TMUX = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_tmux.py'))}"
FAKE_OSA = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_osascript.py'))}"
BUSY = "Working...\nesc to interrupt\n"
IDLE = "done\n❯ "
TRUST = "Is this a project you created or one you trust?\n❯ 1. Yes, I trust this folder\n  2. No, exit"


class TmuxCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.fid = self.create("web", me=A)
        self.state_file = os.path.join(self._tmp.name, "tmux.json")
        self.osa_log = os.path.join(self._tmp.name, "osa.log")
        self.env = {"BRIDGE_TMUX": FAKE_TMUX, "FAKE_TMUX_STATE": self.state_file, "BRIDGE_OSASCRIPT": FAKE_OSA,
                    "FAKE_OSA_LOG": self.osa_log, "BRIDGE_CLAUDE": "claude-stub", "BRIDGE_TMUX_PAUSE": "0",
                    "BRIDGE_TMUX_SUBMIT_S": "0.3", "BRIDGE_TMUX_READY_S": "2", "BRIDGE_TMUX_BUSY_S": "0",
                    "BRIDGE_TMUX_FILE_S": "0", "FAKE_TMUX_WATCH": self.path("focus", self.fid, "focus.json")}

    def worker(self, *args, ok=True, stdin="", env=None):
        r = self.run_script("worker.py", list(args) + ["--notes", self.notes], me=A, stdin=stdin,
                            extra_env={**self.env, **(env or {})}, timeout=60)
        self.assertEqual(r.returncode, 0 if ok else 2, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def state(self):
        if not os.path.exists(self.state_file):
            return {}  # fake_tmux fills in its defaults
        with open(self.state_file) as f:
            return json.load(f)

    def edit(self, **fields):
        state = self.state()
        state.update(fields)
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def pane(self, index=0):
        return self.state()["panes"][index]

    def set_screen(self, text, index=0):
        state = self.state()
        state["panes"][index]["screen"] = text
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def start(self, name="api", brief="the brief", *extra, viewer="none"):
        extra = list(extra) + ([] if "--viewer" in extra else ["--viewer", viewer])
        out = self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin=brief)
        return lines(out, "STARTED")[0]

    def meta(self, name="api"):
        return self.data("workers", name, "meta.json")

    def transcript(self, sid, *records):
        path = os.path.join(self._tmp.name, ".claude", "projects", "p", sid + ".jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def says(self, text, stop="end_turn"):
        return {"type": "assistant", "message": {"role": "assistant", "stop_reason": stop,
                                                 "content": [{"type": "text", "text": text}]}}

    def calls(self, command):
        return [c for c in self.state()["log"] if command in c["argv"]]


class StartTest(TmuxCase):
    def test_start_runs_claude_in_a_pane_in_the_folder_and_types_the_brief(self):
        started = self.start("api", "line one\nline two", "--model", "haiku")
        self.assertEqual(started[1:3][0], "api")
        sid, pane = started[2], started[4]
        self.assertEqual((started[3], pane), ("tmux", "%0"))
        p = self.pane()
        self.assertEqual(p["cwd"], self.repo)
        self.assertEqual(p["session"], "bridge-" + self.fid)
        argv = shlex.split(p["command"])
        self.assertEqual(argv[0], "env")
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        self.assertEqual((p["opts"]["@worker"], p["opts"]["@notes"], p["title"]), ("api", self.notes, "api"))
        self.assertEqual(p["submitted"], ["line one\nline two"])
        meta = self.meta()
        self.assertEqual((meta["backend"], meta["pane"], meta["session_id"], meta["cwd"]), ("tmux", "%0", sid, self.repo))

    def test_the_brief_never_goes_through_argv_or_send_keys_only_stdin(self):
        brief = "secret-ish; -rf `x` $HOME\n/leading slash\n!bang\ttab ü"
        self.start("api", brief)
        log = self.state()["log"]
        self.assertFalse([c for c in log if "secret-ish" in " ".join(c["argv"])])
        self.assertEqual([c["stdin"] for c in log if "load-buffer" in c["argv"]], [brief])
        self.assertEqual(self.calls("send-keys")[0]["argv"][-1], "Enter")
        for root, _, names in os.walk(self.path("workers")):  # no file holds it
            for name in names:
                with open(os.path.join(root, name)) as f:
                    self.assertNotIn("secret-ish", f.read(), name)
        paste = self.calls("paste-buffer")[0]["argv"]
        self.assertIn("-p", paste)  # bracketed: its newlines stay one message

    def test_the_worker_is_registered_as_cli_id_before_the_brief_is_pasted(self):
        # Regression: it was recorded by its raw session id, which the Stop hook's host (`cli_<id>`) never matches.
        sid = self.start()[2]
        self.assertEqual([(w["id"], w["name"]) for w in self.record(self.fid)["workers"]], [("cli_" + sid, "api")])
        self.assertIn("cli_" + sid, self.calls("paste-buffer")[0]["watch"])

    def test_the_masters_identity_is_scrubbed_from_tmux_and_from_the_pane_command(self):
        # Regression: a pane inherits the server's env; the master's host id would become the worker's `host`.
        self.start()
        command = shlex.split(self.pane()["command"])
        for name in bridge_common.SCRUB_ENV:
            self.assertEqual(command[command.index(name) - 1], "-u", name)
        self.assertTrue(self.state()["log"])
        self.assertEqual([c["argv"][0] for c in self.state()["log"] if c["leak"]], [])

    def test_server_options_and_the_pane_died_hook(self):
        self.start()
        state = self.state()
        self.assertEqual((state["options"]["exit-empty"], state["options"]["remain-on-exit"]), ("off", "on"))
        hook = state["hooks"]["pane-died"]
        self.assertIn("worker.py", hook)
        self.assertIn("_died", hook)
        self.assertIn("#{pane_id}", hook)

    def test_four_panes_per_window_then_a_new_window(self):
        for i in range(5):
            self.start(f"w{i}")
        panes = self.state()["panes"]
        self.assertEqual([p["window"] for p in panes], ["@0"] * 4 + ["@1"])
        self.assertEqual({p["session"] for p in panes}, {"bridge-" + self.fid})
        self.assertEqual([p["id"] for p in panes], ["%0", "%1", "%2", "%3", "%4"])

    def test_a_shell_window_iterm_added_to_the_session_never_gets_a_worker(self):
        self.start("w0")
        state = self.state()
        state["panes"].append({"id": "%9", "session": "bridge-" + self.fid, "window": "@9", "cwd": "", "command": "bash",
                               "name": None, "screen": "$ ", "input": "", "submitted": [], "opts": {}, "dead": False,
                               "dead_status": 0, "title": ""})
        self.edit(panes=state["panes"], n_pane=10)
        for i in range(1, 5):
            self.start(f"w{i}")
        workers = [p for p in self.state()["panes"] if p["opts"].get("@worker")]
        self.assertNotIn("@9", [p["window"] for p in workers])
        self.assertEqual(sorted(p["window"] for p in workers), ["@0", "@0", "@0", "@0", "@1"])

    def test_a_running_name_is_refused_and_a_stopped_one_may_be_reused(self):
        self.start()
        self.assertIn("is running", self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-",
                                                "--viewer", "none", stdin="again", ok=False))
        self.worker("stop", "--name", "api")
        self.assertNotEqual(self.start("api", "fresh")[2], "")
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_a_trust_dialog_is_never_answered_and_the_brief_waits_in_tmux(self):
        self.edit(initial_screen=TRUST)
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="B")
        self.assertEqual(lines(out, "NEEDS_USER")[0][1:], ["api", "dialog"])
        self.assertIn("do NEEDS_USER:", out)
        state = self.state()
        self.assertEqual(state["panes"][0]["submitted"], [])
        self.assertEqual(self.calls("send-keys"), [])  # not even a key
        self.assertEqual(state["buffers"], {"brief-api": "B"})
        self.assertIn("ERROR", self.worker("send", "--name", "api", "--text", "x", ok=False))
        self.set_screen("❯ ")  # the user answered in the pane
        self.edit(submit_screen=BUSY)
        self.assertIn("SENT", self.worker("send", "--name", "api", "--buffered"))
        self.assertEqual(self.pane()["submitted"], ["B"])

    def test_tmux_missing_falls_back_to_headless_with_a_notice_and_an_explicit_tmux_is_an_error(self):
        env = {"BRIDGE_TMUX": "/nonexistent/tmux", "BRIDGE_CLAUDE": f"{PY} {os.path.join(SKILL, 'tests', 'fake_claude.py')}"}
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", stdin="x", env=env)
        self.assertIn("NOTICE\ttmux not found", out)
        self.assertEqual(self.meta()["backend"], "headless")
        self.worker("stop", "--name", "api", env=env)
        self.assertIn("tmux not found", self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-",
                                                    "--backend", "tmux", stdin="x", env=env, ok=False))

    def test_resume_of_a_headless_worker_is_start_resume_and_needs_the_brief(self):
        env = {"BRIDGE_TMUX": "/nonexistent/tmux", "BRIDGE_CLAUDE": f"{PY} {os.path.join(SKILL, 'tests', 'fake_claude.py')}"}
        sid = lines(self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", stdin="x", env=env),
                    "STARTED")[0][2]
        self.worker("stop", "--name", "api", env=env)
        self.assertIn("--brief", self.worker("resume", "--name", "api", env=env, ok=False))
        out = self.worker("resume", "--name", "api", "--brief", "-", stdin="back", env=env)
        self.assertEqual(lines(out, "STARTED")[0][2], sid)
        self.assertEqual(self.meta()["backend"], "headless")
        self.worker("stop", "--name", "api", env=env)

    def test_a_bad_cwd_is_refused_before_anything_runs(self):
        self.worker("start", "--name", "api", "--cwd", "relative", "--brief", "-", stdin="x", ok=False)
        self.assertEqual(self.state()["log"] if os.path.exists(self.state_file) else [], [])


class SendTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.set_screen(IDLE)
        self.edit(submit_screen=BUSY)

    def send(self, *args, ok=True, **kw):
        return self.worker("send", "--name", "api", *args, ok=ok, **kw)

    def test_an_idle_worker_gets_the_text_through_a_bracketed_paste(self):
        self.assertIn("SENT\tapi", self.send("--text", "second; -x"))
        self.assertEqual(self.pane()["submitted"][-1], "second; -x")
        self.assertFalse([c for c in self.state()["log"] if "second" in " ".join(c["argv"])])
        self.assertIn("-p", self.calls("paste-buffer")[-1]["argv"])

    def test_a_busy_worker_refuses_send_unless_queue(self):
        # Regression: a message typed into a working pane joins the running turn: one Stop, one mixed answer.
        self.send("--text", "first")
        self.assertEqual(self.pane()["screen"], BUSY)
        refused = self.send("--text", "second", ok=False)
        self.assertIn("ERROR\tbusy", refused)
        self.assertIn("--queue", refused)
        self.assertEqual(self.pane()["submitted"].count("second"), 0)
        self.assertIn("SENT", self.send("--text", "second", "--queue"))
        self.assertEqual(self.pane()["submitted"][-1], "second")

    def test_a_send_a_moment_ago_counts_as_busy_before_the_screen_repaints(self):
        self.send("--text", "first")
        self.set_screen(IDLE)  # the pane looks idle again (or has not repainted yet)
        self.assertIn("ERROR\tbusy", self.send("--text", "second", ok=False, env={"BRIDGE_TMUX_BUSY_S": "60"}))

    def test_text_from_stdin_and_empty_text(self):
        self.send(stdin="from\nstdin")
        self.assertEqual(self.pane()["submitted"][-1], "from\nstdin")
        self.send("--text", "  ", ok=False)

    def test_a_slash_or_bang_line_is_refused_unless_raw(self):
        self.assertIn("ERROR", self.send("--text", "/clear", ok=False))
        self.assertIn("ERROR", self.send("--text", "!rm -rf x", ok=False))
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.assertIn("SENT", self.send("--text", "/clear", "--raw"))
        self.set_screen(IDLE)
        self.assertIn("SENT", self.send("--text", "see /etc/hosts"))  # a slash inside is just text

    def test_the_tool_records_what_it_typed_so_it_is_not_returned_as_user_msg(self):
        self.send("--text", "PONG-1")
        ledger = [json.loads(l)["h"] for l in self.read("workers", "api", "sent.jsonl").splitlines()]
        self.assertEqual(ledger, [bridge_common.echo_hash("the brief"), bridge_common.echo_hash("PONG-1")])
        self.assertNotIn("PONG-1", self.read("workers", "api", "sent.jsonl"))  # hashes only
        self.assertEqual(oct(os.stat(self.path("workers", "api", "sent.jsonl")).st_mode & 0o777), "0o600")

    def test_a_refused_send_is_not_recorded(self):
        self.send("--text", "first")
        self.send("--text", "second", ok=False)
        self.assertEqual(len(self.read("workers", "api", "sent.jsonl").splitlines()), 2)  # brief, first

    def test_a_pane_that_never_starts_the_turn_is_an_error_after_one_more_enter(self):
        self.edit(submit_screen=None)
        self.set_screen(IDLE)
        self.assertIn("ERROR\tnot_submitted", self.send("--text", "hello", ok=False))
        self.assertEqual(len(self.calls("send-keys")), 1 + 2)  # the brief's Enter, then this one and the retry

    def test_a_transcript_that_moved_proves_the_submit(self):
        self.edit(submit_screen=None)
        self.set_screen(IDLE)
        self.transcript(self.meta()["session_id"], {"type": "user"})
        before = os.path.getsize(os.path.join(self._tmp.name, ".claude", "projects", "p", self.meta()["session_id"] + ".jsonl"))
        self.assertGreater(before, 0)
        self.assertIn("ERROR\tnot_submitted", self.send("--text", "hello", ok=False))  # nothing grew after the paste

    def test_dead_gone_and_stopped_workers_refuse_send_and_name_resume(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        refused = self.send("--text", "x", ok=False)
        self.assertIn("is dead", refused)
        self.assertIn("worker.py resume --name api", refused)
        self.edit(panes=[])
        self.assertIn("is gone", self.send("--text", "x", ok=False))

    def test_a_dialog_refuses_send_with_needs_user(self):
        self.set_screen(TRUST)
        out = self.send("--text", "x", ok=False)
        self.assertIn("NEEDS_USER\tapi\tdialog", out)


class ReadWaitStatusTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.sid = self.start()[2]
        self.set_screen(IDLE)

    def test_read_shows_the_screen_with_secrets_redacted(self):
        self.set_screen("hello\npassword=hunter2hunter2\n❯ ")
        out = self.worker("read", "--name", "api")
        screen = [l[2] for l in lines(out, "SCREEN")]
        self.assertIn("hello", screen)
        self.assertNotIn("hunter2", out)
        self.assertIn("[redacted]", out)
        self.assertEqual(lines(out, "READ")[0][:3], ["READ", "api", "alive"])

    def test_read_history_is_the_transcript_once(self):
        self.transcript(self.sid, {"type": "user", "message": {"content": "hi"}}, self.says("answer one"))
        first = self.worker("read", "--name", "api", "--history")
        self.assertEqual(lines(first, "TEXT")[0][1:], ["api", "answer one"])
        again = self.worker("read", "--name", "api", "--history")
        self.assertEqual(lines(again, "TEXT"), [])
        self.assertEqual(len(lines(self.worker("read", "--name", "api", "--all"), "TEXT")), 1)

    def test_wait_returns_the_turn_that_ended_once(self):
        self.transcript(self.sid, {"type": "user"}, {"type": "assistant", "message": {"stop_reason": "tool_use", "content": []}})
        self.assertEqual(lines(self.worker("wait", "--name", "api", "--timeout", "1"), "TIMEOUT")[0][:2], ["TIMEOUT", "api"])
        self.transcript(self.sid, self.says("all done\nline two"), {"type": "system", "subtype": "stop_hook_summary"})
        out = self.worker("wait", "--name", "api", "--timeout", "5")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "false", "all done\\nline two"])
        self.assertIn("do RESULT:", out)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "1"))  # the trailing records are not a turn

    def test_wait_does_not_return_while_the_pane_is_still_working(self):
        self.transcript(self.sid, self.says("partial"))
        self.set_screen(BUSY)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "1"))
        self.set_screen(IDLE)
        self.assertIn("RESULT", self.worker("wait", "--name", "api", "--timeout", "5"))

    def test_wait_reports_a_dead_pane_and_a_dialog(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        self.assertIn("is dead", self.worker("wait", "--name", "api", "--timeout", "2", ok=False))
        state["panes"][0].update(dead=False, screen=TRUST)
        self.edit(panes=state["panes"])
        self.assertIn("NEEDS_USER", self.worker("wait", "--name", "api", "--timeout", "2"))

    def test_status_names_every_state(self):
        def status():
            return lines(self.worker("status"), "CLI_WORKER")[0]
        row = status()
        self.assertEqual(row[:6], ["CLI_WORKER", "api", "alive", "tmux", "%0", self.repo])
        self.assertEqual((row[6], row[7]), (self.sid, "busy=no"))
        self.set_screen(BUSY)
        self.assertEqual(status()[7], "busy=yes")
        self.set_screen(TRUST)
        self.assertEqual(status()[2], "dialog")
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        out = self.worker("status", "--name", "api")
        self.assertEqual(status()[2], "dead")
        self.assertEqual(lines(out, "PANE_GONE")[0], ["PANE_GONE", "api", "dead"])
        self.assertIn("do PANE_GONE:", out)
        self.edit(panes=[])
        self.assertEqual(status()[2], "gone")

    def test_a_pane_with_another_worker_name_is_not_this_worker(self):
        state = self.state()
        state["panes"][0]["opts"]["@worker"] = "someone-else"  # the server restarted and reused %0
        self.edit(panes=state["panes"])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "gone")


class ResumeStopTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.sid = self.start()[2]

    def test_stop_kills_the_pane_and_keeps_the_session_for_resume(self):
        out = self.worker("stop", "--name", "api")
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1:], ["api", self.sid])
        self.assertEqual(self.state()["panes"], [])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "stopped")
        self.assertIn("ERROR", self.worker("send", "--name", "api", "--text", "x", ok=False))
        self.edit(initial_screen="❯ ", submit_screen=BUSY)
        started = lines(self.worker("resume", "--name", "api", "--brief", "-", stdin="welcome back"), "STARTED")[0]
        self.assertEqual(started[2], self.sid)
        argv = shlex.split(self.pane()["command"])
        self.assertEqual(argv[argv.index("--resume") + 1], self.sid)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(self.pane()["submitted"], ["welcome back"])
        self.assertEqual([w["id"] for w in self.record(self.fid)["workers"]], ["cli_" + self.sid])
        self.assertFalse(self.meta()["stopped"])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")

    def test_a_dead_pane_is_respawned_in_place(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        self.worker("resume", "--name", "api")
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(self.calls("respawn-pane")[0]["argv"][:3], ["respawn-pane", "-k", "-t"])
        self.assertFalse(self.pane()["dead"])
        self.assertEqual(self.meta()["pane"], "%0")

    def test_a_running_worker_is_not_resumed(self):
        self.assertIn("is running", self.worker("resume", "--name", "api", ok=False))

    def test_attach_is_for_headless_workers(self):
        self.assertIn("worker.py viewer", self.worker("attach", "--name", "api", ok=False))


class ViewerTest(TmuxCase):
    def osa(self):
        if not os.path.exists(self.osa_log):
            return []
        with open(self.osa_log) as f:
            return [json.loads(l) for l in f]

    def test_the_first_start_opens_an_iterm_window_with_native_splits_and_the_second_does_not(self):
        out = self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x")
        opened, = lines(out, "VIEWER_OPENED")
        self.assertIn("-CC attach -t bridge-" + self.fid, opened[2])
        script, = self.osa()
        self.assertIn('tell application "iTerm" to create window with default profile command', script)
        self.assertIn("-CC attach -t bridge-" + self.fid, script)
        self.assertIn("do VIEWER_OPENED:", out)
        second = self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-", stdin="x")
        self.assertEqual(lines(second, "VIEWER_ATTACHED")[0][1], "bridge-" + self.fid)
        self.assertEqual(len(self.osa()), 1)

    def test_a_failed_viewer_never_stops_the_worker(self):
        out = self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x",
                          env={"FAKE_OSA_MODE": "denied"})
        failed, = lines(out, "VIEWER_FAILED")
        self.assertIn("-1743", failed[1])
        self.assertIn("-CC attach -t bridge-" + self.fid, failed[2])  # the command the user can run
        self.assertEqual(len(lines(out, "STARTED")), 1)
        self.assertEqual(self.pane()["submitted"], ["x"])
        out = self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-", stdin="x",
                          env={"BRIDGE_OSASCRIPT": "/nonexistent/osascript"})
        self.assertIn("VIEWER_FAILED", out)

    def test_viewer_none_and_plain(self):
        self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
        self.assertEqual(self.osa(), [])
        self.worker("viewer", "--viewer", "plain")
        script, = self.osa()
        self.assertIn("attach -t bridge-" + self.fid, script)
        self.assertNotIn("-CC", script)

    def test_detach_closes_the_viewer_and_leaves_the_workers(self):
        self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x")
        self.assertEqual(len(self.state()["clients"]), 1)
        out = self.worker("viewer", "--detach")
        self.assertIn("VIEWER_DETACHED", out)
        self.assertEqual(self.state()["clients"], [])
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")


class PaneDiedTest(TmuxCase):
    def died(self, *args, name="api"):
        r = self.run_script("worker.py", ["_died", "--notes", self.notes, "--name", name, *args], me=None,
                            extra_env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))  # a hook: never output, never a failure

    def test_a_pane_that_ended_reaches_the_owner_as_a_stop(self):
        sid = self.start()[2]
        self.died("--pane", "%0", "--status", "3")
        event, = self.inbox(self.fid)
        self.assertEqual((event["type"], event["host"], event["session"]), ("stop", "cli_" + sid, sid))
        self.assertEqual(event["text"], "[pane ended, exit status 3]")
        self.assertEqual(event["cwd"], self.repo)
        out = self.tool("bridge-inbox.py", "watch", "--once", "--notes", self.notes, me=A, extra_env={"BRIDGE_DEBOUNCE": "0"})
        self.assertEqual(lines(out, "STOPPED")[0][2:3], ["cli_" + sid])
        self.assertIn("pane ended", out)

    def test_a_stopped_worker_a_stale_pane_and_a_foreign_pane_say_nothing(self):
        self.start()
        self.died("--pane", "%7", "--status", "0")  # another pane
        self.died("--pane", "%0", "--status", "0", name="nobody")
        self.worker("stop", "--name", "api")
        self.died("--pane", "%0", "--status", "0")
        self.assertEqual(self.inbox(self.fid), [])


if __name__ == "__main__":
    unittest.main()
