"""Opt-in (BRIDGE_REAL_TMUX=1): worker.py against the real tmux, with a stub that behaves like the claude TUI
(tests/fake_claude_tty.py): pane ids, bracketed-paste fidelity, the pane-died hook (also with a folder name full
of quotes), exact session targets, control characters in a paste, the user's tmux.conf. The socket is private
(`bridge-test-<pid>`, never the `bridge` server) and the server is killed afterwards; no claude, no iTerm.
Skipped in the default run."""
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace

from helpers import A, SKILL, ProjectCase, lines

TMUX = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", shutil.which("tmux")) if p and os.access(p, os.X_OK)), None)


@unittest.skipUnless(os.environ.get("BRIDGE_REAL_TMUX") == "1" and TMUX, "set BRIDGE_REAL_TMUX=1 (needs tmux)")
class RealCase(ProjectCase):
    repo_name = "repo"

    def setUp(self):
        super().setUp()
        if self.repo_name != "repo":
            self.repo = os.path.realpath(os.path.join(self._tmp.name, self.repo_name))
            self.notes = os.path.join(self.repo, ".claude", "session-bridge-notes")
            os.makedirs(self.repo)
        self.git_init()
        self.fid = self.create("web", me=A)
        self.socket = f"bridge-test-{os.getpid()}-{self.id().split('.')[-1][-12:]}"
        self.log = os.path.join(self._tmp.name, "tty.log")
        self.addCleanup(self.kill_server)
        stub = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_claude_tty.py'))}"
        self.env = {"BRIDGE_TMUX": TMUX, "BRIDGE_TMUX_SOCKET": self.socket, "BRIDGE_CLAUDE": stub,
                    "FAKE_TTY_LOG": self.log, "BRIDGE_TMUX_PAUSE": "0.3", "BRIDGE_TMUX_BUSY_S": "0",
                    "BRIDGE_TMUX_FILE_S": "0"}

    def kill_server(self):
        subprocess.run([TMUX, "-L", self.socket, "kill-server"], capture_output=True)
        for path in glob.glob(f"/tmp/tmux-{os.getuid()}/{self.socket}") + glob.glob(f"/private/tmp/tmux-{os.getuid()}/{self.socket}"):
            try:
                os.unlink(path)  # kill-server leaves the socket file behind
            except OSError:
                pass

    def worker(self, *args, ok=True, stdin=""):
        r = self.run_script("worker.py", list(args) + ["--notes", self.notes], me=A, stdin=stdin, extra_env=self.env, timeout=90)
        self.assertEqual(r.returncode, 0 if ok else 2, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def submitted(self):
        with open(self.log) as f:
            return [json.loads(l)["text"] for l in f]

    def until(self, check, what, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.3)
        self.fail("timed out: " + what)


class RealTmuxTest(RealCase):
    def test_start_send_read_status_pane_died_hook_and_stop(self):
        brief = "line one; with 'quotes' and \"doubles\", $HOME `x`\n-leading dash\n/slash line\n!bang"
        started = lines(self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none",
                                    stdin=brief), "STARTED")[0]
        self.assertEqual(started[3:], ["tmux", "%0"])
        self.assertEqual(self.submitted(), [brief])
        self.until(lambda: "answered 4 lines" in self.worker("read", "--name", "api"), "the stub's answer")
        big = "\n".join(f"row {i} ; \"q\" 'q' -x" for i in range(600))
        self.worker("send", "--name", "api", "--text", big)
        self.assertEqual(self.submitted()[-1], big)
        self.until(lambda: "answered 600 lines" in self.worker("read", "--name", "api"), "the 600-line answer")
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2:5], ["alive", "tmux", "%0"])
        self.worker("send", "--name", "api", "--text", "/exit", "--raw")
        self.until(lambda: lines(self.worker("status"), "CLI_WORKER")[0][2] == "dead", "the pane to end")
        self.until(lambda: self.inbox(self.fid), "the pane-died hook's stop", 20)
        event, = self.inbox(self.fid)
        self.assertEqual((event["type"], event["host"], event["text"]), ("stop", "cli_" + started[2], "[pane ended, exit status 0]"))
        self.assertIn("PANE_GONE", self.worker("status"))
        self.worker("resume", "--name", "api")  # respawn in place: the same pane id comes back alive
        self.until(lambda: lines(self.worker("status"), "CLI_WORKER")[0][2] == "alive", "the respawned pane")
        self.worker("stop", "--name", "api")
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "stopped")



class QuotingTest(RealCase):
    """Regression: the pane-died hook pasted `#{@notes}` into a quoted shell string: a quote in a folder name ran as
    shell (`o'neil` silently broke the hook, a crafted name ran commands)."""
    repo_name = "o'neil \"q\" $(echo>$HOME.pwn1) `echo>$HOME.pwn2`;'; echo>$HOME.pwn3; ' x\ny"

    def test_the_hook_reports_a_ended_pane_whatever_the_folder_is_called_and_runs_nothing_else(self):
        pwned = [self._tmp.name + f".pwn{i}" for i in (1, 2, 3)]
        for path in pwned:
            self.addCleanup(lambda p=path: os.path.exists(p) and os.unlink(p))
        started = lines(self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none",
                                    stdin="hello"), "STARTED")[0]
        self.until(lambda: "answered 1 lines" in self.worker("read", "--name", "api"), "the stub's answer")
        self.worker("send", "--name", "api", "--text", "/exit", "--raw")
        self.until(lambda: self.inbox(self.fid), "the pane-died hook's stop", 20)
        event, = self.inbox(self.fid)
        self.assertEqual((event["host"], event["text"]), ("cli_" + started[2], "[pane ended, exit status 0]"))
        time.sleep(0.5)
        self.assertEqual([p for p in pwned if os.path.exists(p)], [])

    def test_the_hook_text_has_no_pane_data_in_a_real_server(self):
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hello")
        hook = subprocess.run([TMUX, "-L", self.socket, "show-hooks", "-g", "pane-died"], capture_output=True, text=True).stdout
        self.assertIn("_died --pane", hook)
        self.assertNotIn("@notes", hook)
        self.assertNotIn("neil", hook)


class ExactTargetTest(RealCase):
    """Regression: `-t bridge-ab` is a prefix match: with only `bridge-abc` running it reached that session."""

    def tmux(self, *args):
        return subprocess.run([TMUX, "-L", self.socket, *args], capture_output=True, text=True)

    def test_a_viewer_of_one_focus_never_sees_or_detaches_the_session_of_another_that_shares_its_prefix(self):
        import pty
        sys.path.insert(0, SKILL)
        import worker_tmux
        from unittest import mock
        with mock.patch.dict(os.environ, {"BRIDGE_TMUX": TMUX, "BRIDGE_TMUX_SOCKET": self.socket, "HOME": self._tmp.name}):
            worker_tmux.new_pane("bridge-abc", "w1", self.notes, self.repo, "sleep 300")
            master, slave = pty.openpty()
            client = subprocess.Popen([TMUX, "-L", self.socket, "-CC", "attach", "-t", "=bridge-abc"], stdin=slave,
                                      stdout=slave, stderr=slave, close_fds=True)
            self.addCleanup(client.wait)
            self.addCleanup(client.kill)
            self.addCleanup(os.close, master)
            self.until(lambda: self.tmux("list-clients", "-t", "=bridge-abc", "-F", "#{client_control_mode}").stdout.strip() == "1",
                       "the client to attach")
            ours, = worker_tmux.clients("bridge-abc")
            self.assertTrue(ours["control"] and ours["tty"].startswith("/dev/"), ours)  # a -CC client has a tty too
            self.assertEqual(worker_tmux.clients("bridge-ab"), [])  # `bridge-ab` is no session: nothing to see
            self.tmux("set-option", "-t", "=bridge-abc:", "@viewer_iterm", "window " + ours["tty"])  # as `viewer` records it
            worker_tmux.viewer("bridge-ab", detach=True)  # and nothing to detach
            time.sleep(0.5)
            self.assertEqual(worker_tmux.clients("bridge-abc"), [ours])
            worker_tmux.viewer("bridge-abc", detach=True)
            self.until(lambda: worker_tmux.clients("bridge-abc") == [], "the detach of the exact session")
            # a new pane of `bridge-ab` makes its own session, next to `bridge-abc`
            worker_tmux.new_pane("bridge-ab", "w2", self.notes, self.repo, "sleep 300")
            self.assertEqual(sorted({r["session"] for r in worker_tmux.panes()}), ["bridge-ab", "bridge-abc"])
            self.assertEqual(sorted(r["worker"] for r in worker_tmux.panes() if r["session"] == "bridge-ab"), ["w2"])


class PlacementTest(RealCase):
    """Regression: a new pane without `-d` became the active pane of the window the user reads, and a new window
    the current one (checked without a client: the active pane and window are the session's own state)."""

    def test_five_workers_leave_the_first_pane_and_window_active_and_stack_one_even_column(self):
        for i in range(5):
            self.worker("start", "--name", f"w{i}", "--cwd", self.repo, "--brief", "-", "--viewer", "split", stdin="hi")
        tmux = lambda *a: subprocess.run([TMUX, "-L", self.socket, *a], capture_output=True, text=True).stdout.split("\n")
        self.assertEqual([l for l in tmux("list-windows", "-t", "=bridge-" + self.fid, "-F", "#{window_id} #{window_active}")
                          if l.endswith(" 1")], ["@0 1"])
        panes = [l.split() for l in tmux("list-panes", "-t", "@0", "-F", "#{pane_id} #{pane_active} #{pane_height}") if l]
        self.assertEqual([p[0] for p in panes if p[1] == "1"], ["%0"])
        self.assertEqual(len(panes), 4)
        heights = [int(p[2]) for p in panes]
        self.assertEqual((sum(heights) + 3, max(heights) - min(heights) <= 1), (50, True), heights)


class ServerConfigTest(RealCase):
    def test_the_users_tmux_conf_does_not_reach_the_dedicated_server(self):
        with open(os.path.join(self._tmp.name, ".tmux.conf"), "w") as f:
            f.write('set -g status-left "FROM-USER-CONF"\nset -g base-index 7\n')
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
        shown = subprocess.run([TMUX, "-L", self.socket, "show-options", "-g"], capture_output=True, text=True,
                               env={**os.environ, "HOME": self._tmp.name}).stdout
        self.assertNotIn("FROM-USER-CONF", shown)
        self.assertNotIn("base-index 7", shown)


class PasteTest(RealCase):
    """Regression: tmux pastes an ESC (and any control character) as the literal `^[`, so a brief with colour codes
    never matched its ledger hash and came back to the master as the user's message."""

    def test_a_brief_and_a_message_with_escape_codes_arrive_clean_and_match_their_ledger_hash(self):
        import bridge_common
        brief = "red \x1b[31mtext\x1b[0m and \x03 ctrl\nsecond line"
        clean = "red text and  ctrl\nsecond line"
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin=brief)
        self.assertEqual(self.submitted(), [clean])
        self.until(lambda: "answered 2 lines" in self.worker("read", "--name", "api"), "the answer")
        self.worker("send", "--name", "api", "--text", "\x1b[1mbold\x1b[0m\r\nnext")
        self.assertEqual(self.submitted()[-1], "bold\nnext")
        with open(os.path.join(self.notes, "workers", "api", "sent.jsonl")) as f:
            ledger = [json.loads(l)["h"] for l in f]
        self.assertEqual(ledger, [bridge_common.echo_hash(clean), bridge_common.echo_hash("bold\nnext")])
        self.assertNotIn("^[", "".join(self.submitted()))


if __name__ == "__main__":
    unittest.main()
