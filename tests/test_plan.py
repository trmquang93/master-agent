"""plan.py: the owner's approval of a planning session's plan, kept per focus in plans.json."""
import os
import unittest

from helpers import A, W1, ProjectCase, lines


class PlanTest(ProjectCase):
    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)
        self.file = os.path.join(self.notes, "focus", self.fid, "briefs", "x-plan.md")
        self.write("# plan\n", "focus", self.fid, "briefs", "x-plan.md")
        self.focus("own", "--worker", W1, "--name", "x-plan")
        self.plan("mark", W1, "--path", self.file)

    def plan(self, *args, ok=True):
        return self.tool("plan.py", *args, "--notes", self.notes, ok=ok)

    def state(self):
        return lines(self.plan("list"), "PLAN")[0][1]

    def test_drop_needs_reason(self):
        self.plan("drop", W1, ok=False)
        self.plan("drop", W1, "--reason", "  ", ok=False)
        self.assertEqual(self.state(), "open")
        out = self.plan("drop", "x-plan", "--reason", "owner: other way")
        self.assertEqual(lines(out, "PLAN_DROPPED")[0][1:4], [W1, "x-plan", os.path.realpath(self.file)])
        self.assertEqual(self.state(), "dropped")


if __name__ == "__main__":
    unittest.main()
