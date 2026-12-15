"""Opt-in (BRIDGE_REAL_ITERM=1): the split viewer against the real iTerm and the real tmux. The test creates its own
iTerm window (the "master") and closes it afterwards, uses a private tmux socket (`bridge-itest-<pid>`, never the
`bridge` server) killed afterwards, and never touches another iTerm window or session. The viewer commands run INSIDE
that window's shell, so the master's tty, TERM_PROGRAM and ITERM_SESSION_ID are the real ones. Covers: the split on
the right of the master's pane, the new pane's id readable, a command that ends at once, only the viewer's own client
detached. Skipped in the default run; needs iTerm running and its Automation permission for the caller."""
import glob
import os
import pty
import shlex
import shutil
import subprocess
import sys
import time
import unittest

from helpers import A, SKILL, ProjectCase, lines

TMUX = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", shutil.which("tmux")) if p and os.access(p, os.X_OK)), None)


def osa(script):
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError("osascript: " + r.stderr)
    return r.stdout.strip()


def iterm_running():
    return TMUX and shutil.which("osascript") and subprocess.run(
        ["osascript", "-e", 'application "iTerm" is running'], capture_output=True, text=True).stdout.strip() == "true"


@unittest.skipUnless(os.environ.get("BRIDGE_REAL_ITERM") == "1" and iterm_running(), "set BRIDGE_REAL_ITERM=1 (needs tmux, a running iTerm)")
class RealItermTest(ProjectCase):
    def setUp(self):
        super().setUp()
        if "fish" in os.environ.get("SHELL", ""):
            self.skipTest("the probe types POSIX shell syntax into the iTerm window")
        self.git_init()
        self.fid = self.create("web", me=A)
        self.socket = f"bridge-itest-{os.getpid()}"
        self.session = "bridge-" + self.fid
        self.out = os.path.join(self._tmp.name, "viewer.out")
        stub = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_claude_tty.py'))}"
        self.env = {"BRIDGE_TMUX": TMUX, "BRIDGE_TMUX_SOCKET": self.socket, "BRIDGE_CLAUDE": stub,
                    "FAKE_TTY_LOG": os.path.join(self._tmp.name, "tty.log"), "BRIDGE_TMUX_PAUSE": "0.3",
                    "BRIDGE_TMUX_BUSY_S": "0", "BRIDGE_TMUX_FILE_S": "0", "BRIDGE_TMUX_VIEWER_S": "6"}
        self.wid = None
        self.addCleanup(self.cleanup)
        made = osa('tell application "iTerm"\n set w to (create window with default profile)\n set s to current session of w\n'
                   ' return (id of w as text) & " " & (unique id of s) & " " & (tty of s)\nend tell').split()
        self.wid, self.master_id, self.master_tty = made
        self.windows_before = int(osa('tell application "iTerm" to count of windows'))

    def cleanup(self):
        if self.wid:
            osa(f'tell application "iTerm" to close (windows whose id is {self.wid})')
        subprocess.run([TMUX, "-L", self.socket, "kill-server"], capture_output=True)
        for path in glob.glob(f"/tmp/tmux-{os.getuid()}/{self.socket}") + glob.glob(f"/private/tmp/tmux-{os.getuid()}/{self.socket}"):
            try:
                os.unlink(path)
            except OSError:
                pass

    def tmux(self, *args):
        return subprocess.run([TMUX, "-L", self.socket, *args], capture_output=True, text=True).stdout

    def worker(self, *args, stdin=""):
        r = self.run_script("worker.py", list(args) + ["--notes", self.notes], me=A, stdin=stdin, extra_env=self.env, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def panes(self):
        """[(unique id, tty, columns, rows)] of the sessions in the probe window's tab."""
        text = osa('tell application "iTerm"\n set w to (first window whose id is %s)\n set o to ""\n'
                   ' repeat with s in sessions of current tab of w\n  set o to o & (unique id of s) & " " & (tty of s) & " " & (columns of s) & " " & (rows of s) & linefeed\n'
                   ' end repeat\n return o\nend tell' % self.wid)
        return [(p[0], p[1], int(p[2]), int(p[3])) for p in (l.split() for l in text.splitlines())]

    def in_master(self, args):
        """Run a python command in the master's own shell (its tty, TERM_PROGRAM and ITERM_SESSION_ID); returns its output."""
        if os.path.exists(self.out):
            os.unlink(self.out)
        env = {"HOME": self._tmp.name, "BRIDGE_REGISTRY": self.registry, "CLAUDE_CODE_SESSION_ID": "cli-aaaa",
               "CLAUDE_CODE_HOST_SESSION_ID": A, "CLAUDE_CODE_EXECPATH": "/Users/x/Library/Application Support/Claude/claude-code/1/x/claude",
               **self.env}
        command = " ".join(["env"] + [f"{k}={shlex.quote(v)}" for k, v in env.items()] + [shlex.quote(sys.executable), "-I"] + [shlex.quote(a) for a in args])
        typed = f"{command} > {shlex.quote(self.out)} 2>&1; echo EXIT=$? >> {shlex.quote(self.out)}"
        osa('tell application "iTerm"\n tell (first session of current tab of (first window whose id is %s)) to write text "%s"\nend tell'
            % (self.wid, typed.replace("\\", "\\\\").replace('"', '\\"')))
        end = time.time() + 60
        while time.time() < end:
            text = self.output()
            if "EXIT=" in text:
                return text
            time.sleep(0.3)
        self.fail("the master's shell never finished: " + (self.output() or "no output"))

    def output(self):
        if not os.path.exists(self.out):
            return ""
        with open(self.out) as f:
            return f.read()

    def until(self, check, what, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.3)
        self.fail("timed out: " + what)

    def test_split_right_id_readable_failing_command_and_detach_of_only_our_client(self):
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hello")
        before = self.panes()
        self.assertEqual([p[0] for p in before], [self.master_id])
        # 1. a split on the right of the master's pane, its id and tty read, a tmux client of that tty attached
        out = self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--notes", self.notes])
        self.assertEqual(len(lines(out, "VIEWER_OPENED")), 1, out)
        opened = lines(out, "VIEWER_OPENED")[0]
        self.assertEqual(opened[3], "split", out)
        after = self.panes()
        self.assertEqual(len(after), 2, after)
        new = next(p for p in after if p[0] != self.master_id)
        self.assertEqual(opened[4], new[0])  # the printed id is the new pane's
        master = next(p for p in after if p[0] == self.master_id)
        self.assertNotEqual(new[1], self.master_tty)
        self.assertEqual(master[3], new[3])  # same height: side by side...
        self.assertLessEqual(master[2] + new[2], before[0][2] + 1)  # ...the master's columns shared with the split
        self.assertEqual(self.tmux("list-clients", "-t", "=" + self.session, "-F", "#{client_tty}").split(), [new[1]])
        self.assertEqual(self.tmux("show-options", "-v", "-t", "=" + self.session + ":", "@viewer_iterm").split(), [new[0], new[1]])
        self.assertEqual(self.windows_before, int(osa('tell application "iTerm" to count of windows')))  # no extra window
        # 2. a second viewer is a no-op
        self.assertIn("VIEWER_ATTACHED", self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--notes", self.notes]))
        self.assertEqual(len(self.panes()), 2)
        # 3. a foreign client (a phone) stays when ours is detached
        master_fd, slave_fd = pty.openpty()
        foreign = subprocess.Popen([TMUX, "-L", self.socket, "attach", "-t", "=" + self.session], stdin=slave_fd, stdout=slave_fd,
                                   stderr=slave_fd, close_fds=True)
        self.addCleanup(foreign.wait)
        self.addCleanup(foreign.kill)
        self.addCleanup(os.close, master_fd)
        foreign_tty = os.ttyname(slave_fd)
        self.until(lambda: foreign_tty in self.tmux("list-clients", "-t", "=" + self.session, "-F", "#{client_tty}").split(), "the foreign client")
        out = self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--detach", "--notes", self.notes])
        self.assertIn("VIEWER_DETACHED", out)
        self.until(lambda: self.tmux("list-clients", "-t", "=" + self.session, "-F", "#{client_tty}").split() == [foreign_tty],
                   "only the foreign client to be left")
        self.until(lambda: len(self.panes()) == 1, "the split to close after a clean detach")  # `&& exit`
        # 4. with the foreign client attached, `viewer` still opens the split (the foreign one is not the viewer)
        out = self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--notes", self.notes])
        self.assertIn("VIEWER_OPENED", out)
        self.assertEqual(len(self.panes()), 2)
        self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--detach", "--notes", self.notes])
        self.until(lambda: len(self.panes()) == 1, "the split to close again")
        # 5. a command that ends at once: the pane's id is still readable, no VIEWER_OPENED, no second window
        self.tmux("kill-session", "-t", "=" + self.session)  # the session is gone: the attach in the new pane fails at once
        out = self.in_master([os.path.join(SKILL, "worker.py"), "viewer", "--notes", self.notes])
        self.assertNotIn("VIEWER_OPENED", out)
        self.assertIn("NOTICE", out)
        self.assertNotIn("-1700", out)  # the id was read: no `missing value`
        self.assertNotIn("opening an iTerm window instead", out)
        self.assertEqual(self.windows_before, int(osa('tell application "iTerm" to count of windows')))
        self.assertEqual(len(self.panes()), 2)  # the pane survived its failing command, showing why


if __name__ == "__main__":
    unittest.main()
