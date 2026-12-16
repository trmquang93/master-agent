"""Shared test fixtures: a temp project, and the scripts run as the skill runs them (python3 -I)."""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SKILL)  # tests import bridge_common for time helpers
sys.dont_write_bytecode = True

A = "local_aaaa1111-0000-0000-0000-000000000000"
B = "local_bbbb2222-0000-0000-0000-000000000000"
C = "local_cccc3333-0000-0000-0000-000000000000"
W1 = "local_11111111-0000-0000-0000-000000000000"
W2 = "local_22222222-0000-0000-0000-000000000000"


class ProjectCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = os.path.realpath(os.path.join(self._tmp.name, "repo"))
        self.notes = os.path.join(self.repo, ".claude", "session-bridge-notes")
        self.registry = os.path.join(self._tmp.name, "bridges.json")
        os.makedirs(self.repo)

    def script_env(self, me=A, app="Claude", cli=None, extra_env=None):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self._tmp.name,
            "BRIDGE_REGISTRY": self.registry,
            "CLAUDE_CODE_SESSION_ID": cli or "cli-" + (me or "none")[6:10],
            "CLAUDE_CODE_EXECPATH": f"/Users/x/Library/Application Support/{app}/claude-code/1/x/claude",
            # no test reaches the real tmux server or iTerm: a test that wants them names a fake (fake_tmux.py)
            "BRIDGE_TMUX": "/nonexistent/tmux",
            "BRIDGE_OSASCRIPT": "/nonexistent/osascript",
            # nor the real claude (`claude agents` in a CLI host): a test that wants one names a fake
            "BRIDGE_CLAUDE": "/nonexistent/claude",
            # the PR lane (gh every minute) runs only in the tests that ask for it
            "BRIDGE_PR_POLL_EVERY": "0",
        }
        if me:
            env["CLAUDE_CODE_HOST_SESSION_ID"] = me
        env.update(extra_env or {})
        return env

    def run_script(self, script, args, me=A, app="Claude", cli=None, stdin="", extra_env=None, timeout=30, cwd=None):
        env = self.script_env(me, app, cli, extra_env)
        return subprocess.run([sys.executable, "-I", os.path.join(SKILL, script)] + args,
                              input=stdin, capture_output=True, text=True, env=env, timeout=timeout, cwd=cwd)

    def popen_script(self, script, args, me=A, stdin="", extra_env=None):
        """A script left running (to signal it): (Popen, collect(sig=None, timeout=30) -> output)."""
        p = subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, script)] + args, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=self.script_env(me, extra_env=extra_env))
        self.addCleanup(lambda: p.poll() is None and p.kill())
        p.stdin.write(stdin)
        p.stdin.close()

        def collect(sig=None, timeout=30):
            if sig:
                p.send_signal(sig)
            return p.communicate(timeout=timeout)[0]
        return p, collect

    def focus(self, cmd, *args, ok=True, **kw):
        r = self.run_script("focus.py", [cmd, "--notes", self.notes] + list(args), **kw)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def tool(self, script, *args, ok=True, **kw):
        r = self.run_script(script, list(args), **kw)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def inbox(self, fid):
        path = self.path("focus", fid, "state", "inbox.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def git_init(self, repo=None):
        repo = repo or self.repo
        os.makedirs(repo, exist_ok=True)
        for args in (["init", "-q", "-b", "main"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", repo] + args, check=True, capture_output=True)

    def worktree(self, branch):
        path = os.path.join(self.repo, ".claude", "worktrees", branch.replace("/", "-"))
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-q", "-b", branch, path],
                       check=True, capture_output=True)
        return path

    def memory(self, cmd, *args, ok=True, **kw):
        r = self.run_script("memory.py", [cmd, "--notes", self.notes] + list(args), **kw)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    # -- reading state -----------------------------------------------------
    def path(self, *parts):
        return os.path.join(self.notes, *parts)

    def read(self, *parts):
        with open(self.path(*parts)) as f:
            return f.read()

    def data(self, *parts):
        return json.loads(self.read(*parts))

    def write(self, text, *parts):
        os.makedirs(os.path.dirname(self.path(*parts)), exist_ok=True)
        with open(self.path(*parts), "w") as f:
            f.write(text)

    def focus_ids(self):
        d = self.path("focus")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def record(self, fid):
        return self.data("focus", fid, "focus.json")

    def create(self, title, me=A, **kw):
        out = self.focus("join", "--title", title, "--new", me=me, **kw)
        for line in out.splitlines():
            if line.startswith("CREATED\t"):
                return line.split("\t")[1]
        self.fail("no focus created: " + out)

    def age(self, fid, minutes, attached_minutes=None):
        """Move a focus's heartbeat (and attach time) into the past."""
        rec = self.record(fid)
        now = datetime.datetime.now(datetime.timezone.utc)
        rec["session"]["heartbeat"] = (now - datetime.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        if attached_minutes is not None:
            rec["session"]["attached"] = (now - datetime.timedelta(minutes=attached_minutes)).isoformat(
                timespec="seconds")
        self.write(json.dumps(rec), "focus", fid, "focus.json")


def lines(out, tag):
    """The output lines that start with `tag`, split into fields."""
    return [line.split("\t") for line in out.splitlines() if line.split("\t")[0] == tag]


def sessions(*pairs):
    """list_sessions JSON: (sessionId, archived)."""
    return json.dumps([{"sessionId": s, "isArchived": archived, "isRunning": False} for s, archived in pairs])
