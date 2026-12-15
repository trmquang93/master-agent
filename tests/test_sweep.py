import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest

from helpers import A, B, SKILL, W1, W2, ProjectCase, lines

sys.path.insert(0, SKILL)
import sweep  # noqa: E402

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.path.join(os.environ["FAKE_DIR"], "gh.json"))).get(os.path.realpath("."), {})
args = sys.argv[1:]
with open(os.path.join(os.environ["FAKE_DIR"], "gh.log"), "a") as log:
    log.write(os.path.realpath(".") + "\\n")
if data.get("error"):
    sys.exit(data["error"])
if data.get("no_git"):
    sys.exit("failed to run git: fatal: not a git repository (or any of the parent directories): .git")
if args[:2] == ["pr", "list"]:
    print(json.dumps(data.get(args[args.index("--state") + 1], [])))
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"files": [{"path": p} for p in data.get("files", {}).get(args[2], [])]}))
else:
    sys.exit("unexpected gh " + " ".join(args))
'''
FAKE_GLAB = '''#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.path.join(os.environ["FAKE_DIR"], "glab.json"))).get(os.path.realpath("."), {})
args = sys.argv[1:]
with open(os.path.join(os.environ["FAKE_DIR"], "glab.log"), "a") as log:
    log.write(" ".join(args) + "\\n")
if data.get("error"):
    sys.exit(data["error"])
if args[:2] == ["mr", "list"]:
    print(json.dumps(data.get("merged" if "--merged" in args else "open", [])))
elif args[0] == "api":
    print(json.dumps({"changes": [{"new_path": p} for p in data.get("files", [])]}))
else:
    sys.exit("unexpected glab " + " ".join(args))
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


def mr(iid, branch, conflict=False, draft=False, merge_sha=None, pipeline=None):
    """A merge request as GitLab's API returns it."""
    return {"iid": iid, "title": f"MR {iid}", "source_branch": branch, "sha": "a" * 40, "draft": draft,
            "has_conflicts": conflict, "web_url": f"https://gitlab.example/g/p/-/merge_requests/{iid}",
            "merge_commit_sha": merge_sha, "head_pipeline": {"status": pipeline} if pipeline else None}


def merged(number, branch):
    return {"number": number, "title": f"PR {number}", "headRefName": branch, "mergeCommit": {"oid": "b" * 40}}


class SweepCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.add_remote(self.repo)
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
        self.glab = {}
        self.cd("ok")
        self.a = self.create("web", me=A)
        self.b = self.create("ios", me=B)
        self.age(self.a, 1, attached_minutes=90)  # A holds the duty
        self.age(self.b, 1, attached_minutes=50)

    def add_remote(self, repo, url="file:///nonexistent/remote.git"):
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", url], check=True, capture_output=True)

    def other_repo(self, name, url="file:///nonexistent/other.git"):
        path = os.path.realpath(os.path.join(self._tmp.name, name))
        self.git_init(path)
        self.add_remote(path, url)
        return path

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

    def sweep(self, me, *args, ok=True, env=None, path=None):
        for name, data in (("gh.json", self.github), ("glab.json", self.glab)):
            with open(os.path.join(self.fake, name), "w") as f:
                json.dump(data, f)
        base = {"PATH": path or self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake,
                "https_proxy": "http://127.0.0.1:9"}  # a fetch of a made-up https remote fails at once
        return self.tool("sweep.py", "--notes", self.notes, *args, me=me, extra_env={**base, **(env or {})}, ok=ok)

    def gh_calls(self):
        try:
            with open(os.path.join(self.fake, "gh.log")) as f:
                return f.read().split()
        except OSError:
            return []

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

    def test_unanswered_ask_turns_away_on_through_the_sweep(self):
        self.full_config()
        self.tool("items.py", "add", "--notes", self.notes, "--kind", "ask", "merge PR 7?", me=B)
        self.assertEqual(self.actions(self.sweep(B)), [])
        self.assertEqual(self.actions(self.sweep(B)), [("HOLD", "i1")])
        out = self.sweep(B, "--verbose")
        self.assertEqual(self.actions(out), [])  # said once, no repeat
        self.assertIn("HELD", out)
        self.assertIn("AWAY", out)
        self.assertTrue(self.data("focus", self.b, "state", "away-state.json")["on"])

    def test_away_with_only_a_held_ask_is_quiet(self):
        self.full_config()
        self.tool("items.py", "add", "--notes", self.notes, "--kind", "ask", "merge PR 7?", me=B)
        self.sweep(B)
        self.sweep(B)
        self.assertIn("QUIET", self.sweep(B))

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



class NonGitProjectTest(SweepCase):
    def setUp(self):
        super().setUp()
        shutil.rmtree(os.path.join(self.repo, ".git"))
        self.github[self.repo] = {"no_git": True}  # what gh does in such a folder

    def test_non_git_project_skips_prs_and_keeps_the_other_checks(self):
        self.full_config()
        self.github[self.docs]["open"] = [{"number": 3, "title": "guide", "isDraft": False, "mergeable": "MERGEABLE"}]
        self.tool("items.py", "add", "--notes", self.notes, "--kind", "ask", "merge it?", me=A)
        self.tool("pending-start.py", "--notes", self.notes, "add", "job", "/brief.md", me=A)
        self.write("need a decision\n", "focus", self.a, "agents", "w.md")
        self.write("# Notes\n" + "x\n" * 130 + "## Log\n", "notes.md")
        out = self.sweep(A)
        self.assertEqual(self.actions(out),
                         [("MERGE_DOCS", "docs#3"), ("QUESTION", "w.md"), ("NOTES_LONG", "notes.md")])
        self.assertEqual(self.actions(self.sweep(A, "--all"))[0], ("MERGE_DOCS", "docs#3"))
        self.assertNotIn("CD_ALERT", self.sweep(A, "--all"))
        self.assertIn("job", self.sweep(A, "--verbose"))

    def test_missing_project_folder_still_alerts(self):
        self.config()
        self.write(json.dumps({"repo": self.repo + "-gone"}), "config.json")
        self.assertIn("CD_ALERT", self.sweep(A, ok=False))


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

class NoRemoteTest(SweepCase):
    """A root without a GitHub remote has no PR steps, and never an alert."""

    def test_git_without_a_remote_skips_silently(self):
        subprocess.run(["git", "-C", self.repo, "remote", "remove", "origin"], check=True)
        self.config()
        self.github[self.repo]["error"] = "no git remotes found"
        out = self.sweep(A)
        self.assertNotIn("CD_ALERT", out)
        self.assertNotIn(self.repo, self.gh_calls())  # not even asked

    def test_a_remote_gh_cannot_resolve_skips_silently(self):
        self.config()
        self.github[self.repo]["error"] = ("none of the git remotes configured for this repository point to "
                                           "a known GitHub host.")
        self.assertNotIn("CD_ALERT", self.sweep(A))

    def test_a_real_gh_failure_alerts_and_names_the_root(self):
        self.config()
        self.github[self.repo]["error"] = "HTTP 401: Bad credentials"
        out = self.sweep(A, ok=False)
        alert = lines(out, "CD_ALERT")[0]
        self.assertIn(self.repo, alert[2])
        self.assertIn("Bad credentials", alert[2])

    def test_a_failing_extra_root_does_not_hide_the_others(self):
        self.config(bot="robot")
        other = self.other_repo("other")
        self.own(A, W1, "--repo", other, "--pr", "1")
        self.github[other] = {"error": "HTTP 502: bad gateway"}
        self.github[self.repo]["open"] = [pr(8, "x", "Not ready")]
        out = self.sweep(A, ok=False)
        self.assertEqual(self.actions(out), [("ROUTE", "#8"), ("CD_ALERT", "sweep")])
        self.assertIn(other, lines(out, "CD_ALERT")[0][2])


class MultiRepoTest(SweepCase):
    def setUp(self):
        super().setUp()
        self.other = self.other_repo("other")
        self.github[self.other] = {}

    def state(self, fid):
        return self.data("focus", fid, "state", "sweep-state.json")

    def test_same_pr_number_in_two_repos_is_tracked_separately(self):
        self.config(bot="robot")
        self.own(B, W1, "--repo", self.other, "--pr", "1")  # only --repo: no worktree
        self.own(B, W2, "--pr", "1")                        # the notes repo's #1
        self.github[self.repo]["open"] = [pr(1, "a", "Not ready", sha="1" * 40)]
        self.github[self.other]["open"] = [pr(1, "b", "Not ready", sha="2" * 40)]
        out = self.sweep(B)
        routes = lines(out, "ROUTE")
        self.assertEqual(len(routes), 2, out)
        self.assertIn(f"worker={W2}", routes[0][2])
        self.assertNotIn("repo=", routes[0][2])
        self.assertIn(f"worker={W1}", routes[1][2])
        self.assertIn("repo=other", routes[1][2])
        self.assertEqual(self.actions(self.sweep(B)), [])  # each reported once
        self.assertEqual(sorted(self.state(self.b)["routed"]), sorted(["1", f"{self.other}#1"]))
        # a new review on the other repo's #1 routes again; the notes repo's #1 is not repeated
        self.github[self.other]["open"] = [pr(1, "b", "Not ready", sha="3" * 40)]
        out = self.sweep(B)
        self.assertEqual([r[2].split()[0] for r in lines(out, "ROUTE")], [f"worker={W1}"])

    def test_the_other_repo_is_not_the_notes_repos_pr(self):
        self.config(bot="robot")
        self.own(B, W1, "--repo", self.other, "--pr", "5")
        self.github[self.repo]["open"] = [pr(5, "x", "Not ready")]  # same number, other repo, no owner
        self.assertEqual(self.actions(self.sweep(B)), [])
        self.assertEqual(self.actions(self.sweep(A)), [("ROUTE", "#5")])  # the duty hears of its own repo's

    def test_unowned_prs_of_other_repos_are_not_reported(self):
        self.config(bot="robot")
        self.own(A, W1, "--repo", self.other, "--pr", "2")
        self.github[self.other]["open"] = [pr(9, "stranger", "Not ready")]
        self.assertEqual(self.actions(self.sweep(A)), [])

    def test_a_worktree_places_its_worker_in_its_repo(self):
        self.config(bot="robot")
        tree = os.path.join(self._tmp.name, "other-wt")
        subprocess.run(["git", "-C", self.other, "worktree", "add", "-q", "-b", "feat/x", tree], check=True,
                       capture_output=True)
        self.own(B, W1, "--worktree", tree, "--branch", "feat/x")
        self.github[self.other]["open"] = [pr(4, "feat/x", "Not ready")]
        out = self.sweep(B)
        self.assertEqual(self.actions(out), [("ROUTE", "#4")])
        self.assertIn(f"worker={W1}", out)

    def test_a_removed_worktree_still_places_a_worker(self):
        self.config()
        tree = os.path.join(self.repo, ".claude", "worktrees", "gone")  # inside the notes repo, never created
        self.own(B, W1, "--worktree", tree, "--pr", "9")
        self.github[self.repo]["merged"] = [merged(9, "feat/ios")]
        self.assertEqual(self.actions(self.sweep(B)), [("MERGED", "#9"), ("ARCHIVE_READY", "#9")])

    def test_old_state_keys_belong_to_the_notes_repo(self):
        self.config(bot="robot")
        self.own(B, W1, "--pr", "5")
        self.own(B, W2, "--repo", self.other, "--pr", "5")
        self.write(json.dumps({"routed": {"5": "a" * 40}, "merged": {"7": {"sha": "b" * 40, "deploy": False,
                   "deployed": True, "closed": False}}}), "focus", self.b, "state", "sweep-state.json")
        self.github[self.repo]["open"] = [pr(5, "x", "Not ready", sha="a" * 40)]
        self.github[self.other]["open"] = [pr(5, "y", "Not ready", sha="a" * 40)]
        self.github[self.repo]["merged"] = [merged(7, "z")]
        out = self.sweep(B)
        # the old "5" is the notes repo's: not repeated; the other repo's #5 is new
        self.assertEqual([r[2].split()[0] for r in lines(out, "ROUTE")], [f"worker={W2}"])
        self.assertEqual(self.actions(out), [("ROUTE", "#5"), ("ARCHIVE_READY", "#7")])  # #7 was being followed

    def test_the_cd_stays_with_the_notes_repo(self):
        self.full_config()
        self.cd("failed")
        self.own(B, W1, "--repo", self.other, "--pr", "9")
        self.github[self.other].update(merged=[merged(9, "feat/ios")], files={"9": ["apps/web/a"]})
        out = self.sweep(B)
        self.assertEqual(self.actions(out), [("MERGED", "#9"), ("ARCHIVE_READY", "#9")])
        self.assertIn("no deploy expected", out)
        self.assertIn("repo=other", out)
        self.assertNotIn("CD_ALERT", out)  # B has no duty; and a root has no CD of its own

    def test_a_root_without_a_remote_never_alerts(self):
        self.config()
        bare = os.path.realpath(os.path.join(self._tmp.name, "norem"))
        self.git_init(bare)
        self.own(B, W1, "--repo", bare, "--pr", "1")
        self.own(B, W2, "--repo", os.path.join(self._tmp.name, "never-made"), "--pr", "2")
        self.github[bare] = {"error": "no git remotes found"}
        out = self.sweep(B)
        self.assertNotIn("CD_ALERT", out)
        self.assertNotIn(bare, self.gh_calls())

    def test_own_repo_must_be_absolute(self):
        out = self.focus("own", "--worker", W1, "--repo", "relative/dir", me=B, ok=False)
        self.assertIn("absolute", out)
        self.focus("own", "--worker", W1, "--repo", self.other, me=B)
        self.assertEqual(self.record(self.b)["workers"][0]["repo"], self.other)


class RemoteParsingTest(unittest.TestCase):
    def test_hosts_and_projects(self):
        cases = {
            "https://gitlab.com/g/sub/p.git": ("https", "gitlab.com", None, "g/sub/p"),
            "git@gitlab.example.com:g/p.git": ("ssh", "gitlab.example.com", None, "g/p"),
            "ssh://git@git.corp:2222/g/p.git": ("ssh", "git.corp", None, "g/p"),
            "http://127.0.0.1:8080/g/p": ("http", "127.0.0.1", 8080, "g/p"),
        }
        for url, want in cases.items():
            self.assertEqual(sweep.parse_remote(url), want, url)
        self.assertIsNone(sweep.parse_remote("/some/local/path"))

    def test_credentials_in_a_url_are_dropped(self):
        parsed = sweep.parse_remote("https://oauth2:hunter2@gitlab.com/g/p.git")
        self.assertNotIn("hunter2", repr(parsed))
        self.assertNotIn("hunter2", sweep.scrub("GET https://oauth2:hunter2@gitlab.com/x failed"))
        self.assertNotIn("tok123", sweep.scrub("bad token tok123", "tok123"))


class FakeGitLab(http.server.ThreadingHTTPServer):
    """A GitLab REST API on localhost: routes maps (path, state) to (status, JSON body)."""

    def __init__(self):
        self.routes, self.requests = {}, []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                state = dict(q.split("=", 1) for q in query.split("&") if "=" in q).get("state", "")
                owner.requests.append((path, state, self.headers.get("PRIVATE-TOKEN")))
                status, body = owner.routes.get((path, state), (404, {"message": "not found"}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def api(self):
        return [r for r in self.requests if r[0].startswith("/api/v4/")]


class GitLabTest(SweepCase):
    TOKEN = "glpat-s3cret-t0ken"

    def setUp(self):
        super().setUp()
        self.server = FakeGitLab()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.gl = self.other_repo("gl", f"http://127.0.0.1:{self.port}/grp/proj.git")
        self.mrs = "/api/v4/projects/grp%2Fproj/merge_requests"
        # a PATH without glab: the REST API is used
        self.no_glab = self.fake + os.pathsep + os.path.dirname(shutil.which("git"))
        self.env = {"GITLAB_TOKEN": self.TOKEN}

    def rest(self, me, *args, **kw):
        return self.sweep(me, *args, path=self.no_glab, env={**self.env, **kw.pop("env", {})}, **kw)

    def gitlab_config(self, **values):
        self.config(gitlab_hosts=["127.0.0.1"], **values)

    def test_rest_lists_open_and_merged_merge_requests(self):
        self.gitlab_config()
        self.own(B, W1, "--repo", self.gl, "--pr", "7", "--pr", "8")
        self.server.routes[(self.mrs, "opened")] = (200, [mr(7, "feat/a", conflict=True, pipeline="failed")])
        self.server.routes[(self.mrs, "merged")] = (200, [mr(8, "feat/b", merge_sha="c" * 40)])
        out = self.rest(B, "--verbose")
        self.assertEqual(self.actions(out), [("CONFLICT", "#7"), ("MERGED", "#8"), ("ARCHIVE_READY", "#8")])
        self.assertIn(f"worker={W1}", out)
        self.assertIn("repo=gl provider=gitlab", out)
        self.assertIn("cccccccc", out)
        self.assertIn("ci=failed", out)
        self.assertEqual({r[2] for r in self.server.api()}, {self.TOKEN})
        self.assertEqual(self.actions(self.rest(B)), [])

    def test_token_never_appears_in_output_or_state(self):
        self.gitlab_config()
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        self.server.routes[(self.mrs, "opened")] = (200, [mr(7, "feat/a", conflict=True)])
        self.server.routes[(self.mrs, "merged")] = (500, {"message": f"boom {self.TOKEN}"})
        out = self.rest(B, "--verbose", "--all", ok=False)
        self.assertIn("CD_ALERT", out)
        self.assertNotIn(self.TOKEN, out)
        for folder, _, files in os.walk(self.notes):
            for name in files:
                with open(os.path.join(folder, name), errors="ignore") as f:
                    self.assertNotIn(self.TOKEN, f.read(), name)

    def test_an_api_failure_with_a_token_alerts_and_names_the_root(self):
        self.config(gitlab_hosts=["127.0.0.1"])
        subprocess.run(["git", "-C", self.gl, "remote", "set-url", "origin",
                        f"http://oauth2:hunter2@127.0.0.1:{self.port}/grp/proj.git"], check=True)
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        self.server.routes[(self.mrs, "opened")] = (500, {"message": "down"})
        out = self.rest(B, ok=False)
        alert = lines(out, "CD_ALERT")[0]
        self.assertIn(self.gl, alert[2])
        self.assertIn("500", alert[2])
        self.assertNotIn("hunter2", out)
        self.assertNotIn(self.TOKEN, out)

    def test_self_hosted_host_needs_gitlab_hosts(self):
        self.config()  # 127.0.0.1 does not look like GitLab
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        self.server.routes[(self.mrs, "opened")] = (200, [mr(7, "feat/a", conflict=True)])
        self.assertEqual(self.actions(self.rest(B)), [])
        self.assertEqual(self.server.api(), [])  # asked gh (which knows nothing of it), not GitLab
        self.assertIn(self.gl, self.gh_calls())
        self.gitlab_config()
        self.server.routes[(self.mrs, "merged")] = (200, [])
        self.assertEqual(self.actions(self.rest(B)), [("CONFLICT", "#7")])

    def test_missing_token_is_one_quiet_notice_a_day(self):
        self.gitlab_config(gitlab_token_env="MY_GL_TOKEN")
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        first = self.rest(B, env={"GITLAB_TOKEN": ""})
        self.assertEqual(self.actions(first), [("NEEDS_USER", self.gl)])
        notice = lines(first, "NEEDS_USER")[0][2]
        self.assertIn("MY_GL_TOKEN", notice)
        self.assertIn("glab auth login", notice)
        self.assertNotIn("CD_ALERT", first)
        self.assertEqual(self.actions(self.rest(B, env={"GITLAB_TOKEN": ""})), [])  # same day: once
        state = self.state_b()
        state["needs_user"][self.gl] = "2000-01-01"
        self.write(json.dumps(state), "focus", self.b, "state", "sweep-state.json")
        self.assertEqual(self.actions(self.rest(B, env={"GITLAB_TOKEN": ""})), [("NEEDS_USER", self.gl)])
        self.assertEqual(self.server.api(), [])  # never called without a token

    def state_b(self):
        return self.data("focus", self.b, "state", "sweep-state.json")

    def test_token_env_name_comes_from_config(self):
        self.gitlab_config(gitlab_token_env="MY_GL_TOKEN")
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        self.server.routes[(self.mrs, "opened")] = (200, [mr(7, "feat/a", conflict=True)])
        self.server.routes[(self.mrs, "merged")] = (200, [])
        out = self.rest(B, env={"GITLAB_TOKEN": "", "MY_GL_TOKEN": self.TOKEN})
        self.assertEqual(self.actions(out), [("CONFLICT", "#7")])

    def test_glab_is_used_when_installed(self):
        self.gitlab_config()
        path = os.path.join(self.fake, "glab")
        with open(path, "w") as f:
            f.write(FAKE_GLAB)
        os.chmod(path, 0o755)
        self.own(B, W1, "--repo", self.gl, "--pr", "7", "--pr", "8")
        self.glab[self.gl] = {"open": [mr(7, "feat/a", conflict=True)], "merged": [mr(8, "feat/b", merge_sha="d" * 40)]}
        out = self.sweep(B, env={"GITLAB_TOKEN": ""})  # no token needed: glab holds the login
        self.assertEqual(self.actions(out), [("CONFLICT", "#7"), ("MERGED", "#8"), ("ARCHIVE_READY", "#8")])
        self.assertEqual(self.server.api(), [])
        with open(os.path.join(self.fake, "glab.log")) as f:
            self.assertIn("mr list -F json", f.read())

    def test_glab_not_signed_in_is_a_notice_not_an_alert(self):
        self.gitlab_config()
        path = os.path.join(self.fake, "glab")
        with open(path, "w") as f:
            f.write(FAKE_GLAB)
        os.chmod(path, 0o755)
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        self.glab[self.gl] = {"error": "401 Unauthorized: run glab auth login"}
        out = self.sweep(B)
        self.assertEqual(self.actions(out), [("NEEDS_USER", self.gl)])
        self.assertIn("glab auth login --hostname 127.0.0.1", out)

    def test_secrets_never_leave_a_failing_gitlab_call(self):
        """The remote URL carries credentials, the env holds a token, and the failing call echoes both."""
        url_secret, env_token = "SECRETTOKEN", "ENVTOK-9f3a"
        remote = f"https://user:{url_secret}@gitlab.example.com/g/p.git"
        subprocess.run(["git", "-C", self.gl, "remote", "set-url", "origin", remote], check=True)
        path = os.path.join(self.fake, "glab")
        with open(path, "w") as f:
            f.write(FAKE_GLAB)
        os.chmod(path, 0o755)
        self.config()
        self.own(B, W1, "--repo", self.gl, "--pr", "7")
        echo = (f"GET https://user:{url_secret}@gitlab.example.com/api/v4/projects/g%2Fp/merge_requests: "
                f"500 Internal Server Error\nAuthorization: Bearer {env_token}\nPRIVATE-TOKEN: {env_token}\n"
                f"remote origin {remote} password {url_secret}")
        self.glab[self.gl] = {"error": echo}
        outputs = [self.sweep(B, ok=False, env={"GITLAB_TOKEN": env_token}),
                   self.sweep(B, "--all", "--verbose", ok=False, env={"GITLAB_TOKEN": env_token})]
        self.assertIn(self.gl, lines(outputs[0], "CD_ALERT")[0][2])  # the alert is there and names the root
        self.assertIn("500", outputs[0])
        for secret in (url_secret, env_token):
            for out in outputs:
                self.assertNotIn(secret, out)
            for folder, _, files in os.walk(self.notes):
                for name in files:
                    with open(os.path.join(folder, name), errors="ignore") as f:
                        self.assertNotIn(secret, f.read(), name)

    def test_same_iid_on_github_and_gitlab_stays_apart(self):
        self.gitlab_config(bot="robot")
        self.own(B, W1, "--repo", self.gl, "--pr", "3")
        self.own(B, W2, "--pr", "3")
        self.github[self.repo]["open"] = [pr(3, "x", "Not ready")]
        self.server.routes[(self.mrs, "opened")] = (200, [mr(3, "y", conflict=True)])
        self.server.routes[(self.mrs, "merged")] = (200, [])
        out = self.rest(B)
        self.assertEqual(self.actions(out), [("ROUTE", "#3"), ("CONFLICT", "#3")])
        self.assertIn(f"worker={W2}", lines(out, "ROUTE")[0][2])
        self.assertIn(f"worker={W1}", lines(out, "CONFLICT")[0][2])
        self.assertEqual(self.actions(self.rest(B)), [])
        self.assertEqual(sorted(self.state_b()["routed"]), ["3"])
        self.assertEqual(sorted(self.state_b()["conflict"]), [f"{self.gl}#3"])


if __name__ == "__main__":
    unittest.main()
