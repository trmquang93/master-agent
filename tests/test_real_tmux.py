"""Opt-in (BRIDGE_REAL_TMUX=1): worker.py against the real tmux, with a stub that behaves like the claude TUI
(tests/fake_claude_tty.py): pane ids, bracketed-paste fidelity, the pane-died hook. The socket is private and the
server is killed afterwards; no claude, no iTerm. Skipped in the default run."""
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest

from helpers import A, SKILL, ProjectCase, lines

TMUX = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", shutil.which("tmux")) if p and os.access(p, os.X_OK)), None)


@unittest.skipUnless(os.environ.get("BRIDGE_REAL_TMUX") == "1" and TMUX, "set BRIDGE_REAL_TMUX=1 (needs tmux)")
class RealTmuxTest(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.fid = self.create("web", me=A)
        self.socket = f"bridge-test-{os.getpid()}"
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


if __name__ == "__main__":
    unittest.main()
