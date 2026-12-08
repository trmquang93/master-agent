import json
import os
import pwd
import subprocess
import sys
import time
import unittest

import sweep
from helpers import A, B, SKILL, W1, W2, ProjectCase, lines

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.path.join(os.environ["FAKE_DIR"], "gh.json"))).get(os.path.realpath("."), {})
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(json.dumps(data.get(args[args.index("--state") + 1], [])))
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"files": [{"path": p} for p in data.get("files", {}).get(args[2], [])]}))
else:
    sys.exit("unexpected gh " + " ".join(args))
'''
FAKE_SSH = '''#!/bin/sh
echo "$@" >> "$FAKE_DIR/ssh.log"
cat "$FAKE_DIR/cd.txt"
'''


def pr(number, branch, verdict=None, draft=False, sha="a" * 40):
    reviews = []
    if verdict:
        reviews = [{"author": {"login": "robot"}, "body": f"{verdict}\n<!-- pr-reviewer:sha={sha} -->"}]
    return {"number": number, "title": f"PR {number}", "isDraft": draft, "mergeable": "MERGEABLE",
            "headRefName": branch, "headRefOid": sha, "reviews": reviews}


def merged(number, branch):
    return {"number": number, "title": f"PR {number}", "headRefName": branch, "mergeCommit": {"oid": "b" * 40}}


class SweepCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.docs = os.path.realpath(os.path.join(self._tmp.name, "docs"))
        os.makedirs(self.docs)
        self.fake = os.path.join(self._tmp.name, "fake")
        os.makedirs(self.fake)
        for name, body in (("gh", FAKE_GH), ("ssh", FAKE_SSH)):
            path = os.path.join(self.fake, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        self.github = {self.repo: {}, self.docs: {}}
        self.cd("ok")
        self.a = self.create("web", me=A)
        self.b = self.create("ios", me=B)
        self.age(self.a, 1, attached_minutes=90)  # A holds the duty
        self.age(self.b, 1, attached_minutes=50)

    def config(self, **values):
        self.write(json.dumps({"repo": self.repo, **values}), "config.json")

    def full_config(self):
        self.config(docs=self.docs, bot="robot", cd_host="cdbox", cd_command="cd-status",
                    deploy_prefixes=["apps/"])

    def cd(self, result, running="no", live="c" * 12):
        with open(os.path.join(self.fake, "cd.txt"), "w") as f:
            f.write(f"paused: no\nlast run: 2026 result={result}\n"
                    f"last poll: {__import__('time').strftime('%Y-%m-%dT%H:%M:%SZ', __import__('time').gmtime())}\n"
                    f"running: {running}\nstaging: x (live {live})\nproduction: x (live {live})\n")

    def sweep(self, me, *args, ok=True):
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)
        env = {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake}
        return self.tool("sweep.py", "--notes", self.notes, *args, me=me, extra_env=env, ok=ok)

    def own(self, me, worker, *args):
        self.focus("own", "--worker", worker, *args, me=me)

    def actions(self, out):
        head = out.split("--- ")[0]
        return [(l.split("\t")[0], l.split("\t")[1].split()[0]) for l in head.splitlines() if "\t" in l]


class OwnershipTest(SweepCase):
    def test_sweep_does_not_consume_other_focus(self):
        self.full_config()
        self.own(B, W1, "--branch", "feat/ios")
        self.github[self.repo]["open"] = [pr(5, "feat/ios", "Not ready")]
        self.assertEqual(self.actions(self.sweep(A)), [])
        out = self.sweep(B)
        self.assertEqual(self.actions(out), [("ROUTE", "#5")])
        self.assertIn(f"worker={W1}", out)
        self.assertEqual(self.actions(self.sweep(B)), [])

    def test_owner_by_pr_number_and_by_worktree(self):
        self.full_config()
        tree = self.worktree("feat/tree")
        self.own(B, W1, "--pr", "6")
        self.own(B, W2, "--worktree", tree)
        self.github[self.repo]["open"] = [pr(6, "x", "Not ready"), pr(7, "feat/tree", "Undecided")]
        self.assertEqual(self.actions(self.sweep(A)), [])
        self.assertEqual(self.actions(self.sweep(B)), [("ROUTE", "#6"), ("ROUTE", "#7")])

    def test_unowned_goes_to_duty_only(self):
        self.full_config()
        self.github[self.repo]["open"] = [pr(8, "someone/else", "Not ready")]
        self.github[self.docs]["open"] = [{"number": 3, "title": "guide", "isDraft": False, "mergeable": "MERGEABLE"}]
        self.cd("failed")
        self.assertEqual(self.actions(self.sweep(B)), [])
        self.assertEqual(self.actions(self.sweep(A)),
                         [("ROUTE", "#8"), ("MERGE_DOCS", "docs#3"), ("CD_ALERT", "cd")])
        self.age(self.a, 60)  # the duty passes; what was reported stays reported
        self.assertEqual(self.actions(self.sweep(B)), [])

    def test_owned_docs_pr_goes_to_its_owner(self):
        self.full_config()
        self.own(B, W1, "--docs-pr", "3")
        self.github[self.docs]["open"] = [{"number": 3, "title": "guide", "isDraft": False, "mergeable": "MERGEABLE"}]
        self.assertEqual(self.actions(self.sweep(A)), [])
        self.assertEqual(self.actions(self.sweep(B)), [("MERGE_DOCS", "docs#3")])

    def test_owned_pr_merged_before_the_first_sweep_is_reported(self):
        self.full_config()
        self.own(B, W1, "--pr", "9")
        self.github[self.repo]["merged"] = [merged(9, "feat/ios"), merged(1, "ancient")]
        self.assertEqual(self.actions(self.sweep(B)), [("MERGED", "#9"), ("ARCHIVE_READY", "#9")])
        self.assertEqual(self.actions(self.sweep(A)), [])  # old unowned merges are not news

    def test_duty_focus_hears_about_its_own_merged_pr_on_its_first_sweep(self):
        self.full_config()
        self.own(A, W1, "--pr", "9")
        self.github[self.repo]["merged"] = [merged(9, "feat/web"), merged(1, "ancient")]
        self.assertEqual(self.actions(self.sweep(A)), [("MERGED", "#9"), ("ARCHIVE_READY", "#9")])

    def test_removed_worker_keeps_its_prs(self):
        self.full_config()
        self.sweep(A)
        self.own(B, W1, "--pr", "9", "--branch", "feat/ios")
        self.github[self.repo]["merged"] = [merged(9, "feat/ios")]
        self.sweep(B)
        self.focus("own", "--worker", W1, "--remove", me=B)
        self.assertEqual(self.actions(self.sweep(A)), [])

    def test_deploy_is_followed_by_the_owner(self):
        self.full_config()
        self.own(B, W1, "--pr", "9")
        self.github[self.repo].update(merged=[merged(9, "feat/ios")], files={"9": ["apps/web/a"]})
        out = self.sweep(B, "--verbose")
        self.assertEqual(self.actions(out), [("MERGED", "#9")])
        self.assertIn("WAIT_CD", out)
        self.assertNotIn("QUIET", out)

    def test_pending_start_ticks_only_my_focus(self):
        self.full_config()
        self.tool("pending-start.py", "--notes", self.notes, "add", "job", "/brief.md", me=B)
        self.sweep(A)
        self.sweep(A)
        self.assertEqual(self.actions(self.sweep(A)), [])
        self.sweep(B)
        self.assertEqual(self.actions(self.sweep(B)), [("AGENT", "job")])

    def test_sweep_is_a_heartbeat_and_stops_after_takeover(self):
        self.full_config()
        self.age(self.b, 60)
        self.sweep(B)
        self.assertIn(f"DUTY\t{self.a}", self.focus("duty", me=B))
        self.assertIn("heartbeat=0m", self.focus("list", me=A))
        self.focus("attach", self.b, "--force", me="local_dddd4444-0000-0000-0000-000000000000")
        self.assertIn("TAKEN_OVER", self.sweep(B, ok=False))


class QuietOutputTest(SweepCase):
    def test_quiet_sweep_prints_only_the_verdict(self):
        self.full_config()
        self.github[self.repo]["open"] = [pr(8, "x", draft=True)]
        out = self.sweep(A)
        self.assertEqual(out, "")
        self.sweep(A)
        self.assertEqual(self.sweep(A).split(), ["SESSIONS"])

    def test_sweep_is_silent_when_nothing_changed(self):
        self.full_config()
        self.github[self.repo]["open"] = [pr(8, "x", draft=True)]
        self.sweep(A)
        self.assertEqual(self.sweep(A), "")

    def test_verbose_adds_waiting_lines_and_footer(self):
        self.full_config()
        self.github[self.repo]["open"] = [pr(8, "x", draft=True)]
        out = self.sweep(A, "--verbose")
        self.assertIn("--- waiting (no action) ---", out)
        self.assertIn("--- focus", out)

    def test_sessions_line_only_on_every_third_sweep(self):
        self.config()
        printed = ["SESSIONS" in self.sweep(A) for _ in range(7)]
        self.assertEqual(printed, [False, False, True, False, False, True, False])

    def test_sessions_counter_is_per_focus(self):
        self.config()
        for _ in range(2):
            self.sweep(A)
        self.assertNotIn("SESSIONS", self.sweep(B))  # B's own count has not reached 3
        self.assertIn("SESSIONS", self.sweep(A))


class WatchRunsSweepTest(SweepCase):
    def watch_for(self, seconds, me):
        """Run the inbox watch with a 1-second sweep for a while and return what it printed."""
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)
        env = {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake,
               "BRIDGE_SWEEP_EVERY": "1", "BRIDGE_DEBOUNCE": "0", "HOME": self._tmp.name,
               "BRIDGE_REGISTRY": self.registry, "CLAUDE_CODE_HOST_SESSION_ID": me,
               "CLAUDE_CODE_SESSION_ID": "cli-" + me[6:10],
               "CLAUDE_CODE_EXECPATH": "/Users/x/Library/Application Support/Claude/claude-code/1/x/claude"}
        proc = subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "bridge-inbox.py"), "watch",
                                 "--notes", self.notes], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=env)
        time.sleep(seconds)
        proc.terminate()
        out, err = proc.communicate(timeout=10)
        self.assertNotIn("Traceback", err)
        return out

    def test_watch_forwards_an_action_once_and_is_silent_otherwise(self):
        self.full_config()
        self.own(B, W1, "--pr", "6")
        self.github[self.repo]["open"] = [pr(6, "x", "Not ready")]
        out = self.watch_for(5, B)
        self.assertEqual(len(lines(out, "ROUTE")), 1)  # printed once, not once per sweep

    def test_quiet_project_prints_nothing(self):
        self.full_config()
        self.github[self.repo]["open"] = [pr(8, "x", draft=True)]
        out = self.watch_for(5, B).split()
        self.assertTrue(set(out) <= {"QUIET", "SESSIONS"}, out)  # bookkeeping only, never a stray line
        self.assertEqual(out.count("QUIET"), out.count("SESSIONS"))


class ConfigTest(SweepCase):
    def test_no_project_defaults(self):
        out = self.sweep(A)  # config.json holds only the repo
        self.assertEqual(self.actions(out), [])
        self.assertIn("QUIET", out)
        self.assertFalse(os.path.exists(os.path.join(self.fake, "ssh.log")))
        for script in ("sweep.py", "reports.py", "pending-start.py", "bridge-inbox.py", "focus.py", "memory.py"):
            with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), script)) as f:
                self.assertNotRegex(f.read().lower(), r"pivo|unitvn|gitbook", script)

    def test_without_a_bot_an_open_pr_is_only_listed(self):
        self.github[self.repo]["open"] = [pr(8, "x")]
        out = self.sweep(A)
        self.assertEqual(self.actions(out), [])
        self.assertNotIn("QUIET", out)

    def test_cd_command_comes_from_config(self):
        self.full_config()
        self.sweep(A)
        with open(os.path.join(self.fake, "ssh.log")) as f:
            self.assertIn("cdbox cd-status", f.read())



class NotesLongTest(SweepCase):
    def test_notes_long_printed_once_a_day_to_the_duty_only(self):
        self.config()
        self.write("# Notes\n" + "x\n" * 130 + "## Log\n- 2026-12-01 10:00 [a] fact: y\n", "notes.md")
        self.assertEqual(self.actions(self.sweep(B)), [])
        self.assertEqual(self.actions(self.sweep(A)), [("NOTES_LONG", "notes.md")])
        self.assertEqual(self.actions(self.sweep(A)), [])

    def test_short_notes_print_nothing(self):
        self.config()
        self.write("# Notes\n" + "x\n" * 50 + "## Log\n", "notes.md")
        self.assertEqual(self.actions(self.sweep(A)), [])


class OrphanTest(SweepCase):
    HOUR = "01:00:00"
    TEMP = "/private/tmp/claude-501/s/1/scratchpad"

    def setUp(self):
        super().setUp()
        self.config()
        self.user = pwd.getpwuid(os.getuid()).pw_name
        self.killed = os.path.join(self._tmp.name, "killed.txt")
        self.rows, self.cwds = [], []

    def process(self, pid, etime, command, ppid=1, user=None, cwd=None):
        self.rows.append(f"{pid} {ppid} {user or self.user} {etime} {command}")
        if cwd:
            self.cwds.append(f"{pid}\t{cwd}")

    def claude(self, pid, etime):
        self.process(pid, etime, "/Users/x/Library/Application Support/Claude/claude-code/1/x/claude --resume", ppid=500)

    def orphan_sweep(self, me=A, *args):
        ps = os.path.join(self._tmp.name, "ps.txt")
        cwd = os.path.join(self._tmp.name, "cwd.txt")
        for path, rows in ((ps, self.rows), (cwd, self.cwds)):
            with open(path, "w") as f:
                f.write("\n".join(rows) + "\n")
        env = {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake, "BRIDGE_ORPHAN_PS": ps,
               "BRIDGE_ORPHAN_CWD": cwd, "BRIDGE_ORPHAN_KILLED": self.killed}
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)
        return self.tool("sweep.py", "--notes", self.notes, *args, me=me, extra_env=env)

    def killed_pids(self):
        if not os.path.exists(self.killed):
            return []
        with open(self.killed) as f:
            return f.read().split()

    def test_chrome_and_workers_older_than_every_claude_are_killed_python_never(self):
        self.claude(500, "02-03:00:00")
        self.claude(501, "00:10:00")
        self.process(900, "2-04:00:00", "python3 job.py", cwd=self.TEMP)
        self.process(901, "3-00:05:00", "Google Chrome --headless=new --screenshot")
        self.process(902, "4-00:00:00", "node /x/node_modules/tinypool/dist/worker.js")
        out = self.orphan_sweep()
        self.assertEqual(lines(out, "ORPHANS"), [["ORPHANS", "2", "killed"]])
        self.assertEqual([l[1] for l in lines(out, "ORPHAN_SUSPECT")], ["900"])
        self.assertEqual(sorted(self.killed_pids()), ["901", "902"])

    def test_job_younger_than_a_claude_is_only_a_suspect_once(self):
        self.claude(500, "05:00:00")
        self.process(900, "02:00:00", "python3 job.py", cwd=self.TEMP)
        out = self.orphan_sweep()
        self.assertEqual(lines(out, "ORPHAN_SUSPECT"), [["ORPHAN_SUSPECT", "900", f"2h00m {self.TEMP}"]])
        self.assertEqual(lines(out, "ORPHANS"), [])
        self.assertEqual(self.killed_pids(), [])
        self.assertEqual(lines(self.orphan_sweep(), "ORPHAN_SUSPECT"), [])
        self.assertEqual(len(lines(self.orphan_sweep(A, "--all"), "ORPHAN_SUSPECT")), 1)

    def test_headless_chrome_follows_the_same_rule(self):
        self.claude(500, "05:00:00")
        self.process(901, "02:00:00", "Google Chrome --headless --screenshot")
        self.process(902, "00:10:00", "node vitest/worker.js")
        self.process(903, "07:00:00", "Google Chrome --headless=new --print-to-pdf")
        self.process(904, "05:30:00", "Google Chrome --headless --print-to-pdf")
        out = self.orphan_sweep()
        self.assertEqual(lines(out, "ORPHANS"), [["ORPHANS", "1", "killed"]])
        self.assertEqual(self.killed_pids(), ["903"])
        self.assertEqual([l[1] for l in lines(out, "ORPHAN_SUSPECT")], ["901", "904"])

    def test_no_claude_process_kills_nothing(self):
        self.process(900, "2-04:00:00", "python3 job.py", cwd=self.TEMP)
        self.process(901, "2-00:05:00", "Google Chrome --headless --screenshot")
        out = self.orphan_sweep()
        self.assertEqual(self.killed_pids(), [])
        self.assertEqual(lines(out, "ORPHANS"), [])
        self.assertEqual([l[1] for l in lines(out, "ORPHAN_SUSPECT")], ["900", "901"])

    def test_other_ways_a_claude_process_shows_up(self):
        self.process(500, "10-00:00:00", "node /opt/claude-code/cli.js --resume", ppid=400)
        self.process(501, "10-00:00:00", "/Users/x/.local/share/claude/versions/2.1.0 --resume", ppid=400)
        self.process(901, "2-00:05:00", "Google Chrome --headless")
        self.assertEqual(lines(self.orphan_sweep(), "ORPHANS"), [])
        self.assertEqual(self.killed_pids(), [])

    def test_only_real_candidates_are_touched(self):
        self.claude(500, "01:00:00")
        self.process(901, "9-00:00:00", "/Applications/LibreOffice.app/soffice --headless")
        self.process(902, "9-00:00:00", "/Users/x/vitest/bin/tool --serve")
        self.process(903, "9-00:00:00", "/usr/bin/vim vitest.config.js")
        out = self.orphan_sweep()
        self.assertEqual(lines(out, "ORPHANS") + lines(out, "ORPHAN_SUSPECT"), [])

    def test_a_bad_byte_or_a_failing_step_does_not_stop_the_sweep(self):
        self.write("# Notes\n" + "x\n" * 130 + "## Log\n", "notes.md")
        ps = os.path.join(self._tmp.name, "bad.txt")
        with open(ps, "wb") as f:
            f.write(b"700 1 " + self.user.encode() + b" 02:00:00 Google Chrome --headless \xff\n")
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)
        env = {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake,
               "BRIDGE_ORPHAN_PS": ps, "BRIDGE_ORPHAN_KILLED": self.killed}
        out = self.tool("sweep.py", "--notes", self.notes, me=A, extra_env=env)
        self.assertEqual(lines(out, "ERROR"), [])
        self.assertEqual(len(lines(out, "NOTES_LONG")), 1)
        env["BRIDGE_ORPHAN_PS"] = self._tmp.name
        out = self.tool("sweep.py", "--notes", self.notes, "--all", me=A, extra_env=env)
        self.assertEqual(len(lines(out, "ERROR")), 1)
        self.assertEqual(len(lines(out, "NOTES_LONG")), 1)

    def test_a_pid_that_changed_is_not_killed(self):
        stale = (900, 1, self.user, 7200, "python3 job.py")
        self.process(900, "00:05:00", "python3 other.py")
        ps = os.path.join(self._tmp.name, "ps.txt")
        with open(ps, "w") as f:
            f.write("\n".join(self.rows) + "\n")
        os.environ["BRIDGE_ORPHAN_PS"] = ps
        os.environ["BRIDGE_ORPHAN_KILLED"] = self.killed
        self.addCleanup(os.environ.pop, "BRIDGE_ORPHAN_PS")
        self.addCleanup(os.environ.pop, "BRIDGE_ORPHAN_KILLED")
        self.assertFalse(sweep.kill_process(900, stale[3], stale[4]))
        self.assertFalse(sweep.kill_process(900, 300, "python3 job.py"))
        self.assertEqual(self.killed_pids(), [])
        self.assertTrue(sweep.kill_process(900, 295, "python3 other.py"))
        self.assertEqual(self.killed_pids(), ["900"])

    def test_ignored_processes(self):
        self.claude(500, "00:30:00")
        self.process(900, "00:59:59", "python3 job.py", cwd=self.TEMP)
        self.process(901, "09:00:00", "python3 job.py", cwd="/Users/x/project")
        self.process(902, "09:00:00", "python3 job.py", cwd=self.TEMP, ppid=500)
        self.process(903, "09:00:00", "python3 job.py", cwd=self.TEMP, user="someoneelse")
        self.process(904, "09:00:00", "Google Chrome --headless", user="someoneelse")
        self.process(905, "09:00:00", "Google Chrome --remote-debugging-port=0")
        out = self.orphan_sweep()
        self.assertEqual(lines(out, "ORPHANS") + lines(out, "ORPHAN_SUSPECT"), [])
        self.assertEqual(self.killed_pids(), [])

    def test_only_the_duty_focus_cleans_up(self):
        self.claude(500, "01:00:00")
        self.process(901, "05:00:00", "Google Chrome --headless")
        self.assertEqual(lines(self.orphan_sweep(B), "ORPHANS"), [])
        self.assertEqual(self.killed_pids(), [])
        self.assertEqual(len(lines(self.orphan_sweep(A), "ORPHANS")), 1)

    def test_off_switch(self):
        self.config(orphan_cleanup=False)
        self.claude(500, "01:00:00")
        self.process(901, "05:00:00", "Google Chrome --headless")
        self.assertEqual(lines(self.orphan_sweep(), "ORPHANS"), [])
        self.assertEqual(self.killed_pids(), [])

    def test_the_do_line_for_a_suspect_says_never_kill(self):
        out = "\n".join(sweep.common.with_do(["ORPHAN_SUSPECT\t900\t2h00m /tmp/claude-1"]))
        self.assertIn("do ORPHAN_SUSPECT:", out)
        self.assertIn("never kill", out)

    def test_etime_parsing(self):
        self.assertEqual(sweep.etime_seconds("05:09"), 309)
        self.assertEqual(sweep.etime_seconds("01:02:03"), 3723)
        self.assertEqual(sweep.etime_seconds("2-03:04:05"), 2 * 86400 + 3 * 3600 + 4 * 60 + 5)
        self.assertEqual(sweep.etime_seconds("10-00:00:01"), 864001)

    def test_find_orphans_with_injected_functions(self):
        processes = [(1, 0, "u", 9999, "launchd"), (7, 1, "u", 7200, "python x.py"), (8, 1, "u", 90000, "python y.py")]
        folders = {7: "/tmp/claude-1/a", 8: "/tmp/claude-1/b"}

        def cwds_of(pids):
            return {pid: folders[pid] for pid in pids}

        stop, suspects = sweep.find_orphans(processes + [(9, 5, "u", 95000, "/a b/claude --x")], "u", cwds_of)
        self.assertEqual((stop, suspects), ([], [(7, 7200, "/tmp/claude-1/a"), (8, 90000, "/tmp/claude-1/b")]))
        more = processes + [(9, 5, "u", 1000, "claude --x"), (10, 1, "u", 90000, "Chrome --headless=new")]
        stop, suspects = sweep.find_orphans(more, "u", cwds_of)
        self.assertEqual(stop, [10])
        self.assertEqual([pid for pid, _, _ in suspects], [7, 8])


if __name__ == "__main__":
    unittest.main()
