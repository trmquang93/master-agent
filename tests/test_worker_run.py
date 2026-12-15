"""worker.py run / ask / wait --full: one call for a job, like an `Agent`; the same output on every backend (headless on
fake_claude.py, tmux and native on fake tmux)."""
import fcntl
import json
import os
import signal
import subprocess
import threading
import time

from helpers import lines

from test_worker import FAKE, WorkerCase
from test_real_tmux import RealCase
from test_worker_native import NativeCase
from test_worker_tmux import BUSY, IDLE, TRUST, TmuxCase


def file_text(path):
    with open(path) as f:
        return f.read()


def report(out, name="api"):
    return [l[2] for l in lines(out, "REPORT") if l[1] == name]


class HeadlessRunTest(WorkerCase):
    def run_job(self, name="api", brief="the brief", *extra, **kw):
        return self.worker("run", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin=brief, **kw)

    def alive(self, name="api"):
        try:
            os.kill(self.pid(name), 0)
            return True
        except OSError:
            return False

    def test_run_starts_waits_prints_the_whole_final_message_and_stops_the_worker(self):
        out = self.run_job("api", "line one\nline two", "--backend", "headless")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(out), ["turn 1 line1", "line2: line one", "line two"])
        self.assertIn("do REPORT:", out)
        self.assertEqual(len(lines(out, "STARTED")), 1)
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        self.assertLess(out.index("RESULT"), out.index("REPORT"))
        self.assertLess(out.index("REPORT"), out.index("WORKER_STOPPED"))
        self.assertTrue(self.data("workers", "api", "meta.json")["stopped"])
        deadline = time.time() + 5
        while self.alive() and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(self.alive())
        self.assertEqual(self.record(self.fid)["workers"], [])  # left its focus, as stop does

    def test_keep_leaves_the_worker_running_and_ask_sends_and_returns_the_next_answer_without_stopping_it(self):
        out = self.run_job("api", "first", "--keep")
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertTrue(self.alive())
        asked = self.worker("ask", "--name", "api", "--message", "second")
        self.assertEqual(lines(asked, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(asked), ["turn 2 line1", "line2: second"])
        self.assertEqual(lines(asked, "SENT")[0][1], "api")
        self.assertNotIn("WORKER_STOPPED", asked)
        self.assertTrue(self.alive())
        piped = self.worker("ask", "--name", "api", "--message", "-", "--keep", stdin="third\nmore")
        self.assertEqual(report(piped), ["turn 3 line1", "line2: third", "more"])
        self.assertTrue(self.alive())
        self.assertEqual(len(self.record(self.fid)["workers"]), 1)

    def test_run_refuses_a_name_that_is_running_and_points_to_ask(self):
        self.run_job("api", "first", "--keep")
        out = self.run_job("api", "again", ok=False)
        self.assertIn("ERROR", out)
        self.assertIn("worker.py ask --name api", out)
        self.assertTrue(self.alive())
        self.assertNotIn("STARTED", out)

    def test_run_over_a_stopped_name_starts_again(self):
        self.run_job("api", "first")
        out = self.run_job("api", "second")
        self.assertEqual(report(out)[1], "line2: second")

    def test_wait_full_prints_result_and_report_and_plain_wait_still_prints_one_line(self):
        self.start("api", "a\nb")
        full = self.worker("wait", "--name", "api", "--full")
        self.assertEqual(lines(full, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(full), ["turn 1 line1", "line2: a", "b"])
        self.worker("send", "--name", "api", "--text", "x")
        plain = self.worker("wait", "--name", "api")
        self.assertEqual(lines(plain, "RESULT")[0], ["RESULT", "api", "false", "turn 2 line1\\nline2: x"])
        self.assertEqual(lines(plain, "REPORT"), [])

    def test_the_report_is_redacted_and_bounded_with_a_truncated_marker(self):
        out = self.run_job("api", "password=hunter2hunter2 " + "word " * 2000)
        self.assertNotIn("hunter2", out)
        self.assertIn("[redacted]", out)
        rows = report(out)
        self.assertEqual(rows[-1], "[truncated]")
        self.assertLessEqual(sum(len(r) + 1 for r in rows[:-1]), 4001)
        self.assertGreater(sum(len(r) + 1 for r in rows[:-1]), 3900)

    def test_a_turn_that_runs_past_the_timeout_is_a_timeout_and_the_worker_is_kept(self):
        out = self.run_job("api", "slow", "--timeout", "1")
        self.assertEqual(lines(out, "TIMEOUT")[0][:2], ["TIMEOUT", "api"])
        self.assertNotIn("RESULT", out)
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertTrue(self.alive())

    def wait_for(self, check, seconds=15):
        give_up = time.time() + seconds
        while not check() and time.time() < give_up:
            time.sleep(0.1)
        self.assertTrue(check())

    def test_ask_after_a_run_timeout_gets_its_own_answer_not_the_uncollected_first_turn(self):
        # Regression: a turn that finished after `run` timed out was returned as the answer to the next `ask`.
        self.run_job("api", "slow", "--timeout", "1")
        out_file = self.path("workers", "api", "out.jsonl")
        self.wait_for(lambda: '"result"' in file_text(out_file))  # the first turn has ended, nobody collected it
        asked = self.worker("ask", "--name", "api", "--message", "SECOND")
        self.assertEqual(report(asked), ["turn 2 line1", "line2: SECOND"])
        self.assertEqual(report(self.worker("ask", "--name", "api", "--message", "THIRD")), ["turn 3 line1", "line2: THIRD"])

    def test_ask_while_the_timed_out_turn_still_runs_waits_for_its_own_answer(self):
        self.run_job("api", "slow", "--timeout", "1")
        asked = self.worker("ask", "--name", "api", "--message", "SECOND")  # turn 1 is still sleeping
        self.assertEqual(report(asked), ["turn 2 line1", "line2: SECOND"])

    def interrupt(self, *extra):
        env = {"BRIDGE_CLAUDE": FAKE, "FAKE_CLAUDE_LOG": self.log}
        p, collect = self.popen_script("worker.py", ["run", "--name", "api", "--cwd", self.repo, "--brief", "-", "--notes",
                                                     self.notes, *extra], stdin="slow", extra_env=env)
        self.wait_for(lambda: os.path.exists(self.path("workers", "api", "meta.json"))
                      and self.data("workers", "api", "meta.json").get("session_id"))
        time.sleep(0.5)
        return collect(signal.SIGTERM)

    def test_sigterm_mid_run_stops_the_worker_it_started_and_prints_interrupted(self):
        out = self.interrupt()
        self.assertEqual(lines(out, "INTERRUPTED")[0][:3], ["INTERRUPTED", "api", "stopped"])
        self.assertIn("do INTERRUPTED:", out)
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        self.assertTrue(self.data("workers", "api", "meta.json")["stopped"])
        self.wait_for(lambda: not self.alive())
        self.assertEqual(self.record(self.fid)["workers"], [])
        self.assertIn("stopped", self.worker("status", "--name", "api"))

    def test_sigterm_mid_run_with_keep_leaves_the_worker_and_still_prints_interrupted(self):
        out = self.interrupt("--keep")
        self.assertEqual(lines(out, "INTERRUPTED")[0][:3], ["INTERRUPTED", "api", "kept"])
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertTrue(self.alive())
        self.assertEqual(report(self.worker("wait", "--name", "api", "--full")), ["turn 1 line1", "line2: slow"])

    def test_ask_to_a_stopped_or_unknown_worker_is_an_error(self):
        self.assertIn("no such worker", self.worker("ask", "--name", "nope", "--message", "x", ok=False))
        self.run_job("api", "first")
        self.assertIn("stopped", self.worker("ask", "--name", "api", "--message", "x", ok=False))


class PlayClaude:
    """A thread that plays claude in a tmux pane: once the pane has N submitted messages it writes the Nth answer to the
    transcript and idles the screen, as the real one does when a turn ends."""

    def __init__(self, case, answers):
        self.case, self.answers = case, answers
        threading.Thread(target=self.play, daemon=True).start()

    @staticmethod
    def locked(case, change):
        """Change the fake tmux state under the lock the fake itself takes."""
        with open(case.state_file + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = case.state()
            change(state)
            with open(case.state_file, "w") as f:
                json.dump(state, f)

    @staticmethod
    def wait_submitted(case, count):
        give_up = time.time() + 30
        while time.time() < give_up:
            panes = case.state().get("panes") or []
            if panes and len(panes[0].get("submitted", [])) >= count:
                return
            time.sleep(0.05)

    def play(self):
        for number, answer in enumerate(self.answers, 1):
            self.wait_submitted(self.case, number)
            self.case.transcript(self.case.meta()["session_id"], self.case.says(answer))
            self.locked(self.case, lambda s: s["panes"][0].update(screen=IDLE))


class TmuxRunTest(TmuxCase):
    def run_job(self, name="api", brief="the brief", *extra, **kw):
        return self.worker("run", "--name", name, "--cwd", self.repo, "--brief", "-", "--viewer", "none", *extra,
                           stdin=brief, **kw)

    def test_run_returns_the_final_message_and_kills_the_pane(self):
        PlayClaude(self, ["all done\nsecond line\twith tab"])
        out = self.run_job("api", "do it")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(out), ["all done", "second line with tab"])
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        self.assertEqual(self.state()["panes"], [])
        self.assertTrue(self.meta()["stopped"])
        self.assertEqual(self.record(self.fid)["workers"], [])

    def test_keep_then_ask_never_kills_the_pane_and_a_turn_that_ended_before_is_not_the_answer(self):
        PlayClaude(self, ["first answer"])
        out = self.run_job("api", "do it", "--keep")
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertEqual(len(self.state()["panes"]), 1)
        sid = self.meta()["session_id"]
        self.transcript(sid, self.says("typed by the user in the pane"))  # an ended turn nobody collected
        self.edit_pane(submit_screen=None)  # the screen shows no work: only the transcript tells the turn started
        def second_turn():
            PlayClaude.wait_submitted(self, 2)
            self.transcript(sid, {"type": "user", "message": {"content": "and now?"}})
            time.sleep(1.5)
            self.transcript(sid, self.says("second answer"))
        thread = threading.Thread(target=second_turn)
        thread.start()
        asked = self.worker("ask", "--name", "api", "--message", "and now?", env={"BRIDGE_TMUX_SUBMIT_S": "5"})
        thread.join(30)
        self.assertEqual(report(asked), ["second answer"])
        self.assertEqual(self.pane()["submitted"][-1], "and now?")
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertNotIn("WORKER_STOPPED", asked)

    def interrupt(self, *extra):
        p, collect = self.popen_script("worker.py", ["run", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer",
                                                     "none", "--notes", self.notes, *extra], stdin="x", extra_env=self.env)
        PlayClaude.wait_submitted(self, 1)  # mid-turn: the brief is typed and nothing answers
        return collect(signal.SIGTERM)

    def test_sigterm_mid_run_kills_the_pane_it_started_frees_the_name_and_prints_interrupted(self):
        # Regression: SIGTERM printed nothing, left the pane working and the worker in the focus (run then refused the name).
        out = self.interrupt()
        self.assertEqual(lines(out, "INTERRUPTED")[0][:3], ["INTERRUPTED", "api", "stopped"])
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        self.assertEqual(self.state()["panes"], [])
        self.assertTrue(self.meta()["stopped"])
        self.assertEqual(self.record(self.fid)["workers"], [])
        PlayClaude(self, ["again"])
        self.assertEqual(report(self.run_job("api", "x")), ["again"])  # the name is free again

    def test_sigterm_mid_run_with_keep_leaves_the_pane_and_says_how_to_collect(self):
        out = self.interrupt("--keep")
        self.assertEqual(lines(out, "INTERRUPTED")[0][:3], ["INTERRUPTED", "api", "kept"])
        self.assertIn("wait --name <n> --full", out)
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_a_turn_cut_by_esc_is_a_finished_turn_with_the_text_so_far_and_an_interrupted_note(self):
        # Regression: the transcript ends with the interrupt mark and no end_turn: run waited out the whole timeout.
        sid = self.start()[2]
        self.transcript(sid, self.says("half an answer", stop="tool_use"),
                        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}},
                        self.says("No response requested.", stop="stop_sequence"))
        self.set_screen(IDLE)
        out = self.worker("wait", "--name", "api", "--full", "--timeout", "5")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(out), ["half an answer"])
        self.assertEqual(lines(out, "NOTICE")[0][:2], ["NOTICE", "api"])
        self.assertIn("interrupted", lines(out, "NOTICE")[0][2])

    def test_an_interrupted_turn_while_the_pane_still_works_is_not_a_result_and_a_normal_end_has_no_note(self):
        sid = self.start()[2]
        self.transcript(sid, {"type": "user", "message": {"role": "user", "content": "[Request interrupted by user for tool use]"}})
        self.set_screen(BUSY)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "1"))
        self.transcript(sid, self.says("new answer"))
        self.set_screen(IDLE)
        out = self.worker("wait", "--name", "api", "--full", "--timeout", "5")
        self.assertEqual(report(out), ["new answer"])
        self.assertEqual(lines(out, "NOTICE"), [])

    def test_control_characters_are_stripped_from_report_lines(self):
        sid = self.start()[2]
        self.transcript(sid, self.says("a\x1bb\x0bc\x0cd\u2028e\u2029f\rg\nsecond\x85line"))
        self.set_screen(IDLE)
        out = self.worker("wait", "--name", "api", "--full", "--timeout", "5")
        self.assertEqual(report(out), ["abcdefg", "secondline"])

    def edit_pane(self, **fields):
        PlayClaude.locked(self, lambda s: s.update(fields))

    def test_ask_is_refused_while_the_pane_works_like_send(self):
        PlayClaude(self, ["first"])
        self.run_job("api", "x", "--keep")
        self.set_screen(BUSY)
        out = self.worker("ask", "--name", "api", "--message", "more", ok=False)
        self.assertIn("ERROR\tbusy", out)
        self.assertEqual(lines(out, "RESULT"), [])
        self.assertEqual(len(self.pane()["submitted"]), 1)

    def test_a_trust_dialog_returns_at_once_with_needs_user_and_keeps_the_pane(self):
        self.edit(initial_screen=TRUST)
        out = self.run_job("api", "x")
        self.assertEqual(lines(out, "NEEDS_USER")[0][:3], ["NEEDS_USER", "api", "dialog"])
        self.assertIn("do NEEDS_USER:", out)
        self.assertEqual(lines(out, "RESULT"), [])
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertTrue(self.meta().get("buffered"))

    def test_a_dialog_that_appears_while_it_works_returns_needs_user_and_keeps_the_pane(self):
        def dialog():
            PlayClaude.wait_submitted(self, 1)
            self.transcript(self.meta()["session_id"], {"type": "assistant", "message": {"stop_reason": "tool_use", "content": []}})
            PlayClaude.locked(self, lambda s: s["panes"][0].update(screen=TRUST))
        thread = threading.Thread(target=dialog)
        thread.start()
        out = self.run_job("api", "x")
        thread.join(30)
        self.assertEqual(lines(out, "NEEDS_USER")[0][:3], ["NEEDS_USER", "api", "dialog"])
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_timeout_keeps_the_pane(self):
        out = self.run_job("api", "x", "--timeout", "1")
        self.assertEqual(lines(out, "TIMEOUT")[0][:2], ["TIMEOUT", "api"])
        self.assertNotIn("WORKER_STOPPED", out)
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_run_refuses_a_live_name_and_points_to_ask(self):
        self.start("api")
        out = self.run_job("api", "again", ok=False)
        self.assertIn("worker.py ask --name api", out)
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(len(self.pane()["submitted"]), 1)

    def test_wait_full_is_the_same_form_and_is_redacted_and_bounded(self):
        sid = self.start()[2]
        self.transcript(sid, self.says("token password=hunter2hunter2\n" + "word " * 2000))
        self.set_screen(IDLE)
        out = self.worker("wait", "--name", "api", "--full", "--timeout", "5")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertNotIn("hunter2", out)
        self.assertEqual(report(out)[-1], "[truncated]")
        self.assertEqual(lines(out, "WORKER_STOPPED"), [])


class NativeRunTest(NativeCase):
    def test_a_mode_mismatch_does_not_stop_run_because_it_types_into_the_pane(self):
        PlayClaude(self, ["native answer"])
        out = self.worker("run", "--name", "api", "--cwd", self.repo, "--brief", "-", "--backend", "native",
                          "--viewer", "none", "--permission-mode", "default", stdin="x")
        self.assertIn("mode-mismatch", out)
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertEqual(report(out), ["native answer"])
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")

    def test_ask_types_into_the_pane_of_a_native_worker(self):
        PlayClaude(self, ["first", "again"])
        self.worker("run", "--name", "api", "--cwd", self.repo, "--brief", "-", "--backend", "native", "--viewer", "none",
                    "--keep", stdin="x")
        out = self.worker("ask", "--name", "api", "--message", "more")
        self.assertEqual(report(out), ["again"])
        self.assertEqual(self.pane()["submitted"][-1], "more")
        self.assertEqual(len(self.state()["panes"]), 1)


class RealRunTest(RealCase):
    """Opt-in (BRIDGE_REAL_TMUX=1), on RealCase's private tmux socket: run on a real server."""

    def test_run_returns_the_idle_screen_of_a_real_pane_and_kills_it(self):
        self.env["BRIDGE_TMUX_NOFILE_S"] = "1"  # the stub writes no transcript: the idle screen is the result
        out = self.worker("run", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hello")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "done"])
        self.assertIn("answered 1 lines", " ".join(report(out)))
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1], "api")
        panes = subprocess.run([self.env["BRIDGE_TMUX"], "-L", self.socket, "list-panes", "-a"], capture_output=True, text=True)
        self.assertNotIn("%0", panes.stdout)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "stopped")


if __name__ == "__main__":
    import unittest
    unittest.main()
