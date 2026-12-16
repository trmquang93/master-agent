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

    def test_five_workers_leave_the_first_pane_and_window_active_and_share_one_even_grid_with_the_status_board(self):
        for i in range(5):
            self.worker("start", "--name", f"w{i}", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")
        tmux = lambda *a: subprocess.run([TMUX, "-L", self.socket, *a], capture_output=True, text=True).stdout.split("\n")
        self.assertEqual([l for l in tmux("list-windows", "-t", "=bridge-" + self.fid, "-F", "#{window_id} #{window_active}")
                          if l.endswith(" 1")], ["@0 1"])
        self.assertEqual(tmux("list-windows", "-t", "=bridge-" + self.fid, "-F", "#{window_id}")[:-1], ["@0"])  # one window: all five visible
        panes = [l.split("|") for l in tmux("list-panes", "-t", "@0", "-F", "#{pane_id}|#{pane_active}|#{pane_left}|#{pane_width}|#{pane_height}|#{@bridge_board}") if l]
        self.assertEqual([p[0] for p in panes if p[1] == "1"], ["%0"])
        self.assertEqual(len(panes), 6)  # five workers and the board in the sixth cell
        columns = {}
        for p in panes:
            columns.setdefault(int(p[2]), []).append(p)
        self.assertEqual(sorted(len(c) for c in columns.values()), [2, 2, 2])  # 200x50: three columns of 66, the board in the sixth cell
        self.assertEqual(sorted(sum(not p[5] for p in c) for c in columns.values()), [1, 2, 2])
        widths = [int(c[0][3]) for c in columns.values()]
        self.assertLessEqual(max(widths) - min(widths), 1, widths)
        for column in columns.values():
            heights = [int(p[4]) for p in column]
            self.assertEqual(sum(heights) + len(column) - 1, 50, heights)
        sizes = {(int(p[3]), int(p[4])) for p in panes if not p[5]}
        self.assertLessEqual(max(h for w, h in sizes) - min(h for w, h in sizes), 1, sizes)  # every worker pane the same size


class GridAspectTest(RealCase):
    """The grid on a real server in the size of the owner's viewer (193x104): the pane sizes for 1 to 9 workers, and
    the status board (a real board.py in a real pane) in the empty cells."""
    SHAPES = {1: [1], 2: [2], 3: [2, 1], 4: [2, 2], 5: [3, 2], 6: [3, 3], 7: [4, 3], 8: [4, 4], 9: [3, 3, 3]}

    def tmux(self, *args):
        return subprocess.run([TMUX, "-L", self.socket, *args], capture_output=True, text=True).stdout

    def panes(self):
        rows = [l.split("|") for l in self.tmux("list-panes", "-t", "@0", "-F",
                "#{pane_id}|#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}|#{@bridge_board}|#{@worker}|#{pane_input_off}").splitlines()]
        return [dict(zip(("id", "left", "top", "w", "h", "board", "worker", "input_off"), r)) for r in rows]

    def test_pane_sizes_for_one_to_nine_workers_on_a_193_by_104_window_and_the_board_in_the_empty_cell(self):
        for n in range(1, 10):
            self.worker("start", "--name", f"w{n}", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")
            if n == 1:
                self.tmux("resize-window", "-t", "@0", "-x", "193", "-y", "104")  # the owner's viewer (nobody is attached here)
                self.assertEqual(self.tmux("display-message", "-p", "-t", "@0", "#{window_width}x#{window_height}").strip(), "193x104")
                continue
            panes = self.panes()
            workers = [p for p in panes if p["worker"]]
            boards = [p for p in panes if p["board"]]
            columns = {}
            for p in workers:
                columns.setdefault(int(p["left"]), []).append(p)
            shape = [len(c) for _, c in sorted(columns.items())]
            sizes = sorted({(int(p["w"]), int(p["h"])) for p in workers})
            print(f"{n} workers: columns {shape}, pane sizes {sizes}" + (f", board {boards[0]['w']}x{boards[0]['h']}" if boards else ""))
            self.assertEqual(shape, self.SHAPES[n])
            self.assertEqual(len(boards), int(shape[-1] < max(shape)))
            self.assertLessEqual(max(h for w, h in sizes) - min(h for w, h in sizes), 1, sizes)
            self.assertLessEqual(max(w for w, h in sizes) - min(w for w, h in sizes), 1, sizes)
            self.assertTrue(all(1.4 <= w / h <= 4 for w, h in sizes), sizes)  # no wide strips
            for column in columns.values():
                self.assertEqual(sum(int(p["h"]) for p in column) + len(column) - 1 + sum(int(b["h"]) + 1 for b in boards if b["left"] == column[0]["left"]), 104)
            if boards:
                self.assertEqual(boards[0]["input_off"], "1")
                shows = lambda: all(f"w{i}" in self.tmux("capture-pane", "-p", "-t", boards[0]["id"]) for i in range(1, n + 1))
                self.until(shows, f"the board to list the {n} workers (it draws again when the layout resizes it)", 6)  # well under its 5 s refresh
                text = self.tmux("capture-pane", "-p", "-t", boards[0]["id"])
                self.assertIn("OPEN ITEMS", text)
                if n == 5:
                    print("the board's pane at 5 workers:\n" + text.rstrip())
        self.worker("stop", "--name", "w9")
        self.worker("stop", "--name", "w8")
        self.worker("stop", "--name", "w7")  # 6 workers fill 3x2: the board closes
        panes = self.panes()
        self.assertEqual([p for p in panes if p["board"]], [])
        self.assertEqual(len(panes), 6)
        self.assertEqual(sorted(int(p["left"]) for p in panes), [0, 0, 0, 97, 97, 97])  # two columns of 3, 96 wide
        print("6 workers again: " + ", ".join(f"{p['w']}x{p['h']}" for p in panes))
        self.worker("stop", "--name", "w6")  # 5: the board is back
        for p in self.panes():
            if p["worker"]:
                self.tmux("kill-pane", "-t", p["id"])  # closed by hand: no layout step runs
        self.until(lambda: not self.panes(), "the board ends by itself once no worker pane is left", 12)


    def start(self, n):
        self.worker("start", "--name", f"w{n}", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")

    def test_a_resized_window_keeps_the_grid_ours_a_dragged_border_with_the_board_in_it_is_kept_until_rebalance(self):
        for n in (1, 2, 3):
            self.start(n)
        self.tmux("resize-window", "-t", "@0", "-x", "193", "-y", "104")
        self.start(4)  # (a resize of the window rounds each pane on its own: not a drag)
        self.start(5)
        panes = self.panes()
        self.assertEqual(len([p for p in panes if p["board"]]), 1)
        self.assertEqual(len({(p["w"], p["h"]) for p in panes if p["worker"]}), 1, panes)
        self.tmux("resize-window", "-t", "@0", "-x", "160", "-y", "90")  # the user's window changed size
        self.start(6)
        panes = self.panes()
        self.assertEqual([p for p in panes if p["board"]], [])
        self.assertEqual(len(panes), 6)
        self.assertLessEqual(max(int(p["w"]) for p in panes) - min(int(p["w"]) for p in panes), 1, panes)  # 2 columns of 3, the same size again
        self.assertLessEqual(max(int(p["h"]) for p in panes) - min(int(p["h"]) for p in panes), 1, panes)
        self.start(7)
        first = next(p for p in self.panes() if p["worker"] == "w1")
        self.tmux("resize-pane", "-t", first["id"], "-y", "10")  # a dragged border
        out = self.worker("start", "--name", "w8", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")
        self.assertIn("manual layout", out)
        self.assertEqual(next(p for p in self.panes() if p["worker"] == "w1")["h"], "10")
        self.worker("viewer", "--viewer", "none", "--rebalance")
        sizes = {(p["w"], p["h"]) for p in self.panes() if p["worker"]}
        self.assertLessEqual(max(int(h) for w, h in sizes) - min(int(h) for w, h in sizes), 1, sizes)  # 8 workers fill 2x4: the same size again
        self.assertEqual([p for p in self.panes() if p["board"]], [])


class ServerConfigTest(RealCase):
    def test_the_users_tmux_conf_does_not_reach_the_dedicated_server(self):
        with open(os.path.join(self._tmp.name, ".tmux.conf"), "w") as f:
            f.write('set -g status-left "FROM-USER-CONF"\nset -g base-index 7\n')
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
        shown = subprocess.run([TMUX, "-L", self.socket, "show-options", "-g"], capture_output=True, text=True,
                               env={**os.environ, "HOME": self._tmp.name}).stdout
        self.assertNotIn("FROM-USER-CONF", shown)
        self.assertNotIn("base-index 7", shown)


class AccountTest(RealCase):
    """A pane gets the SERVER's environment: a server that already holds another master's CLAUDE_CONFIG_DIR must not
    decide the worker's account. The stub writes its own `env` to a file before it behaves like the TUI."""

    def test_the_pane_runs_under_the_masters_account_not_the_one_the_server_holds(self):
        subprocess.run([TMUX, "-L", self.socket, "-f", "/dev/null", "new-session", "-d", "-s", "keep", "sleep", "600"],
                       check=True, env={**os.environ, "CLAUDE_CONFIG_DIR": "/tmp/other"})  # an old server
        shown = subprocess.run([TMUX, "-L", self.socket, "show-environment", "-g", "CLAUDE_CONFIG_DIR"],
                               capture_output=True, text=True).stdout
        self.assertEqual(shown.strip(), "CLAUDE_CONFIG_DIR=/tmp/other")
        stub = self.env["BRIDGE_CLAUDE"]
        for name, mine in (("unset", None), ("set", "/tmp/mine")):
            dump = os.path.join(self._tmp.name, name + ".env")
            self.env["BRIDGE_CLAUDE"] = "sh -c 'env > " + shlex.quote(dump) + "; exec " + stub + " \"$@\"' sh"
            self.env.pop("CLAUDE_CONFIG_DIR", None)
            if mine:
                self.env["CLAUDE_CONFIG_DIR"] = mine
            out = self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
            self.until(lambda: os.path.exists(dump) and os.path.getsize(dump), "the pane's env dump")
            with open(dump) as f:
                got = [l for l in f.read().splitlines() if l.startswith("CLAUDE_CONFIG_DIR")]
            self.assertEqual(got, ["CLAUDE_CONFIG_DIR=" + mine] if mine else [], out)
            self.assertIn("NOTICE\ttmux server has CLAUDE_CONFIG_DIR=/tmp/other", out)
            self.assertIn("acct=" + (os.path.basename(mine) if mine else "default"), self.worker("status", "--name", name))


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


class MasterTest(RealCase):
    """The master runs in a pane of the user's OWN tmux (a private server here, `mit-<pid>-...`): the workers are panes
    of that server, a right-hand column of the master's window. The master is a shell in pane %0 that runs
    `worker.py` (so TMUX, TMUX_PANE and the pane's tty are the real ones); the bridge server of this test's private
    socket must never start."""

    def setUp(self):
        super().setUp()
        self.msock = f"mit-{os.getpid()}-{self.id().split('.')[-1][-10:]}"
        self.addCleanup(self.kill_master)
        self.count = 0

    def kill_master(self):
        subprocess.run([TMUX, "-L", self.msock, "kill-server"], capture_output=True)
        for path in glob.glob(f"/tmp/tmux-{os.getuid()}/{self.msock}") + glob.glob(f"/private/tmp/tmux-{os.getuid()}/{self.msock}"):
            try:
                os.unlink(path)
            except OSError:
                pass

    def mtmux(self, *args):
        return subprocess.run([TMUX, "-L", self.msock, *args], capture_output=True, text=True).stdout

    def open_master(self, width):
        # the server's environment is this process's (it may hold CLAUDE* names, which the pane command unsets) plus
        # what the stub claude needs: the workers are panes of the user's server and get ITS environment
        subprocess.run([TMUX, "-L", self.msock, "-f", "/dev/null", "new-session", "-d", "-s", "master", "-x", str(width), "-y", "50", "sh"],
                       env={**os.environ, "FAKE_TTY_LOG": self.log}, check=True)

    def in_master(self, *args, stdin="hi"):
        """Run `worker.py <args>` from the master pane's shell; its output."""
        self.count += 1
        base = os.path.join(self._tmp.name, f"cmd{self.count}")
        env = ["PATH=" + os.environ["PATH"], "HOME=" + self._tmp.name, "BRIDGE_REGISTRY=" + self.registry,
               "CLAUDE_CODE_HOST_SESSION_ID=" + A, "CLAUDE_CODE_SESSION_ID=cli-" + A[6:10],
               "CLAUDE_CODE_EXECPATH=/Users/x/Library/Application Support/Claude/claude-code/1/x/claude",
               "BRIDGE_TMUX=" + TMUX, "BRIDGE_TMUX_SOCKET=" + self.socket, "BRIDGE_CLAUDE=" + self.env["BRIDGE_CLAUDE"],
               "FAKE_TTY_LOG=" + self.log, "BRIDGE_TMUX_PAUSE=0.3", "BRIDGE_TMUX_BUSY_S=0", "BRIDGE_TMUX_FILE_S=0"]
        command = " ".join(["env", "-i"] + [shlex.quote(e) for e in env] + ['TMUX="$TMUX"', 'TMUX_PANE="$TMUX_PANE"', shlex.quote(sys.executable),
                                                                        "-I", shlex.quote(os.path.join(SKILL, "worker.py"))]
                           + [shlex.quote(x) for x in args] + ["--notes", shlex.quote(self.notes)])
        with open(base + ".sh", "w") as f:
            f.write(f"echo {shlex.quote(stdin)} | {command} > {base}.out 2>&1\ntouch {base}.done\n")
        self.mtmux("send-keys", "-t", "%0", f"sh {base}.sh", "Enter")
        self.until(lambda: os.path.exists(base + ".done"), "the master's command " + " ".join(args), 60)
        with open(base + ".out") as f:
            return f.read()

    def start_worker(self, name, viewer="split"):
        return self.in_master("start", "--name", name, "--cwd", self.repo, "--brief", "-", "--viewer", viewer)

    def panes(self):
        text = self.mtmux("list-panes", "-a", "-F", "#{pane_id} #{window_id} #{pane_left} #{pane_width} #{pane_top} #{pane_height} #{pane_active} #{@worker}")
        return {l.split()[0]: [int(x) if x.isdigit() else x for x in l.split()[1:]] for l in text.splitlines() if l}

    def grid_table(self, label):
        geometry = self.panes()
        print(f"{label}: " + "; ".join(f"{k} {v[0]} {v[2]}x{v[4]}" for k, v in geometry.items()))
        return geometry

    def assert_even(self, geometry, window="@0", master="%0"):
        """Every worker pane is in `window`; the panes of a column are the same height, the columns the same width."""
        workers = {k: v for k, v in geometry.items() if len(v) > 6 and k != master}
        boards = [v for k, v in geometry.items() if len(v) == 6 and k != master]  # no @worker: the status board
        self.assertEqual({v[0] for v in workers.values()}, {window})
        columns = {}
        for k, v in workers.items():
            columns.setdefault(v[1], []).append(v)
        widths = [c[0][2] for c in columns.values()]
        self.assertLessEqual(max(widths) - min(widths), 1, widths)
        for column in columns.values():
            heights = [v[4] for v in column]
            below = [b for b in boards if b[1] == column[0][1]]
            self.assertEqual({v[2] for v in column + below}, {column[0][2]})
            self.assertEqual(sum(heights) + len(heights) - 1 + sum(b[4] + 1 for b in below), 50, heights)
            self.assertLessEqual(max(heights) - min(heights), 1, heights)
        return sorted(len(c) for c in columns.values())

    def test_the_master_pane_keeps_its_width_while_one_to_eight_workers_share_an_even_grid_in_its_window(self):
        self.open_master(200)
        shapes = {1: [1], 2: [2], 3: [3], 4: [4], 5: [5], 6: [3, 3], 7: [3, 4], 8: [4, 4]}  # 100 columns right of the master
        for i in range(1, 9):
            out = self.start_worker(f"w{i}")
            self.assertIn("STARTED", out)
            self.assertIn(f"VIEW\t{i} worker", out)
            geometry = self.grid_table(f"after {i} worker(s)")
            self.assertEqual(geometry["%0"][:5], ["@0", 0, 99, 0, 50])  # the master: never narrower than half, full height
            self.assertEqual(geometry["%0"][5], 1)  # and it keeps the focus
            self.assertEqual(self.assert_even(geometry), shapes[i])
        self.assertEqual(len(self.mtmux("list-windows", "-F", "#{window_id}").split()), 1)  # one window: all eight visible
        self.assertIn("--server", self.mtmux("show-hooks", "-p", "-t", "%1", "pane-died"))
        self.assertEqual(subprocess.run([TMUX, "-L", self.socket, "list-sessions"], capture_output=True).returncode, 1)  # no bridge server
        for left, name in ((7, "w3"), (6, "w6")):  # a worker ends: the rest grows to the same size again (reached from outside tmux)
            self.assertIn("WORKER_STOPPED", self.worker("stop", "--name", name))
            geometry = self.grid_table(f"after stop {name}")
            self.assertEqual(geometry["%0"][:5], ["@0", 0, 99, 0, 50])
            self.assertEqual(sum(self.assert_even(geometry)), left)
        self.assertEqual(self.assert_even(self.panes()), [3, 3])
        # a worker of the master's server, reached from outside tmux (meta.json names the server)
        self.assertEqual(lines(self.worker("status", "--name", "w1"), "CLI_WORKER")[0][2:5], ["alive", "tmux", "%1"])
        self.worker("send", "--name", "w1", "--text", "/exit", "--raw")
        self.until(lambda: self.inbox(self.fid), "the pane-died hook's stop", 20)
        self.assertEqual(self.inbox(self.fid)[0]["text"], "[pane ended, exit status 0]")

    def test_a_dragged_border_stays_until_rebalance_and_workers_of_a_second_window_are_pulled_in(self):
        self.open_master(200)
        for i in range(1, 4):
            self.start_worker(f"w{i}")
        self.mtmux("resize-pane", "-t", "%2", "-y", "5")  # the user drags a border
        out = self.start_worker("w4")
        geometry = self.grid_table("dragged, then w4")
        self.assertIn("manual layout", out)
        self.assertEqual(geometry["%2"][4], 5)
        self.assertIn("4 workers", self.in_master("viewer", "--rebalance"))
        self.assertEqual(self.assert_even(self.grid_table("after --rebalance")), [4])
        self.start_worker("w5", "none")  # a window of its own (--viewer none)
        self.assertNotEqual(self.panes()["%5"][0], "@0")
        self.start_worker("w6")  # the next add pulls it in, and the window it leaves is gone
        self.assertEqual(self.assert_even(self.grid_table("after w6")), [3, 3])
        self.assertEqual(len(self.mtmux("list-windows", "-F", "#{window_id}").split()), 1)

    def test_a_window_under_120_columns_gets_a_tmux_window_not_a_column(self):
        self.open_master(100)
        self.assertIn("STARTED", self.start_worker("w1"))
        geometry = self.panes()
        print("narrow: " + "; ".join(f"{k} win={v[0]} left={v[1]} w={v[2]}" for k, v in geometry.items()))
        self.assertEqual(geometry["%0"][:3], ["@0", 0, 100])  # the master pane was not split
        self.assertNotEqual(geometry["%1"][0], "@0")

    def test_viewer_detach_gives_the_master_the_full_width_and_viewer_brings_the_column_back(self):
        self.open_master(200)
        self.start_worker("w1")
        self.start_worker("w2")
        self.assertIn("VIEWER_DETACHED", self.in_master("viewer", "--detach"))
        geometry = self.panes()
        self.assertEqual(geometry["%0"][:4], ["@0", 0, 200, 0])
        self.assertTrue(geometry["%1"][0] != "@0" and geometry["%2"][0] != "@0")
        self.assertEqual([l[2] for l in map(lambda l: l.split(), self.worker("status").splitlines()) if l[0] == "CLI_WORKER"], ["alive", "alive"])
        self.assertIn("joined=2", self.in_master("viewer"))
        geometry = self.panes()
        self.assertEqual((geometry["%0"][:3], geometry["%1"][:3], geometry["%2"][:3]), (["@0", 0, 99], ["@0", 100, 100], ["@0", 100, 100]))
        for pane in ("%1", "%2"):  # the user closes the column: the master is full width again, the next worker re-splits
            self.mtmux("kill-pane", "-t", pane)
        self.assertEqual(self.panes()["%0"][:4], ["@0", 0, 200, 0])
        self.start_worker("w3")
        self.assertEqual(self.panes()["%3"][:3], ["@0", 100, 100])

    def test_a_zoomed_master_stays_zoomed_when_a_worker_starts(self):
        self.open_master(200)
        self.start_worker("w1")
        self.mtmux("resize-pane", "-Z", "-t", "%0")
        self.start_worker("w2")
        self.assertEqual(self.mtmux("display-message", "-p", "-t", "%0", "#{window_zoomed_flag}").strip(), "1")
        self.assertEqual(self.mtmux("list-panes", "-t", "@0", "-F", "#{pane_id}").split(), ["%0", "%1", "%2"])


if __name__ == "__main__":
    unittest.main()
