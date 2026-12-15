"""Opt-in (BRIDGE_REAL_ITERM_WEB=1): the web view of an iTerm tab against the real iTerm, the real Tailscale address and
a real websocket client. The test creates its OWN throwaway iTerm window (a master pane and one split), identifies it by
id, streams it through `termweb.py start` (bound to this Mac's Tailscale IPv4, connecting from this Mac), checks the
layout, the screen text, a split and a closed pane, typing with --write and its refusal without it, the rejected
requests, and closes its window. It never reads, writes into or closes another window, tab or session, and never runs
tmux. Needs: iTerm running with its API enabled, `termweb.py setup` done, Tailscale up. Skipped in the default run."""
import json
import os
import subprocess
import sys
import threading
import time
import unittest

from helpers import A, SKILL, ProjectCase

VENV = os.path.expanduser("~/.claude/session-bridge/termweb-venv")
PY = os.path.join(VENV, "bin", "python")
CLIENT = os.path.join(SKILL, "tests", "real_termweb_client.py")


def osa(script):
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError("osascript: " + r.stderr)
    return r.stdout.strip()


def ready():
    if not os.access(PY, os.X_OK) or subprocess.run(["which", "osascript"], capture_output=True).returncode:
        return False
    if subprocess.run(["osascript", "-e", 'application "iTerm" is running'], capture_output=True, text=True).stdout.strip() != "true":
        return False
    return subprocess.run([PY, "-I", "-c", "import iterm2, websockets"], capture_output=True).returncode == 0


class Stream:
    """The streaming client process and a mirror of what it received."""

    def __init__(self, url):
        self.proc = subprocess.Popen([PY, "-I", CLIENT, "stream", url], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, bufsize=1)
        self.msgs, self.screens, self.lock = [], {}, threading.Lock()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                self.msgs.append(m)
                p = m.get("p")
                if m.get("t") == "snap":
                    self.screens[p] = [self.text(r) for r in m["lines"]]
                elif m.get("t") == "diff" and p in self.screens:
                    for i, runs in m["set"].items():
                        while len(self.screens[p]) <= int(i):
                            self.screens[p].append("")
                        self.screens[p][int(i)] = self.text(runs)

    @staticmethod
    def text(runs):
        return "".join(r[0] for r in runs)

    def send(self, frame):
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()

    def wait(self, pred, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                hit = pred(self)
            if hit:
                return hit
            time.sleep(0.1)
        with self.lock:
            tail = self.msgs[-6:]
        raise AssertionError(f"timed out; last messages: {json.dumps(tail)[:1500]}")

    def last(self, kind):
        found = [m for m in self.msgs if m.get("t") == kind]
        return found[-1] if found else None

    def screen_has(self, pid, needle):
        return any(needle in row for row in self.screens.get(pid, []))

    def close(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.flush()
        except OSError:
            pass
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@unittest.skipUnless(os.environ.get("BRIDGE_REAL_ITERM_WEB") == "1" and ready(), "set BRIDGE_REAL_ITERM_WEB=1 (needs iTerm, Tailscale, termweb.py setup)")
class RealTermwebTest(ProjectCase):
    def setUp(self):
        super().setUp()
        if "fish" in os.environ.get("SHELL", ""):
            self.skipTest("the probe types POSIX shell syntax into the iTerm window")
        self.git_init()
        self.create("web", me=A)
        self.wid = None
        self.streams = []
        self.addCleanup(self.cleanup)
        made = osa('tell application "iTerm"\n set w to (create window with default profile)\n set s to current session of w\n'
                   ' return (id of w as text) & " " & (unique id of s)\nend tell').split()
        self.wid, self.master = made
        self.second = osa('tell application "iTerm"\n set w to (first window whose id is %s)\n tell current session of w\n'
                          ' set n to (split vertically with default profile)\n end tell\n return unique id of n\nend tell' % self.wid)
        time.sleep(1.0)

    def cleanup(self):
        for s in self.streams:
            s.close()
        self.termweb("stop")
        if self.wid:
            osa(f'tell application "iTerm" to close (windows whose id is {self.wid})')

    def termweb(self, *args):
        env = {"HOME": os.path.expanduser("~"), "BRIDGE_TERMWEB_VENV": VENV, "PATH": os.environ["PATH"]}
        return self.run_script("termweb.py", list(args) + ["--notes", self.notes], extra_env=env, timeout=60)

    def start(self, *flags):
        r = self.termweb("start", "--session", self.master, *flags)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = next(l for l in r.stdout.splitlines() if l.startswith("TERMWEB_STARTED"))
        return line.split("\t")[2], line

    def new_url(self):
        r = self.termweb("url")
        self.assertEqual(r.returncode, 0, r.stdout)
        return r.stdout.split("\t")[1]

    def stream(self, url):
        s = Stream(url)
        self.streams.append(s)
        return s

    def probe(self, url, what):
        r = subprocess.run([PY, "-I", CLIENT, "probe", url, what], capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def pane_text(self, uid):
        return osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
                   ' if unique id of s is "%s" then return text of s\n end repeat\nend tell' % (self.wid, uid))

    def type_in_pane(self, uid, text):
        osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
            ' if unique id of s is "%s" then tell s to write text "%s"\n end repeat\nend tell' % (self.wid, uid, text))

    def test_read_only_then_write_streaming_of_a_real_tab(self):
        # ---- read-only start (the default): layout and screen arrive, input is refused
        url, line = self.start()
        self.assertIn("\tread-only\t", line)
        self.assertRegex(url, r"^http://100\.\d+\.\d+\.\d+:\d+/#c=")
        self.assertEqual(self.pane_ids_in_window(), {self.master, self.second})
        ro = self.stream(url)
        hello = ro.wait(lambda s: s.last("hello"))
        self.assertEqual(hello["mode"], "read-only")
        layout = ro.wait(lambda s: s.last("layout"))
        self.assertEqual(set(layout["panes"]), {self.master, self.second})
        self.assertTrue(layout["tree"]["v"])
        self.type_in_pane(self.master, "echo RO_VISIBLE_$((6*7))")
        ro.wait(lambda s: s.screen_has(self.master, "RO_VISIBLE_42"))
        ro.send({"t": "in", "p": self.master, "d": "echo RO_TYPED_$((6*7))\r"})
        ro.send({"t": "key", "p": self.master, "k": "enter"})
        err = ro.wait(lambda s: next((m for m in s.msgs if m.get("t") == "err" and "read-only" in m["m"]), None))
        self.assertEqual(err["p"], self.master)
        time.sleep(1.5)
        self.assertNotIn("RO_TYPED_42", self.pane_text(self.master))
        print("EVIDENCE read-only refused:", err["m"])
        ro.close()
        self.assertIn("TERMWEB_STOPPED", self.termweb("stop").stdout)

        # ---- write start
        url, line = self.start("--write")
        self.assertIn("WRITE (typing on)", line)
        w = self.stream(url)
        self.assertEqual(w.wait(lambda s: s.last("hello"))["mode"], "write")
        w.wait(lambda s: s.last("layout") and s.screens.get(self.master) is not None and s.screens.get(self.second) is not None)
        print("EVIDENCE layout:", json.dumps(w.last("layout")["tree"]), "panes", len(w.last("layout")["panes"]))
        w.send({"t": "in", "p": self.master, "d": "echo WEB_TYPED_$((6*7))"})
        w.send({"t": "key", "p": self.master, "k": "enter"})
        w.wait(lambda s: s.screen_has(self.master, "WEB_TYPED_42"))
        self.assertIn("WEB_TYPED_42", self.pane_text(self.master))
        self.assertNotIn("WEB_TYPED_42", self.pane_text(self.second))  # input went only to the named pane
        print("EVIDENCE typed text delivered to the master pane:", [r for r in w.screens[self.master] if "WEB_TYPED_42" in r][:1])
        w.send({"t": "in", "p": self.master, "d": "echo MULTI_A\necho MULTI_B_$((6*7))"})  # one frame, two lines
        w.send({"t": "key", "p": self.master, "k": "enter"})
        w.wait(lambda s: s.screen_has(self.master, "MULTI_B_42"))
        w.send({"t": "in", "p": self.master, "d": "sleep 30"})
        w.send({"t": "key", "p": self.master, "k": "enter"})
        time.sleep(1)
        w.send({"t": "key", "p": self.master, "k": "ctrl-c"})
        w.wait(lambda s: s.screen_has(self.master, "^C"))
        w.send({"t": "in", "p": "NOT-A-PANE-OF-THE-TAB", "d": "x"})
        w.wait(lambda s: next((m for m in s.msgs if m.get("t") == "err" and m["m"] == "unknown pane"), None))

        # ---- layout follows a split and a closed pane
        third = osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
                    ' if unique id of s is "%s" then\n tell s to set n to (split horizontally with default profile)\n return unique id of n\n'
                    ' end if\n end repeat\nend tell' % (self.wid, self.second))
        w.wait(lambda s: third in (s.last("layout") or {}).get("panes", {}), 20)
        self.assertEqual(len(w.last("layout")["panes"]), 3)
        w.wait(lambda s: s.screens.get(third) is not None)
        print("EVIDENCE layout after split:", json.dumps(w.last("layout")["tree"]))
        osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
            ' if unique id of s is "%s" then tell s to close\n end repeat\nend tell' % (self.wid, third))
        w.wait(lambda s: any(m.get("t") == "gone" and m["p"] == third for m in s.msgs), 20)
        w.wait(lambda s: third not in s.last("layout")["panes"])
        w.send({"t": "in", "p": third, "d": "x"})
        w.wait(lambda s: next((m for m in s.msgs if m.get("t") == "err" and m["m"] == "unknown pane" and m.get("p") == third), None))
        print("EVIDENCE gone + layout after closing a pane: panes", len(w.last("layout")["panes"]))

        # ---- rejected requests (each with a fresh code)
        for what in ("badcookie", "badorigin", "noorigin", "badhost"):
            res = self.probe(self.new_url(), what)
            self.assertEqual(res["result"], "refused", (what, res))
            print("EVIDENCE", what, res)
        reuse = self.probe(self.new_url(), "reuse")
        self.assertEqual((reuse["first"], reuse["second"]), (204, 403))
        self.assertEqual(self.probe(self.new_url(), "nocode")["status"], 403)
        w.close()
        stopped = self.termweb("stop")
        self.assertIn("TERMWEB_STOPPED", stopped.stdout)
        self.assertIn("TERMWEB_STATUS\tstopped", self.termweb("status").stdout)

    def pane_ids_in_window(self):
        text = osa('tell application "iTerm"\n set w to (first window whose id is %s)\n set o to ""\n repeat with s in sessions of current tab of w\n'
                   ' set o to o & (unique id of s) & " "\n end repeat\n return o\nend tell' % self.wid)
        return set(text.split())

    def grid(self, uid):
        out = osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
                  ' if unique id of s is "%s" then return ((columns of s as text) & "x" & (rows of s as text))\n end repeat\nend tell' % (self.wid, uid))
        cols, rows = out.split("x")
        return int(cols), int(rows)

    def grids(self):
        return {uid: self.grid(uid) for uid in (self.master, self.second, self.third)}

    def wait_for(self, check, what, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            got = check()
            if got:
                return got
            time.sleep(0.2)
        raise AssertionError("timed out waiting for " + what)

    def test_reflow_resizes_the_real_pane_the_app_sees_it_and_every_way_out_restores_it(self):
        self.third = self.split_second()
        time.sleep(1.0)
        original = self.grids()
        print("EVIDENCE original grids", original)
        url, _ = self.start()  # read-only: a resize is refused
        ro = self.stream(url)
        ro.wait(lambda s: s.last("hello"))
        ro.send({"t": "reflow", "p": self.master, "cols": 100, "rows": 30})
        ro.wait(lambda s: next((m for m in s.msgs if m.get("t") == "err" and "read-only" in m["m"]), None))
        time.sleep(1.0)
        self.assertEqual(self.grids(), original)
        ro.close()
        self.termweb("stop")

        url, _ = self.start("--write")
        w = self.stream(url)
        w.wait(lambda s: s.last("layout"))
        # (1) resize the master pane: the real grid, the layout the page gets, the screen frame and the app inside all agree
        w.send({"t": "reflow", "p": self.master, "cols": 100, "rows": 30})
        w.wait(lambda s: (s.last("layout") or {"panes": {}})["panes"].get(self.master, {}).get("cols") == 100)
        layout = w.last("layout")["panes"][self.master]
        self.assertEqual((layout["cols"], layout["rows"]), (100, 30))
        snap = w.wait(lambda s: next((m for m in reversed(s.msgs) if m.get("t") == "snap" and m["p"] == self.master and m["cols"] == 100), None))
        self.assertEqual((snap["cols"], snap["rows"], len(snap["lines"])), (100, 30, 30))
        self.assertEqual(self.grid(self.master), (100, 30))
        self.type_in_pane(self.master, "clear; stty size")
        self.wait_for(lambda: "30 100" in self.pane_text(self.master), "the app in the pane to see 30 rows x 100 cols")
        grown = self.grids()
        print("EVIDENCE after reflow master 100x30:", grown)
        # (2) the user picks another pane: the first goes back to its original size in the same layout change
        w.send({"t": "reflow", "p": self.second, "cols": 60, "rows": 12})
        w.wait(lambda s: (s.last("layout") or {"panes": {}})["panes"].get(self.second, {}).get("cols") == 60)
        time.sleep(1.0)
        now = self.grids()
        self.assertEqual(now[self.master][0], original[self.master][0])
        self.assertEqual(now[self.second][0], 60)
        self.assertEqual(now[self.third][0], 60)  # stacked in the same column: one width
        print("EVIDENCE after switching to second 60x12:", now)
        # (3) off restores every pane exactly
        w.send({"t": "reflow", "off": True})
        self.wait_for(lambda: self.grids() == original, "the original grids after off")
        self.type_in_pane(self.master, "clear; stty size")
        self.wait_for(lambda: ("%d %d" % (original[self.master][1], original[self.master][0])) in " ".join(self.pane_text(self.master).split()), "the app to see the original size again")
        # (4) a dropped connection restores
        w.send({"t": "reflow", "p": self.master, "cols": 90, "rows": 25})
        self.wait_for(lambda: self.grid(self.master) == (90, 25), "90x25")
        w.close()
        self.wait_for(lambda: self.grids() == original, "the original grids after the page disconnected")
        w2 = self.stream(self.new_url())
        w2.wait(lambda s: s.last("layout"))
        # (5) a server stop restores
        w2.send({"t": "reflow", "p": self.master, "cols": 90, "rows": 25})
        self.wait_for(lambda: self.grid(self.master) == (90, 25), "90x25 again")
        state = os.path.join(self.notes, "state", "termweb.json")
        with open(state) as f:
            saved = json.load(f)["reflow_orig"]
        self.assertEqual({k: tuple(v) for k, v in saved["sizes"].items()}, original)  # no secret, just sizes
        self.assertIn("TERMWEB_STOPPED", self.termweb("stop").stdout)
        self.wait_for(lambda: self.grids() == original, "the original grids after stop")
        # (6) a server that is killed hard: stop of the next run puts the pane back
        url, _ = self.start("--write")
        w3 = self.stream(url)
        w3.wait(lambda s: s.last("layout"))
        w3.send({"t": "reflow", "p": self.master, "cols": 90, "rows": 25})
        self.wait_for(lambda: self.grid(self.master) == (90, 25), "90x25 a third time")
        with open(state) as f:
            os.kill(json.load(f)["pid"], 9)
        time.sleep(0.5)
        self.assertEqual(self.grid(self.master), (90, 25))  # nobody restored it: the server is dead
        self.assertIn("TERMWEB_STOPPED", self.termweb("stop").stdout)
        self.wait_for(lambda: self.grids() == original, "the original grids after stop of a killed server")
        print("EVIDENCE restored exactly after off, disconnect, stop and kill -9 + stop:", self.grids())

    def split_second(self):
        return osa('tell application "iTerm"\n set w to (first window whose id is %s)\n repeat with s in sessions of current tab of w\n'
                   ' if unique id of s is "%s" then\n tell s\n set n to (split horizontally with default profile)\n end tell\n return unique id of n\n'
                   ' end if\n end repeat\nend tell' % (self.wid, self.second))

    def test_a_non_tailscale_bind_is_refused(self):
        for bind in ("0.0.0.0", "127.0.0.1", "::"):
            r = subprocess.run([PY, "-I", os.path.join(SKILL, "termweb_server.py"), "--notes", self.notes, "--bind", bind,
                                "--session", self.master, "--ctl", os.path.join(self._tmp.name, "c.sock")],
                               capture_output=True, text=True, timeout=30, env={"PATH": os.environ["PATH"], "HOME": os.path.expanduser("~")})
            self.assertEqual(r.returncode, 2)
            self.assertIn("ERROR\trefusing to bind", r.stderr)
            print("EVIDENCE bind refused:", bind, r.stderr.strip())


if __name__ == "__main__":
    unittest.main()
