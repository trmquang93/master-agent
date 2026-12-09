import json
import os
import subprocess
import sys
import time
import unittest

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

    def test_followed_docs_pr_merged_is_reported_once(self):
        self.full_config()
        self.own(B, W1, "--docs-pr", "3")
        doc = {"number": 3, "title": "guide", "isDraft": False, "mergeable": "MERGEABLE"}
        self.github[self.docs]["open"] = [doc]
        self.assertEqual(self.actions(self.sweep(B)), [("MERGE_DOCS", "docs#3")])
        # the user merges it by hand: it leaves `open` and shows up in `merged`
        self.github[self.docs].update(open=[], merged=[{"number": 3, "title": "guide", "mergeCommit": {"oid": "d" * 40}}])
        out = self.sweep(B)
        self.assertEqual(self.actions(out), [("DOCS_MERGED", "docs#3")])
        self.assertIn("dddddddd", out)
        self.assertEqual(self.actions(self.sweep(B)), [])
        self.assertEqual(self.actions(self.sweep(A)), [])  # another focus never hears it

    def test_unowned_docs_pr_merged_after_the_duty_reported_it(self):
        self.full_config()
        self.github[self.docs]["open"] = [{"number": 4, "title": "spec", "isDraft": False, "mergeable": "MERGEABLE"}]
        self.assertEqual(self.actions(self.sweep(A)), [("MERGE_DOCS", "docs#4")])
        self.github[self.docs].update(open=[], merged=[{"number": 4, "title": "spec", "mergeCommit": {"oid": "e" * 40}}])
        self.assertEqual(self.actions(self.sweep(A)), [("DOCS_MERGED", "docs#4")])
        self.assertEqual(self.actions(self.sweep(A)), [])

    def test_docs_merged_has_a_do_hint(self):
        sys.path.insert(0, SKILL)
        import bridge_common
        self.assertIn("do DOCS_MERGED:", "\n".join(bridge_common.with_do(["DOCS_MERGED\tdocs#3 x\tabc"])))

    def test_old_unfollowed_docs_merge_is_not_news(self):
        self.full_config()
        self.github[self.docs]["merged"] = [{"number": 1, "title": "old", "mergeCommit": {"oid": "f" * 40}}]
        self.assertEqual(self.actions(self.sweep(A)), [])
        self.assertEqual(self.actions(self.sweep(B)), [])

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


if __name__ == "__main__":
    unittest.main()
