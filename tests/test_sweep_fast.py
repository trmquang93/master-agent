"""The PR lane: `sweep.py --fast` between the full sweeps, and the waiter and the watch that run it."""
import json
import os
import subprocess
import sys
import time
import unittest

from helpers import A, B, SKILL, W1, W2, lines
from test_sweep import SweepCase, merged, pr


def red(head="a" * 40, **extra):
    return dict(pr(5, "feat/ios", sha=head), statusCheckRollup=[
        {"name": "build", "conclusion": "FAILURE"}, {"name": "lint", "conclusion": "SUCCESS"}], **extra)


class PrLaneCase(SweepCase):
    def setUp(self):
        super().setUp()
        self.full_config()
        self.own(B, W1, "--branch", "feat/ios")

    def fast(self, me=B, env=None):
        return self.sweep(me, "--fast", env=env)

    def ssh_calls(self):
        try:
            with open(os.path.join(self.fake, "ssh.log")) as f:
                return len(f.read().splitlines())
        except OSError:
            return 0


class FastPollTest(PrLaneCase):
    def test_a_new_bot_review_is_reported_by_one_poll_with_one_gh_call_and_not_again(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios")]
        self.sweep(B)  # the first full sweep: no review yet
        self.assertEqual(self.fast(), "")
        before, ssh = len(self.gh_calls()), self.ssh_calls()
        self.github[self.repo]["open"] = [pr(5, "feat/ios", "Not ready")]
        out = self.fast()
        self.assertEqual(self.actions(out), [("ROUTE", "#5")], out)
        self.assertIn(f"worker={W1}", out)
        self.assertIn("Not ready", out)
        self.assertEqual(len(self.gh_calls()) - before, 1)  # the repo, once: not the docs repo, no pr view
        self.assertEqual(self.ssh_calls(), ssh)  # no CD status
        self.assertEqual(self.fast(), "")
        self.assertEqual(self.actions(self.sweep(B)), [])  # the full sweep does not say it again

    def test_undecided_is_not_ready_and_a_clean_review_says_nothing(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios", draft=True)]
        self.sweep(B)
        self.github[self.repo]["open"] = [pr(5, "feat/ios", "Undecided, a maintainer needs to look")]
        out = self.fast()
        self.assertEqual(self.actions(out), [("ROUTE", "#5")], out)
        self.assertIn("Undecided", out)
        self.github[self.repo]["open"] = [pr(6, "feat/ios", "Ready to merge")]
        self.assertEqual(self.fast(), "")

    def test_what_the_full_sweep_reported_is_not_reported_by_the_poll(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios", "Not ready")]
        self.assertEqual(self.actions(self.sweep(B)), [("ROUTE", "#5")])
        self.assertEqual(self.fast(), "")

    def test_a_merge_is_reported_once_and_the_full_sweep_goes_on_from_there(self):
        self.own(B, W2, "--pr", "9")
        self.sweep(B)
        self.github[self.repo]["merged"] = [merged(9, "feat/x")]
        out = self.fast()
        self.assertEqual(self.actions(out), [("MERGED", "#9")], out)
        self.assertIn(f"worker={W2}", out)
        self.assertEqual(self.fast(), "")
        self.assertEqual(self.actions(self.sweep(B)), [("ARCHIVE_READY", "#9")])  # no second MERGED

    def test_a_merge_the_full_sweep_saw_first_is_not_repeated(self):
        self.own(B, W2, "--pr", "9")
        self.sweep(B)
        self.github[self.repo]["merged"] = [merged(9, "feat/x")]
        self.assertEqual(self.actions(self.sweep(B)), [("MERGED", "#9"), ("ARCHIVE_READY", "#9")])
        self.assertEqual(self.fast(), "")

    def test_a_merge_that_deploys_waits_for_the_full_sweep_to_follow_it(self):
        self.own(B, W2, "--pr", "9")
        self.sweep(B)
        self.github[self.repo].update(merged=[merged(9, "feat/x")], files={"9": ["apps/web/a"]})
        out = self.fast()
        self.assertIn("deploy expected", lines(out, "MERGED")[0][2])
        self.assertEqual(self.fast(), "")
        self.assertNotIn("ARCHIVE_READY", self.sweep(B))  # still waits for the CD, as without the poll

    def test_a_red_check_is_reported_once_per_head(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios")]
        self.sweep(B)
        self.github[self.repo]["open"] = [red()]
        out = self.fast()
        self.assertEqual(self.actions(out), [("CI_RED", "#5")], out)
        self.assertIn("build", out)
        self.assertNotIn("lint", out)
        self.assertIn("do CI_RED:", "\n".join(__import__("bridge_common").with_do(out.splitlines())))
        self.assertEqual(self.fast(), "")
        self.github[self.repo]["open"] = [red(head="c" * 40)]  # a new head that is red too
        self.assertEqual(self.actions(self.fast()), [("CI_RED", "#5")])
        self.assertEqual(self.actions(self.sweep(B)), [])

    def test_a_status_context_in_error_is_red_and_the_full_sweep_says_it_too(self):
        self.github[self.repo]["open"] = [dict(pr(5, "feat/ios"), statusCheckRollup=[{"context": "ci/x", "state": "ERROR"}])]
        self.assertEqual(self.actions(self.sweep(B)), [("CI_RED", "#5")])
        self.assertEqual(self.fast(), "")

    def test_a_conflict_is_reported_once(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios")]
        self.sweep(B)
        self.github[self.repo]["open"] = [dict(pr(5, "feat/ios"), mergeable="CONFLICTING")]
        self.assertEqual(self.actions(self.fast()), [("CONFLICT", "#5")])
        self.assertEqual(self.fast(), "")
        self.assertEqual(self.actions(self.sweep(B)), [])

    def test_an_unowned_pr_goes_to_the_duty_focus_only(self):
        self.github[self.repo]["open"] = [pr(8, "someone/else")]
        self.sweep(A)
        self.sweep(B)
        self.github[self.repo]["open"] = [pr(8, "someone/else", "Not ready")]
        self.assertEqual(self.fast(me=B), "")
        out = self.fast(me=A)
        self.assertEqual(self.actions(out), [("ROUTE", "#8")])
        self.assertIn("worker=-", out)

    def test_no_poll_before_the_first_full_sweep(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios", "Not ready")]
        self.assertEqual(self.fast(), "")
        self.assertEqual(self.gh_calls(), [])  # nothing to compare with: not even asked
        self.assertEqual(self.actions(self.sweep(B)), [("ROUTE", "#5")])


class FastFailureTest(PrLaneCase):
    def test_a_failing_gh_is_silent_and_the_third_failure_in_a_row_says_so_once(self):
        self.github[self.repo]["open"] = [pr(5, "feat/ios")]
        self.sweep(B)
        self.github[self.repo]["error"] = "HTTP 502 bad gateway"
        self.assertEqual([self.fast(), self.fast()], ["", ""])  # exit 0 and nothing printed
        out = self.fast()
        self.assertEqual([(l[0], l[1]) for l in lines(out, "CD_ALERT")], [("CD_ALERT", "fast-poll")], out)
        self.assertIn("502", out)
        self.assertEqual(self.fast(), "")  # said once
        del self.github[self.repo]["error"]
        self.assertEqual(self.fast(), "")
        self.github[self.repo]["error"] = "HTTP 502 bad gateway"
        self.fast()
        self.fast()
        self.assertIn("CD_ALERT", self.fast())  # a poll that worked started the count again

    def test_garbage_from_gh_and_a_repo_gh_cannot_place_are_silent(self):
        self.sweep(B)
        self.github[self.repo]["raw"] = "not json"
        self.assertEqual(self.fast(), "")
        del self.github[self.repo]["raw"]
        self.github[self.repo]["error"] = "none of the git remotes configured for this repository point to a known GitHub host"
        for _ in range(4):
            self.assertEqual(self.fast(), "")


class FastOwnerTest(PrLaneCase):
    """A CLI worker makes its worktree after it starts: no record has it, its tmux pane's folder does."""
    SID = "33333333-aaaa-bbbb-cccc-333333333333"

    def setUp(self):
        super().setUp()
        self.tree = self.worktree("feat/pane")
        self.state = os.path.join(self._tmp.name, "tmux.json")
        self.env = {"BRIDGE_TMUX": f"{sys.executable} {os.path.join(SKILL, 'tests', 'fake_tmux.py')}",
                    "FAKE_TMUX_STATE": self.state}
        self.own(B, "cli_" + self.SID, "--name", "wk")
        self.write(json.dumps({"name": "wk", "backend": "tmux", "session_id": self.SID, "pane": "%0",
                               "session": "bridge-" + self.b, "focus": self.b, "permission_mode": "bypassPermissions"}),
                   "workers", "wk", "meta.json")

    def pane(self, cwd, **fields):
        pane = {"id": "%0", "session": "bridge-" + self.b, "window": "@0", "cwd": cwd, "command": "claude", "name": "wk",
                "screen": "", "input": "", "submitted": [], "opts": {"@worker": "wk", "@notes": self.notes},
                "dead": False, "dead_status": 0, "title": "", **fields}
        with open(self.state, "w") as f:
            json.dump({"server": True, "panes": [pane]}, f)

    def review(self):
        self.github[self.repo]["open"] = [pr(7, "feat/pane")]
        self.sweep(B, env=self.env)
        self.github[self.repo]["open"] = [pr(7, "feat/pane", "Not ready")]

    def test_the_pane_in_the_worktree_names_the_owner_and_the_record_remembers_it(self):
        self.pane(self.tree)
        self.review()
        out = self.fast(env=self.env)
        self.assertEqual(self.actions(out), [("ROUTE", "#7")], out)
        self.assertEqual(lines(out, "ROUTE")[0][2].split()[0], "worker=wk")
        worker = next(w for w in self.record(self.b)["workers"] if w["id"] == "cli_" + self.SID)
        self.assertEqual(worker["worktree"], self.tree)
        # tmux is gone (the pane closed): the record still says whose worktree it is
        out = self.sweep(B, "--all")
        self.assertEqual(lines(out, "ROUTE")[0][2].split()[0], "worker=wk")

    def test_a_pane_below_the_worktree_counts_too_and_the_full_sweep_asks_the_same_way(self):
        self.pane(os.path.join(self.tree, "apps", "web"))
        self.github[self.repo]["open"] = [pr(7, "feat/pane", "Not ready")]
        out = self.sweep(B, env=self.env)
        self.assertEqual(lines(out, "ROUTE")[0][2].split()[0], "worker=wk")

    def test_a_pane_in_the_main_checkout_or_a_dead_one_owns_nothing(self):
        for number, (cwd, fields) in enumerate(((self.repo, {}), (self.tree, {"dead": True, "dead_status": 1})), 7):
            with self.subTest(cwd=cwd, dead=bool(fields)):
                self.pane(cwd, **fields)
                self.github[self.repo]["open"] = [pr(number, "feat/pane")]
                self.sweep(A, env=self.env)  # the duty focus sees a PR nobody owns
                self.github[self.repo]["open"] = [pr(number, "feat/pane", "Not ready")]
                out = self.fast(me=A, env=self.env)
                self.assertEqual(lines(out, "ROUTE")[0][2].split()[0], "worker=-", out)

    def test_a_merged_pr_names_its_cli_worker(self):
        self.pane(self.tree)
        self.sweep(B, env=self.env)
        self.github[self.repo]["merged"] = [merged(7, "feat/pane")]
        out = self.fast(env=self.env)
        self.assertEqual(self.actions(out), [("MERGED", "#7")], out)
        self.assertIn("worker=wk", out)


class FastRunnersTest(PrLaneCase):
    """The Stop-hook waiter and the watch run the poll between sweeps."""
    ENV = {"BRIDGE_PR_POLL_EVERY": "1", "BRIDGE_SWEEP_EVERY": "0", "BRIDGE_POLL": "0.2", "BRIDGE_DEBOUNCE": "0"}

    def setUp(self):
        super().setUp()
        self.own(A, W2, "--pr", "6")  # the duty focus's own worker, so A's waiter has the PR
        self.tool("bridge-inbox.py", "register", "--notes", self.notes, me=A)
        self.github[self.repo]["open"] = [pr(6, "x")]
        self.sweep(A)
        self.github[self.repo]["open"] = [pr(6, "x", "Not ready")]
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)

    def env(self, **extra):
        return {"PATH": self.fake + os.pathsep + os.environ["PATH"], "FAKE_DIR": self.fake, **self.ENV, **extra}

    def waiter(self, **extra):
        return self.run_script("bridge-hook.py", ["wait"], me=A, stdin="{}", extra_env=self.env(**extra), timeout=30)

    def test_the_waiter_wakes_the_master_with_the_review_and_the_do_hint(self):
        r = self.waiter()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("ROUTE", r.stdout)
        self.assertIn("worker=" + W2, r.stdout)
        self.assertIn("do ROUTE:", r.stdout)

    def test_a_replaced_waiter_does_not_start_the_poll_clock_again(self):
        self.assertEqual(self.waiter(BRIDGE_PR_POLL_EVERY="3600").returncode, 2)  # due at once: no poll yet
        self.github[self.repo]["open"] = [pr(6, "x", "Undecided")]
        with open(os.path.join(self.fake, "gh.json"), "w") as f:
            json.dump(self.github, f)
        r = self.waiter(BRIDGE_PR_POLL_EVERY="3600", BRIDGE_WAIT_MAX="2")
        self.assertEqual((r.returncode, r.stdout), (0, ""))  # a turn end made a new waiter: still not due

    def test_off_means_no_poll(self):
        r = self.waiter(BRIDGE_PR_POLL_EVERY="0", BRIDGE_WAIT_MAX="2")
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_the_watch_prints_it_once(self):
        proc = subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "bridge-inbox.py"), "watch", "--notes", self.notes],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=self.script_env(A, extra_env=self.env()))
        time.sleep(5)
        proc.terminate()
        out, err = proc.communicate(timeout=10)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(lines(out, "ROUTE")), 1, out)
        self.assertIn("do ROUTE:", out)


if __name__ == "__main__":
    unittest.main()
