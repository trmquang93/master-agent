"""bridge.py start/stop/doctor/footer: one command each for what the master used to do in five steps."""
import json
import os
import unittest

from helpers import A, W1, lines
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
        self.assertTrue(lines(out, "GITIGNORE"))
        self.assertTrue(lines(out, "HOOKS_MISSING"))
        self.assertEqual(len(lines(out, "NEXT")), 2)
        self.assertEqual(self.masters(), {A: self.notes})

        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write(".claude/session-bridge-notes/\n")
        self.bridge("hooks", "install")
        again = self.bridge("start", "--notes", self.notes)
        self.assertEqual(lines(again, "MINE")[0][1], fid)
        self.assertEqual((lines(again, "GITIGNORE"), lines(again, "HOOKS_MISSING")), ([], []))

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

    def test_doctor_names_each_fix(self):
        self.bridge("start", "--notes", self.notes, "--title", "web", "--new")
        out = self.bridge("doctor", "--notes", self.notes)
        fixes = {l[1] for l in lines(out, "FIX")}
        self.assertIn("hooks", fixes)
        self.assertIn("gitignore", fixes)
        self.assertNotIn("focus", fixes)
        self.assertNotIn("watch", fixes)
        self.bridge("hooks", "install")
        self.assertNotIn("hooks", {l[1] for l in lines(self.bridge("doctor", "--notes", self.notes), "FIX")})
        self.assertEqual(lines(out, "GUARDS")[0][1], "deny")

    def test_footer_matches_what_the_hook_appends(self):
        fid = lines(self.bridge("start", "--notes", self.notes, "--title", "web", "--new"), "CREATED")[0][1]
        text = self.bridge("footer", "--notes", self.notes, "--name", "fix")
        self.assertTrue(text.startswith("<!-- master-agent worker footer -->"))
        self.assertIn(A, text)
        self.assertIn(self.path("focus", fid, "agents", "fix.md"), text)


if __name__ == "__main__":
    unittest.main()
