"""The plain CLI has no List sessions: its sweep, focus.py and reports.py read `claude agents --json --all` instead
(a fake claude, tests/fake_claude.py), and never ask the master for a tool it does not have."""
import json
import os
import sys
import time
import unittest
from unittest import mock

from helpers import A, SKILL, W1, W2, lines
from test_sweep import SweepCase

sys.path.insert(0, SKILL)
import focus  # noqa: E402

FAKE = f"{sys.executable} {os.path.join(SKILL, 'tests', 'fake_claude.py')}"
CLI = "xyz"
STARTED = 1_800_000_000_000  # ms


class CliSessionsCase(SweepCase):
    def setUp(self):
        super().setUp()
        self.full_config()
        self.agents = os.path.join(self._tmp.name, "agents.json")
        self.cli_fid = self.create("cli", me=None, cli=CLI)
        self.focus("own", "--worker", W1, "--name", "api", me=None, cli=CLI)

    def live(self, *rows):
        with open(self.agents, "w") as f:
            json.dump(list(rows), f)

    def row(self, sid, name="n", status="idle", **extra):
        return {"pid": 1, "cwd": "/x/repo", "kind": "interactive", "startedAt": STARTED, "sessionId": sid,
                "name": name, "status": status, **extra}

    def env(self, **extra):
        return {"BRIDGE_CLAUDE": FAKE, "FAKE_AGENTS": self.agents, **extra}

    def cli_sweep(self, *args, env=None):
        base = {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake,
                "https_proxy": "http://127.0.0.1:9", **(env if env is not None else self.env())}
        for name, data in (("gh.json", self.github), ("glab.json", self.glab)):
            with open(os.path.join(self.fake, name), "w") as f:
                json.dump(data, f)
        return self.tool("sweep.py", "--notes", self.notes, *args, me=None, cli=CLI, extra_env=base)

    def cache(self):
        path = self.path("state", "sessions.json")
        return self.data("state", "sessions.json")["sessions"] if os.path.exists(path) else None


class SweepTest(CliSessionsCase):
    def test_cli_sweep_never_prints_sessions_and_fills_the_cache_from_claude_agents(self):
        self.live(self.row("s-1", "api", "busy"), self.row("s-2", "web", "idle"), {"pid": 3, "status": "idle"})
        outs = [self.cli_sweep() for _ in range(7)] + [self.cli_sweep("--verbose")]
        for out in outs:
            self.assertNotIn("SESSIONS", out)
            self.assertNotIn("List sessions", out)
        rows = {r["sessionId"]: r for r in self.cache()}  # the row with no sessionId is dropped
        self.assertEqual(set(rows), {"s-1", "s-2", "cli_s-1", "cli_s-2"})  # bare and cli_<id> rows
        self.assertEqual(rows["s-1"], {"sessionId": "s-1", "name": "api", "title": "api", "cwd": "/x/repo",
                                       "isArchived": False, "isRunning": True,
                                       "lastActivityAt": "2027-01-15T08:00:00+00:00"})
        self.assertFalse(rows["s-2"]["isRunning"])

    def test_the_cache_is_filled_by_the_third_sweep_not_before(self):
        self.live(self.row("s-1"))
        self.cli_sweep()
        self.cli_sweep()
        self.assertIsNone(self.cache())
        self.cli_sweep()
        self.assertEqual([r["sessionId"] for r in self.cache()], ["s-1", "cli_s-1"])

    def test_a_missing_failing_or_garbled_claude_stays_quiet(self):
        self.live(self.row("s-1"))
        broken = {"missing": {"BRIDGE_CLAUDE": "/nonexistent/claude"},
                  "garbled": {"BRIDGE_CLAUDE": "/bin/echo"},  # prints "agents --json --all", exit 0
                  "failing": self.env(FAKE_AGENTS=os.path.join(self._tmp.name, "nope.json"))}  # exit 1
        for label, env in broken.items():
            with self.subTest(label):
                for _ in range(3):
                    out = self.cli_sweep(env=env)
                    self.assertLessEqual(set(out.split()), {"QUIET"}, out)  # no ERROR, NOTICE or SESSIONS
                self.assertIsNone(self.cache())

    def test_a_slow_claude_agents_gives_up(self):
        self.live(self.row("s-1"))
        with mock.patch.dict(os.environ, {"BRIDGE_CLAUDE": FAKE, "FAKE_AGENTS": self.agents,
                                          "FAKE_AGENTS_SLEEP": "3"}):
            started = time.monotonic()
            self.assertIsNone(focus.claude_sessions(timeout=0.5))
            self.assertLess(time.monotonic() - started, 2.5)

    def test_a_desktop_host_still_prints_sessions_every_third_sweep_and_asks_no_claude(self):
        self.live(self.row("s-1"))
        printed = [self.sweep(A, env=self.env()).split() for _ in range(6)]
        self.assertEqual(printed, [["QUIET"], ["QUIET"], ["QUIET", "SESSIONS"]] * 2)
        self.assertIsNone(self.cache())  # the desktop cache is the hook's, from List sessions


class FocusAndReportsTest(CliSessionsCase):
    def cli_focus(self, cmd, *args, ok=True, env=None):
        return self.focus(cmd, *args, ok=ok, me=None, cli=CLI, extra_env=env if env is not None else self.env())

    def test_prune_in_a_cli_host_reads_claude_agents_instead_of_raising(self):
        self.live(self.row(W1))
        out = self.cli_focus("prune")
        self.assertNotIn("NEED_SESSIONS", out)
        self.assertNotIn("NOTICE", out)
        self.assertEqual({r["sessionId"] for r in self.cache()}, {W1, "cli_" + W1})

    def test_prune_with_no_claude_agents_goes_on_with_one_notice(self):
        out = self.cli_focus("prune", env={"BRIDGE_CLAUDE": "/nonexistent/claude"})
        self.assertNotIn("ERROR", out)
        self.assertEqual(len(lines(out, "NOTICE")), 1)
        self.assertNotIn("List sessions", out)

    def test_desktop_prune_without_a_list_still_needs_sessions(self):
        self.live(self.row(W1))
        r = self.focus("prune", me=A, ok=False, extra_env=self.env())
        self.assertIn("NEED_SESSIONS", r)

    def test_reports_in_a_cli_host_read_claude_agents(self):
        self.live(self.row(W1, "api", "idle"), self.row(W2, "other", "busy"))
        out = self.tool("reports.py", "--notes", self.notes, me=None, cli=CLI, extra_env=self.env())
        self.assertEqual([l[1] for l in lines(out, "READ")], [W1])
        self.assertNotIn("NEED_SESSIONS", out)

    def test_reports_with_no_claude_agents_is_a_notice_not_an_error(self):
        out = self.tool("reports.py", "--notes", self.notes, me=None, cli=CLI,
                        extra_env={"BRIDGE_CLAUDE": "/nonexistent/claude"})
        self.assertEqual(len(lines(out, "NOTICE")), 1)
        self.assertNotIn("ERROR", out)


CLI_W = "cli_33333333-0000-0000-0000-000000000000"  # how worker.py owns a real CLI worker
CLI_SID = CLI_W[4:]


class OwnedCliWorkerTest(CliSessionsCase):
    """worker.py owns a CLI worker as cli_<session id>; `claude agents` rows carry the bare id."""

    def setUp(self):
        super().setUp()
        self.focus("own", "--worker", CLI_W, "--name", "real", me=None, cli=CLI)

    def reports(self):
        return lines(self.tool("reports.py", "--notes", self.notes, me=None, cli=CLI, extra_env=self.env()), "READ")

    def age_cache(self):
        data = self.data("state", "sessions.json")
        data["at"] = common_iso(-120)  # 2 minutes old: stale for a CLI host, fresh under the old 10 minutes
        with open(self.path("state", "sessions.json"), "w") as f:
            json.dump(data, f)

    def test_reports_read_an_owned_cli_worker_once_per_turn(self):
        self.live(self.row(CLI_SID, "real", "busy"))
        self.assertEqual(self.reports(), [])  # running: nothing to read yet
        self.age_cache()
        self.live(self.row(CLI_SID, "real", "idle"))
        self.assertEqual([l[1] for l in self.reports()], [CLI_W])
        self.assertEqual(self.reports(), [])  # already read

    def test_a_new_turn_is_read_again_from_the_transcript_mtime(self):
        projects = os.path.join(self._tmp.name, ".claude", "projects", "x")
        os.makedirs(projects)
        transcript = os.path.join(projects, CLI_SID + ".jsonl")
        open(transcript, "w").close()
        os.utime(transcript, (1_800_000_000, 1_800_000_000))
        self.live(self.row(CLI_SID, "real", "idle"))
        self.assertEqual(len(self.reports()), 1)
        os.utime(transcript, (1_800_000_100, 1_800_000_100))  # the worker answered another turn
        self.age_cache()
        self.assertEqual(len(self.reports()), 1)

    def test_status_changes_show_within_a_minute_not_ten(self):
        self.live(self.row(CLI_SID, "real", "busy"))
        self.assertEqual(self.reports(), [])
        self.age_cache()
        self.live(self.row(CLI_SID, "real", "idle"))
        self.assertEqual([l[1] for l in self.reports()], [CLI_W])

    def test_prune_and_status_list_an_owned_cli_worker_as_present_not_archived(self):
        self.live(self.row(CLI_SID, "real", "idle"))
        env = {"HOME": self._tmp.name, "CLAUDE_CODE_SESSION_ID": CLI, "BRIDGE_CLAUDE": FAKE, "FAKE_AGENTS": self.agents}
        with mock.patch.dict(os.environ, env):
            listed = focus.read_sessions(None, self.notes)
        self.assertIs(listed.get(CLI_W), False)  # what prune / status_of key on: the owned id, in the list


def common_iso(offset_s):
    import datetime
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset_s)).isoformat()


if __name__ == "__main__":
    unittest.main()
