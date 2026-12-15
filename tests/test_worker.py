"""worker.py: CLI workers are real claude processes in the project's folder, talked to through a fifo."""
import json
import os
import shlex
import stat
import subprocess
import sys
import time
import unittest

from helpers import A, SKILL, ProjectCase, lines

FAKE = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_claude.py'))}"


class WorkerCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.log = os.path.join(self._tmp.name, "fake.log")
        self.fid = self.create("web", me=A)
        self.addCleanup(self.stop_all)

    def worker(self, *args, ok=True, stdin="", **kw):
        env = {"BRIDGE_CLAUDE": FAKE, "FAKE_CLAUDE_LOG": self.log}
        r = self.run_script("worker.py", list(args) + ["--notes", self.notes], me=A, stdin=stdin, extra_env=env,
                            timeout=60, **kw)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def start(self, name="api", brief="the brief", *extra):
        out = self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin=brief)
        return lines(out, "STARTED")[0]

    def stop_all(self):
        root = self.path("workers")
        for name in os.listdir(root) if os.path.isdir(root) else []:
            meta = self.data("workers", name, "meta.json")
            try:
                os.killpg(meta["pid"], 9)
            except (OSError, ProcessLookupError):
                pass

    def pid(self, name="api"):
        return self.data("workers", name, "meta.json")["pid"]


class WorkerTest(WorkerCase):
    def test_start_prints_started_and_registers_the_worker_as_cli_id_the_hooks_report(self):
        # Regression: the worker was recorded by its raw session id, but its Stop hook reports `cli_<id>`: never routed.
        started = self.start()
        self.assertEqual(started[1], "api")
        self.assertTrue(started[2].startswith("fake-"))
        self.assertEqual(int(started[3]), self.pid())
        workers = self.record(self.fid)["workers"]
        self.assertEqual([(w["id"], w["name"]) for w in workers], [("cli_" + started[2], "api")])

    def test_worker_runs_in_the_project_folder_without_the_masters_ids_and_with_bypass_permissions(self):
        self.start("api", "x", "--model", "haiku")
        with open(self.log) as f:
            logged = json.loads(f.readline())
        self.assertEqual(os.path.realpath(logged["cwd"]), self.repo)
        self.assertEqual(logged["leak"], [])  # the master's ids (and the rest of bridge_common.SCRUB_ENV) never reach it
        argv = logged["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        self.assertNotIn("--resume", argv)

    def test_permission_mode_can_be_overridden_and_resume_is_passed(self):
        self.start("api", "x", "--permission-mode", "acceptEdits", "--resume", "old-session-1")
        with open(self.log) as f:
            argv = json.loads(f.readline())["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(argv[argv.index("--resume") + 1], "old-session-1")

    def test_the_brief_goes_through_stdin_not_a_file(self):
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "brief.md", stdin="x", ok=False)
        self.start(brief="line one\nline two")
        out = self.worker("wait", "--name", "api")
        self.assertIn("line2: line one\\nline two", lines(out, "RESULT")[0][3])
        self.assertFalse([f for f in os.listdir(self.path("workers", "api")) if f not in
                          ("in", "out.jsonl", "err", "pid", "meta.json", "meta.lock")])

    def test_send_then_wait_returns_the_second_turn(self):
        self.start()
        first = lines(self.worker("wait", "--name", "api"), "RESULT")[0]
        self.assertEqual(first[:3], ["RESULT", "api", "false"])
        self.assertTrue(first[3].startswith("turn 1"))
        self.assertEqual(lines(self.worker("send", "--name", "api", "--text", "second"), "SENT")[0][1], "api")
        second = self.worker("wait", "--name", "api")
        self.assertTrue(lines(second, "RESULT")[0][3].startswith("turn 2 line1\\nline2: second"))
        self.assertIn("do RESULT:", second)

    def test_wait_shows_each_result_once_and_times_out_when_there_is_no_new_one(self):
        self.start()
        self.worker("wait", "--name", "api")
        out = self.worker("wait", "--name", "api", "--timeout", "1")
        self.assertEqual(lines(out, "TIMEOUT")[0][:2], ["TIMEOUT", "api"])
        self.assertEqual(lines(out, "RESULT"), [])

    def test_send_reads_text_from_stdin_when_no_text_flag(self):
        self.start()
        self.worker("wait", "--name", "api")
        self.worker("send", "--name", "api", stdin="from stdin")
        self.assertIn("from stdin", self.worker("wait", "--name", "api"))

    def test_read_does_not_repeat_events(self):
        self.start("api", "tool please")
        self.worker("wait", "--name", "api", "--timeout", "30")
        first = self.worker("read", "--name", "api")
        self.assertEqual(lines(first, "TEXT")[0][2], "working on turn 1")
        self.assertEqual(lines(first, "TOOL")[0][2:], ["Bash", "ls -la"])
        self.assertEqual(len(lines(first, "RESULT")), 1)
        self.assertNotIn("{", first.replace("\\n", ""))  # condensed lines, never raw JSON
        again = self.worker("read", "--name", "api")
        self.assertEqual((lines(again, "TEXT"), lines(again, "TOOL"), lines(again, "RESULT")), ([], [], []))
        self.worker("send", "--name", "api", "--text", "next")
        self.worker("wait", "--name", "api")
        third = self.worker("read", "--name", "api")
        self.assertEqual(len(lines(third, "TEXT")), 1)
        self.assertIn("turn 2", lines(third, "RESULT")[0][3])
        everything = self.worker("read", "--name", "api", "--all")
        self.assertEqual(len(lines(everything, "RESULT")), 2)

    def test_a_result_shown_by_read_is_not_delivered_again_by_wait(self):
        self.start()
        self.worker("wait", "--name", "api")
        self.worker("send", "--name", "api", "--text", "again")
        time.sleep(1)
        self.worker("read", "--name", "api")
        out = self.worker("wait", "--name", "api", "--timeout", "1")
        self.assertEqual(lines(out, "RESULT"), [])

    def test_a_question_ending_a_turn_comes_back_as_a_result_and_is_answered_with_send(self):
        self.start("api", "ask me")
        self.assertIn("Shall I continue?", self.worker("wait", "--name", "api"))
        self.worker("send", "--name", "api", "--text", "yes")
        self.assertIn("turn 2", self.worker("wait", "--name", "api"))

    def test_dead_process_refuses_send_and_wait_and_status_says_dead(self):
        self.start()
        self.worker("wait", "--name", "api")
        self.worker("send", "--name", "api", "--text", "die now")
        deadline = time.time() + 10
        while time.time() < deadline and "alive" in self.worker("status", "--name", "api"):
            time.sleep(0.2)
        status = lines(self.worker("status"), "CLI_WORKER")[0]
        self.assertEqual(status[:3], ["CLI_WORKER", "api", "dead"])
        refused = self.worker("send", "--name", "api", "--text", "hello", ok=False)
        self.assertIn("ERROR", refused)
        self.assertIn("--resume", refused)
        self.assertIn("dead", self.worker("wait", "--name", "api", ok=False))

    def test_resume_restarts_a_dead_worker_under_the_same_name(self):
        sid = self.start()[2]
        self.worker("send", "--name", "api", "--text", "die")
        deadline = time.time() + 10
        while time.time() < deadline and "alive" in self.worker("status", "--name", "api"):
            time.sleep(0.2)
        self.assertEqual(self.start("api", "back", "--resume", sid)[2], sid)
        self.assertIn("turn 1", self.worker("wait", "--name", "api"))

    def test_start_refuses_a_name_that_is_running(self):
        self.start()
        self.assertIn("is running", self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-",
                                                stdin="again", ok=False))

    def test_stop_ends_the_process_and_removes_the_fifo(self):
        self.start()
        pid = self.pid()
        out = self.worker("stop", "--name", "api")
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        self.assertFalse(os.path.exists(self.path("workers", "api", "in")))
        self.assertFalse(os.path.exists(self.path("workers", "api", "pid")))
        with self.assertRaises(ProcessLookupError):
            for _ in range(50):
                os.kill(pid, 0)
                time.sleep(0.1)
            os.kill(pid, 0)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "stopped")
        self.assertIn("ERROR", self.worker("send", "--name", "api", "--text", "x", ok=False))

    def test_state_files_are_private(self):
        self.start()
        folder = self.path("workers", "api")
        for entry in ("in", "out.jsonl", "err", "pid", "meta.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(folder, entry)).st_mode), 0o600, entry)
        self.assertTrue(stat.S_ISFIFO(os.stat(os.path.join(folder, "in")).st_mode))

    def test_refusals(self):
        self.worker("start", "--name", "api", "--cwd", "relative/dir", "--brief", "-", stdin="x", ok=False)
        self.worker("start", "--name", "Bad Name", "--cwd", self.repo, "--brief", "-", stdin="x", ok=False)
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", stdin="  ", ok=False)
        self.worker("send", "--name", "ghost", "--text", "x", ok=False)
        self.assertEqual(lines(self.worker("status"), "NO_CLI_WORKERS")[0][0], "NO_CLI_WORKERS")

    def test_a_missing_claude_binary_is_an_error_and_leaves_nothing_behind(self):
        r = self.run_script("worker.py", ["start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--notes", self.notes],
                            me=A, stdin="x", extra_env={"BRIDGE_CLAUDE": "/nonexistent/claude"})
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("ERROR", r.stdout)
        self.assertFalse(os.path.exists(self.path("workers", "api")))


class AttachTest(WorkerCase):
    def attach(self, *extra, ok=True):
        return self.worker("attach", "--name", "api", *extra, ok=ok)

    def test_attach_is_refused_mid_turn_and_the_worker_keeps_running(self):
        self.start("api", "slow please")
        out = self.attach(ok=False)
        self.assertIn("mid-turn", out)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")
        self.assertIn("turn 1", self.worker("wait", "--name", "api"))  # untouched
        self.attach()  # idle now

    def test_attach_just_after_send_is_mid_turn_even_before_the_worker_answers(self):
        self.start()
        self.worker("wait", "--name", "api")
        self.worker("send", "--name", "api", "--text", "slow")
        self.assertIn("mid-turn", self.attach(ok=False))

    def test_attach_stops_the_process_and_prints_the_resume_command_for_the_project(self):
        sid = self.start()[2]
        self.worker("wait", "--name", "api")
        pid = self.pid()
        out = self.attach()
        command = lines(out, "ATTACH_CMD")[0][1]
        self.assertEqual(command, f"cd {shlex.quote(self.repo)} && {FAKE} --resume {sid} --permission-mode bypassPermissions")
        self.assertIn("do ATTACH_CMD:", out)
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse(os.path.exists(self.path("workers", "api", "in")))
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "attached")
        meta = self.data("workers", "api", "meta.json")
        self.assertEqual((meta["session_id"], meta["cwd"], meta["attached"]), (sid, self.repo, True))

    def test_send_and_wait_are_refused_while_attached(self):
        self.start()
        self.worker("wait", "--name", "api")
        self.attach()
        for args in (("send", "--text", "hi"), ("wait", "--timeout", "1")):
            out = self.worker(args[0], "--name", "api", *args[1:], ok=False)
            self.assertIn("ERROR\tattached: the user has this session", out)
            self.assertIn("start --name api --resume", out)
        self.assertIn("turn 1", self.worker("read", "--name", "api", "--all"))  # reading stays allowed

    def test_start_resume_takes_the_session_back_and_clears_attached(self):
        sid = self.start()[2]
        self.worker("wait", "--name", "api")
        self.attach()
        again = self.worker("start", "--name", "api", "--resume", "--brief", "-", stdin="what changed?")
        self.assertEqual(lines(again, "STARTED")[0][2], sid)
        self.assertNotIn("attached", self.data("workers", "api", "meta.json"))
        self.assertIn("turn 1", self.worker("wait", "--name", "api"))
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")
        with open(self.log) as f:
            argv = [json.loads(line)["argv"] for line in f][-1]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)

    def test_attach_in_a_terminal_runs_the_command_in_the_project_folder(self):
        import pty
        sid = self.start()[2]
        self.worker("wait", "--name", "api")
        master, slave = pty.openpty()
        env = {"PATH": os.environ["PATH"], "HOME": self._tmp.name, "BRIDGE_REGISTRY": self.registry,
               "CLAUDE_CODE_SESSION_ID": "cli-x", "BRIDGE_CLAUDE": "/bin/sh -c 'pwd; echo EXEC \"$@\"' sh"}
        r = subprocess.run([sys.executable, "-I", os.path.join(SKILL, "worker.py"), "attach", "--name", "api", "--notes",
                            self.notes], stdin=slave, stdout=slave, env=env, timeout=30)
        shown = os.read(master, 65536).decode()  # before the slave closes: a closed pty drops what is unread
        os.close(slave)
        os.close(master)
        self.assertEqual(r.returncode, 0, shown)
        self.assertIn("ATTACH_CMD", shown)
        self.assertIn(self.repo, shown.split("EXEC")[0].splitlines()[-1])  # pwd printed by the exec'd command
        self.assertIn(f"EXEC --resume {sid} --permission-mode bypassPermissions", shown)

    def test_attach_a_dead_worker_works_too(self):
        self.start()
        self.worker("send", "--name", "api", "--text", "die")
        deadline = time.time() + 10
        while time.time() < deadline and "alive" in self.worker("status", "--name", "api"):
            time.sleep(0.2)
        self.assertIn("ATTACH_CMD", self.attach())


class FollowTest(WorkerCase):
    def test_follow_streams_new_lines_until_timeout_and_does_not_repeat_them(self):
        self.start("api", "tool go")
        r = subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "worker.py"), "read", "--name", "api", "--follow",
                              "--timeout", "6", "--notes", self.notes], stdout=subprocess.PIPE, text=True,
                             env={"PATH": os.environ["PATH"], "HOME": self._tmp.name, "BRIDGE_REGISTRY": self.registry,
                                  "CLAUDE_CODE_SESSION_ID": "cli-x"})
        time.sleep(2)
        self.worker("send", "--name", "api", "--text", "more")
        out = r.communicate(timeout=30)[0]
        self.assertEqual(len(lines(out, "RESULT")), 2)
        self.assertEqual([x[2] for x in lines(out, "TEXT")], ["working on turn 1", "working on turn 2"])
        again = self.worker("read", "--name", "api")
        self.assertEqual(lines(again, "RESULT"), [])

    def test_follow_ends_when_the_process_ends(self):
        self.start()
        self.worker("stop", "--name", "api")
        started = time.time()
        out = self.worker("read", "--name", "api", "--follow", "--timeout", "60")
        self.assertLess(time.time() - started, 10)
        self.assertIn("READ\tapi\tstopped", out)


if __name__ == "__main__":
    unittest.main()
