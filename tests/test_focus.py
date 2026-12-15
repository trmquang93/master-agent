import json
import os
import subprocess
import sys
import unittest

from helpers import A, B, C, SKILL, W1, W2, ProjectCase, lines, sessions


class JoinTest(ProjectCase):
    def test_first_join_creates_focus_and_config(self):
        fid = self.create("iOS release")
        self.assertEqual(fid, "ios-release-aaaa")
        rec = self.record(fid)
        self.assertEqual(rec["session"]["host"], A)
        self.assertEqual(rec["session"]["app"], "Claude")
        self.assertEqual(rec["session"]["cli"], "cli-aaaa")
        self.assertEqual(self.data("config.json"), {"repo": self.repo})
        for sub in ("briefs", "state"):
            self.assertTrue(os.path.isdir(self.path("focus", fid, sub)))
        self.assertTrue(os.path.isfile(self.path("focus", fid, "open-items.md")))

    def test_existing_config_is_not_overwritten(self):
        self.write('{"repo": "/elsewhere", "bot": "b"}', "config.json")
        self.create("x")
        self.assertEqual(self.data("config.json"), {"repo": "/elsewhere", "bot": "b"})

    def test_vietnamese_title_becomes_ascii_id(self):
        self.assertEqual(self.create("Phát hành bản Đẹp!"), "phat-hanh-ban-dep-aaaa")

    def test_same_session_joining_again_keeps_its_focus(self):
        fid = self.create("web")
        out = self.focus("join", "--title", "something else", cli="cli-new")
        self.assertIn(f"MINE\t{fid}", out)
        self.assertEqual(self.focus_ids(), [fid])
        self.assertEqual(self.record(fid)["session"]["cli"], "cli-new")

    def test_second_session_gets_its_own_focus(self):
        a = self.create("web")
        out = self.focus("join", "--title", "web", me=B)
        b = "web-bbbb"
        self.assertIn(f"CREATED\t{b}", out)
        self.assertEqual(self.focus_ids(), sorted([a, b]))
        self.assertEqual(self.record(a)["session"]["host"], A)

    def test_join_asks_before_creating_when_a_closed_focus_has_work(self):
        a = self.create("web")
        self.focus("own", "--worker", W1, "--name", "landing")
        out = self.focus("join", "--title", "ios", "--sessions", "-", me=B, stdin=sessions((A, True)))
        self.assertIn(f"ASK\t{a}", out)
        self.assertNotIn("CREATED", out)
        self.assertEqual(self.focus_ids(), [a])

    def test_join_ignores_closed_focus_without_work(self):
        self.create("web")
        out = self.focus("join", "--title", "ios", "--sessions", "-", me=B, stdin=sessions((A, True)))
        self.assertIn("CREATED\tios-bbbb", out)

    def test_open_items_count_as_work(self):
        a = self.create("web")
        self.write("# x\n\n| # | Item |\n| --- | --- |\n| 1 | decide icon |\n", "focus", a, "open-items.md")
        out = self.focus("join", "--title", "ios", "--sessions", "-", me=B, stdin=sessions((A, True)))
        self.assertIn(f"ASK\t{a}", out)
        self.assertIn("items=1", out)

    def test_stale_unlisted_focus_is_asked_about_but_fresh_one_is_not(self):
        a = self.create("web")
        self.focus("own", "--worker", W1)
        out = self.focus("join", "--title", "ios", me=B)
        self.assertIn("CREATED", out)
        self.age(a, 60)
        out = self.focus("join", "--title", "docs", me=C)
        self.assertIn(f"ASK\t{a}", out)

    def test_cli_session_without_app_id_gets_a_cli_identity(self):
        out = self.focus("join", "--title", "x", me=None, cli="abcd1234-0000")
        self.assertIn("CREATED\tx-abcd", out)

    def test_refuses_without_any_session_id(self):
        out = self.focus("join", "--title", "x", me=None, cli="", extra_env={"CLAUDE_CODE_SESSION_ID": ""}, ok=False)
        self.assertIn("CLAUDE_CODE_SESSION_ID", out)


class CliRestartTest(ProjectCase):
    """A restarted CLI master gets a new cli_ id: the focus of its dead predecessor is asked about, never
    left behind and never taken silently (a second CLI master may be alive in the same project)."""
    OLD, NEW = "cli-old11111", "cli-new22222"

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=None, cli=self.OLD)
        self.focus("own", "--worker", "a3f9c2d41b7e5a60", me=None, cli=self.OLD)

    def test_start_asks_about_the_focus_of_another_cli_session(self):
        out = self.focus("join", "--title", "web again", me=None, cli=self.NEW)
        self.assertEqual(lines(out, "ASK")[0][1], self.fid)
        self.assertEqual(lines(out, "CREATED") + lines(out, "NEW_NEEDS_TITLE"), [])
        self.assertEqual(self.focus_ids(), [self.fid])
        self.assertIn("CREATED", self.focus("join", "--title", "web again", "--new", me=None, cli=self.NEW))

    def test_bridge_start_without_a_title_asks_too(self):
        out = self.tool("bridge.py", "start", "--notes", self.notes, me=None, cli=self.NEW)
        self.assertEqual(lines(out, "ASK")[0][1], self.fid)
        self.assertEqual(lines(out, "NEW_NEEDS_TITLE"), [])

    def test_a_cli_focus_without_work_is_not_asked_about(self):
        self.focus("own", "--worker", "a3f9c2d41b7e5a60", "--remove", me=None, cli=self.OLD)
        self.assertIn("CREATED", self.focus("join", "--title", "web again", me=None, cli=self.NEW))

    def test_attach_within_the_heartbeat_window_needs_the_users_go_ahead(self):
        out = self.focus("attach", self.fid, me=None, cli=self.NEW, ok=False)
        self.assertIn("another CLI session", out)
        self.assertIn("go-ahead", out)
        self.assertIn("--force", out)
        self.assertEqual(self.record(self.fid)["session"]["host"], "cli_" + self.OLD)
        self.assertIn("ATTACHED", self.focus("attach", self.fid, "--force", me=None, cli=self.NEW))
        self.assertEqual(self.record(self.fid)["session"]["host"], "cli_" + self.NEW)

    def test_attach_after_the_heartbeat_went_stale_needs_no_force(self):
        self.age(self.fid, 60)
        self.assertIn("ATTACHED", self.focus("attach", self.fid, me=None, cli=self.NEW))

    def test_a_desktop_master_is_not_asked_about_a_cli_focus(self):
        self.assertIn("CREATED", self.focus("join", "--title", "ios", me=A))


class ListTest(ProjectCase):
    def test_status_per_focus(self):
        a = self.create("live", me=A)
        b = self.create("closed", me=B)
        c = self.create("other app", me=C, app="Claude-2")
        out = self.focus("list", "--sessions", "-", me="local_dddd4444-0000-0000-0000-000000000000",
                         stdin=sessions((A, False), (B, True)))
        status = {l.split("\t")[1]: l.split("\t")[2] for l in out.splitlines() if l.startswith("FOCUS\t")}
        self.assertEqual(status, {a: "live", b: "closed", c: "unseen"})

    def test_own_focus_is_live_though_the_list_leaves_this_session_out(self):
        a = self.create("web", me=A)
        self.age(a, 60)
        self.assertIn(f"FOCUS\t{a}\tlive", self.focus("list", "--sessions", "-", me=A, stdin="[]"))

    def test_accepts_sessions_from_a_file(self):
        a = self.create("web")
        f = os.path.join(self._tmp.name, "s.json")
        with open(f, "w") as h:
            h.write(sessions((A, True)))
        self.assertIn(f"FOCUS\t{a}\tclosed", self.focus("list", "--sessions", f, me=B))

    def test_bad_sessions_json_is_an_error(self):
        self.create("web")
        self.focus("list", "--sessions", "-", stdin="not json", ok=False)


class OwnershipTest(ProjectCase):
    def test_own_records_and_updates_a_worker(self):
        a = self.create("web")
        self.focus("own", "--worker", W1, "--name", "landing")
        self.focus("own", "--worker", W1, "--branch", "feat/x", "--worktree", "/wt", "--pr", "7")
        self.focus("own", "--worker", W1, "--pr", "7", "--pr", "9")
        self.assertEqual(self.record(a)["workers"], [{
            "id": W1, "name": "landing", "worktree": "/wt", "branch": "feat/x", "prs": [7, 9], "app": "Claude"}])

    def test_remove_worker(self):
        a = self.create("web")
        self.focus("own", "--worker", W1)
        self.focus("own", "--worker", W1, "--remove")
        self.assertEqual(self.record(a)["workers"], [])

    def test_own_remove_refuses_open_plan(self):
        a = self.create("web")
        plan = os.path.join(self.notes, "focus", a, "briefs", "x-plan.md")
        self.write("# plan\n", "focus", a, "briefs", "x-plan.md")
        self.focus("own", "--worker", W1, "--name", "x-plan")
        self.tool("plan.py", "mark", W1, "--path", plan, "--notes", self.notes)
        out = self.focus("own", "--worker", W1, "--remove", ok=False)
        self.assertIn("not approved yet", out)
        self.assertIn(f"plan.py drop {W1}", out)
        self.assertEqual([w["id"] for w in self.record(a)["workers"]], [W1])
        self.tool("plan.py", "drop", W1, "--reason", "owner: not needed", "--notes", self.notes)
        self.focus("own", "--worker", W1, "--remove")
        self.assertEqual(self.record(a)["workers"], [])

    def test_cannot_own_a_worker_of_another_focus(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B)
        self.focus("own", "--worker", W1, me=A)
        out = self.focus("own", "--worker", W1, me=B, ok=False)
        self.assertIn(a, out)
        self.assertEqual(self.record(b)["workers"], [])

    def test_move_transfers_worker_and_its_claims(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B)
        self.focus("own", "--worker", W1, me=A)
        rec = self.record(a)
        rec["claims"] = [{"name": "ios", "paths": ["ios"], "worker": W1}]
        self.write(json.dumps(rec), "focus", a, "focus.json")
        self.focus("move", "--worker", W1, "--to", b, me=A)
        self.assertEqual(self.record(a)["workers"], [])
        self.assertEqual(self.record(a)["claims"], [])
        self.assertEqual([w["id"] for w in self.record(b)["workers"]], [W1])
        self.assertEqual(self.record(b)["claims"], [{"name": "ios", "paths": ["ios"], "worker": W1}])

    def test_move_unknown_worker_or_focus_is_an_error(self):
        a = self.create("web")
        self.focus("move", "--worker", W1, "--to", a, ok=False)
        self.focus("own", "--worker", W1)
        self.focus("move", "--worker", W1, "--to", "nope", ok=False)
        self.focus("move", "--worker", W1, "--to", "../x", ok=False)
        self.assertEqual(len(self.record(a)["workers"]), 1)

    def test_parallel_owns_lose_nothing(self):
        a = self.create("web")
        ids = [f"local_{i:08d}-0000-0000-0000-000000000000" for i in range(12)]
        env = {"PATH": os.environ["PATH"], "CLAUDE_CODE_HOST_SESSION_ID": A}
        procs = [subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "focus.py"), "own",
                                   "--notes", self.notes, "--worker", w], env=env,
                                  stdout=subprocess.DEVNULL) for w in ids]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * len(ids))
        self.assertEqual(sorted(w["id"] for w in self.record(a)["workers"]), ids)


class AttachTest(ProjectCase):
    def test_attach_moves_workers(self):
        a = self.create("web", me=A)
        self.focus("own", "--worker", W1, "--name", "landing", "--branch", "feat/x", me=A)
        out = self.focus("attach", a, "--sessions", "-", me=B, stdin=sessions((A, True)))
        self.assertIn(f"ATTACHED\t{a}", out)
        self.assertIn(f"WORKER\t{W1}\tlanding\tfeat/x\tapp=Claude", out)
        rec = self.record(a)
        self.assertEqual(rec["session"]["host"], B)
        self.assertEqual([p["host"] for p in rec["past_sessions"]], [A])
        self.focus("own", "--worker", W2, me=B)
        self.assertEqual(len(self.record(a)["workers"]), 2)

    def test_attach_from_another_app_flags_workers(self):
        a = self.create("web", me=A, app="Claude")
        self.focus("own", "--worker", W1, me=A)
        self.age(a, 60)
        out = self.focus("attach", a, me=B, app="Claude-2")
        self.assertIn("OTHER_APP", out)
        self.assertEqual(self.record(a)["workers"][0]["app"], "Claude")

    def test_attach_refuses_a_live_focus_unless_forced(self):
        a = self.create("web", me=A)
        out = self.focus("attach", a, "--sessions", "-", me=B, stdin=sessions((A, False)), ok=False)
        self.assertIn("live", out)
        self.assertEqual(self.record(a)["session"]["host"], A)
        self.focus("attach", a, "--force", me=B)
        self.assertEqual(self.record(a)["session"]["host"], B)

    def test_attach_refuses_fresh_unseen_focus(self):
        a = self.create("web", me=A)
        self.focus("attach", a, me=B, ok=False)

    def test_one_session_holds_one_focus(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B)
        self.age(a, 60)
        self.focus("attach", a, me=B)
        self.assertIsNone(self.record(b)["session"])

    def test_old_session_learns_it_was_taken_over(self):
        a = self.create("web", me=A)
        self.focus("attach", a, "--force", me=B)
        self.assertIn(f"TAKEN_OVER\t{a}\tby={B}", self.focus("heartbeat", me=A))
        self.assertIn(f"TAKEN_OVER\t{a}", self.focus("join", "--title", "again", me=A))
        self.focus("own", "--worker", W1, me=A, ok=False)


class HeartbeatDutyTest(ProjectCase):
    def test_heartbeat_refreshes_time_and_cli_id(self):
        a = self.create("web")
        self.age(a, 60)
        before = self.record(a)["session"]["heartbeat"]
        self.focus("heartbeat", cli="cli-after-clear")
        rec = self.record(a)["session"]
        self.assertGreater(rec["heartbeat"], before)
        self.assertEqual(rec["cli"], "cli-after-clear")

    def test_duty_is_longest_attached_live_focus(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B)
        self.age(a, 1, attached_minutes=50)
        self.age(b, 1, attached_minutes=90)
        self.assertIn(f"DUTY\t{b}\tmine=no", self.focus("duty", me=A))
        self.assertIn(f"DUTY\t{b}\tmine=yes", self.focus("duty", me=B))

    def test_duty_passes_when_stale(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B)
        self.age(a, 1, attached_minutes=50)
        self.age(b, 26, attached_minutes=90)
        self.assertIn(f"DUTY\t{a}\tmine=yes", self.focus("duty", me=A))
        self.age(a, 26)
        self.assertIn("NO_DUTY", self.focus("duty", me=A))


if __name__ == "__main__":
    unittest.main()


class NotesPathTest(ProjectCase):
    """A relative --notes once created a second notes tree inside the checkout (the cwd)."""

    def test_relative_notes_is_refused_and_creates_nothing(self):
        self.git_init()
        self.create("web")
        relative = self.notes.lstrip("/")
        before = sorted(os.listdir(self.repo))
        for script, args in (("focus.py", ["heartbeat", "--notes", relative]),
                             ("memory.py", ["add", "--notes", relative, "--kind", "fact", "x"]),
                             ("sweep.py", ["--notes", relative]),
                             ("reports.py", ["--notes", relative]),
                             ("pending-start.py", ["--notes", relative, "list"]),
                             ("bridge-inbox.py", ["register", "--notes", relative])):
            r = self.run_script(script, args, cwd=self.repo, stdin="[]")
            self.assertEqual(r.returncode, 2, script + r.stdout + r.stderr)
            self.assertIn("absolute", r.stdout, script)
        self.assertEqual(sorted(os.listdir(self.repo)), before)

    def test_default_notes_from_worktree_cwd(self):
        self.git_init()
        fid = self.create("web")
        tree = self.worktree("feat/x")
        r = self.run_script("focus.py", ["heartbeat"], cwd=tree)
        self.assertEqual(r.stdout.split("\t")[:2], ["HEARTBEAT", fid + "\n"], r.stdout + r.stderr)

    def test_unknown_folder_is_refused_without_join(self):
        other = os.path.join(self.repo, "elsewhere")
        r = self.run_script("focus.py", ["heartbeat", "--notes", other])
        self.assertIn("NOT_ATTACHED", r.stdout)
        self.assertFalse(os.path.exists(other))


class PruneTest(ProjectCase):
    """Archived workers used to stay on the focus until the master removed each one by hand."""

    def setUp(self):
        super().setUp()
        self.git_init()
        self.fid = self.create("web")
        self.focus("own", "--worker", W1, "--name", "one", "--pr", "7")
        self.focus("own", "--worker", W2, "--name", "two")

    def workers(self):
        return [w["id"] for w in self.record(self.fid)["workers"]]

    def test_attach_prunes_archived_workers(self):
        out = self.focus("attach", self.fid, "--force", "--sessions", "-", me=B,
                         stdin=sessions((W1, True), (W2, False), (A, False)))
        self.assertEqual([l[1] for l in lines(out, "PRUNED")], [W1])
        self.assertEqual([l[1] for l in lines(out, "WORKER")], [W2])
        self.assertEqual([w["id"] for w in self.record(self.fid)["past_work"]], [W1])

    def test_prune_uses_the_cache_a_given_list_refreshed(self):
        self.focus("list", "--sessions", "-", stdin=sessions((W1, False), (W2, True)))
        out = self.focus("prune")
        self.assertEqual([l[1] for l in lines(out, "PRUNED")], [W2])
        self.assertEqual(self.workers(), [W1])

    def test_no_or_stale_cache_needs_sessions(self):
        self.assertIn("NEED_SESSIONS", self.focus("prune", ok=False))
        self.write(json.dumps({"at": "2020-01-01T00:00:00+00:00",
                               "sessions": [{"sessionId": W1, "isArchived": True}]}), "state", "sessions.json")
        self.assertIn("NEED_SESSIONS", self.focus("prune", ok=False))
        self.assertEqual(self.workers(), [W1, W2])

    def test_past_work_is_forgotten_after_14_days(self):
        self.focus("own", "--worker", W1, "--remove")
        rec = self.record(self.fid)
        rec["past_work"][0]["removed"] = "2020-01-01T00:00:00+00:00"
        self.write(json.dumps(rec), "focus", self.fid, "focus.json")
        self.focus("prune", "--sessions", "-", stdin=sessions((W2, False)))
        self.assertEqual(self.record(self.fid)["past_work"], [])
