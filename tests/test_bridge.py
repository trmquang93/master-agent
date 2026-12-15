"""bridge.py start/stop/doctor: one command each for what the master used to do in five steps."""
import json
import os
import subprocess
import unittest

from helpers import A, W1, ProjectCase, lines
import focus  # noqa: E402 (helpers puts the skill on sys.path)
from test_hooks import HookCase, listed, row


class LifeCycleTest(HookCase):
    def bridge(self, *args, ok=True, **kw):
        return self.tool("bridge.py", *args, ok=ok, **kw)

    def masters(self):
        path = os.path.join(os.path.dirname(self.registry), "masters.json")
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return json.load(f)

    def test_start_creates_registers_renders_and_names_the_gaps(self):
        out = self.bridge("start", "--title", "web", "--new", cwd=self.repo)  # notes found from the cwd
        fid = lines(out, "CREATED")[0][1]
        self.assertTrue(lines(out, "REGISTERED"))
        self.assertTrue(os.path.exists(self.path("focus", fid, "items.json")))
        self.assertTrue(lines(out, "EXCLUDED"))
        self.assertTrue(lines(out, "HOOKS_MISSING"))
        self.assertEqual(len(lines(out, "NEXT")), 2)
        self.assertEqual(self.masters(), {A: self.notes})

        self.bridge("hooks", "install")
        again = self.bridge("start", "--notes", self.notes)
        self.assertEqual(lines(again, "MINE")[0][1], fid)
        self.assertEqual((lines(again, "EXCLUDED"), lines(again, "HOOKS_MISSING")), ([], []))

    def test_start_stops_at_ask_without_registering(self):
        fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, me=A)
        self.focus("attach", fid, "--force", me="local_cccc3333-0000-0000-0000-000000000000")
        self.age(fid, 60 * 24)  # its holder went quiet: open work, unattended
        out = self.bridge("start", "--notes", self.notes, me="local_dddd4444-0000-0000-0000-000000000000")
        self.assertTrue(lines(out, "ASK"))
        self.assertEqual(lines(out, "REGISTERED"), [])

    def test_stop_makes_the_hooks_ignore_the_session(self):
        fid = lines(self.bridge("start", "--notes", self.notes, "--title", "web", "--new"), "CREATED")[0][1]
        self.focus("own", "--worker", W1)
        out = self.bridge("stop", "--notes", self.notes)
        self.assertTrue(lines(out, "STOPPED"))
        self.assertEqual(self.masters(), {})
        r = self.hook("post-tool", listed(row(W1, isArchived=True)))
        self.assertEqual(r.stdout, "")
        self.assertEqual([w["id"] for w in self.record(fid)["workers"]], [W1])  # not pruned: inert

    def test_doctor_checks_the_sessions_cache_only_in_the_app(self):
        self.bridge("start", "--notes", self.notes, "--title", "web", "--new")
        names = {l[1] for l in lines(self.bridge("doctor", "--notes", self.notes), "FIX") + lines(
            self.bridge("doctor", "--notes", self.notes), "OK")}
        self.assertIn("sessions-cache", names)
        self.bridge("start", "--notes", self.notes, "--title", "cli", "--new", me=None, cli="cli-abcd1234")
        out = self.bridge("doctor", "--notes", self.notes, me=None, cli="cli-abcd1234")
        names = {l[1] for l in lines(out, "FIX") + lines(out, "OK")}
        self.assertIn("focus", names)
        self.assertNotIn("sessions-cache", names)

    def test_doctor_names_each_fix(self):
        self.bridge("start", "--notes", self.notes, "--title", "web", "--new")
        out = self.bridge("doctor", "--notes", self.notes)
        fixes = {l[1] for l in lines(out, "FIX")}
        self.assertIn("hooks", fixes)
        self.assertNotIn("gitignore", fixes)  # start excluded it
        self.assertNotIn("focus", fixes)
        self.assertNotIn("watch", fixes)
        self.bridge("hooks", "install")
        self.assertNotIn("hooks", {l[1] for l in lines(self.bridge("doctor", "--notes", self.notes), "FIX")})
        self.assertEqual(lines(out, "GUARDS")[0][1], "deny")
        self.assertNotIn("guard_bash", fixes)
        self.write(json.dumps({"repo": self.repo, "guard_bash": ["(unclosed"]}), "config.json")
        self.assertIn("guard_bash", {l[1] for l in lines(self.bridge("doctor", "--notes", self.notes), "FIX")})

    def test_doctor_flags_an_install_from_before_the_sendmessage_guard(self):
        self.bridge("start", "--notes", self.notes, "--title", "web", "--new")
        self.bridge("hooks", "install")
        path = os.path.join(self._tmp.name, ".claude", "settings.json")  # HOME is the temp folder
        with open(path) as f:
            data = json.load(f)
        group = next(g for g in data["hooks"]["PreToolUse"] if "bridge-hook.py" in json.dumps(g))
        group["matcher"] = group["matcher"].replace("|SendMessage", "")
        with open(path, "w") as f:
            json.dump(data, f)
        out = self.bridge("doctor", "--notes", self.notes)
        self.assertIn("hooks", {l[1] for l in lines(out, "FIX")})
        self.assertIn("hooks install", [l for l in lines(out, "FIX") if l[1] == "hooks"][0][2])
        self.assertRegex(self.bridge("hooks", "status"), r"HOOK\tPreToolUse\tpre-tool\tstale")  # install stays the user's

    def test_rendered_open_items_without_items_json_count_no_worker_rows(self):
        fid = lines(self.bridge("start", "--notes", self.notes, "--title", "web", "--new"), "CREATED")[0][1]
        self.focus("own", "--worker", W1)
        self.bridge("start", "--notes", self.notes)  # renders the worker row
        folder = os.path.join(self.notes, "focus", fid)
        os.remove(os.path.join(folder, "items.json"))
        with open(os.path.join(folder, "open-items.md")) as f:
            self.assertIn(W1, f.read())
        self.assertEqual(focus.open_items(self.notes, fid), 0)


class NoGitProjectTest(ProjectCase):
    """A project folder with no .git: the errors name the one accepted notes path, nothing stray is written."""
    FORM = "<project>/.claude/session-bridge-notes"

    def test_start_without_git_names_the_accepted_path(self):
        out = self.tool("bridge.py", "start", "--title", "web", "--new", ok=False, cwd=self.repo)
        self.assertIn(self.FORM, out)
        self.assertIn("bridge.py start --notes", out)

    def test_start_with_a_notes_path_of_another_form_names_the_accepted_path(self):
        out = self.tool("bridge.py", "start", "--notes", os.path.join(self.repo, ".master-notes"), "--title", "web",
                        "--new", ok=False)
        self.assertIn("NOT_ATTACHED", out)
        self.assertIn(self.FORM, out)
        self.assertNotIn("run focus.py join first", out)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".master-notes")))

    def test_other_commands_point_at_start(self):
        out = self.tool("reports.py", "--notes", os.path.join(self.repo, ".master-notes"), ok=False)
        self.assertIn("NOT_ATTACHED", out)
        self.assertIn("bridge.py start", out)
        self.assertIn(self.FORM, out)

    def test_start_without_git_writes_no_exclude_file_and_says_so(self):
        out = self.tool("bridge.py", "start", "--notes", self.notes, "--title", "web", "--new")
        self.assertEqual(lines(out, "EXCLUDED"), [])
        self.assertTrue(lines(out, "EXCLUDE_SKIPPED"))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "info")))
        self.assertNotIn("gitignore", {l[1] for l in lines(self.tool("bridge.py", "doctor", "--notes", self.notes),
                                                          "FIX")})

    def test_start_in_a_git_repo_still_writes_the_clone_exclude(self):
        subprocess.run(["git", "init", "-q", self.repo], check=True, capture_output=True)
        out = self.tool("bridge.py", "start", "--notes", self.notes, "--title", "web", "--new")
        self.assertTrue(lines(out, "EXCLUDED"))
        with open(os.path.join(self.repo, ".git", "info", "exclude")) as f:
            self.assertIn("/.claude/session-bridge-notes/", f.read())
        self.assertFalse(os.path.exists(os.path.join(self.repo, "info")))


if __name__ == "__main__":
    unittest.main()
