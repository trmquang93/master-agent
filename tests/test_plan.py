"""plan.py: the owner's approval of a planning session's plan, kept per focus in plans.json."""
import json
import os
import unittest

from helpers import A, W1, W2, ProjectCase, lines

DOC_ID = "Ci3yFZd55tUkaCPq4svVUj"
LINK = "https://claude.ai/artifact/" + DOC_ID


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


class AttachTest(ProjectCase):
    """A planning worker that chose its own file: a placeholder entry until `plan.py attach`."""

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, "--name", "x-plan")
        self.plan("mark", W1)  # `Plan output:` with no value
        self.elsewhere = os.path.join(self._tmp.name, "anywhere", "x-plan.md")
        os.makedirs(os.path.dirname(self.elsewhere))
        with open(self.elsewhere, "w") as f:
            f.write("# plan\n")

    def plan(self, *args, ok=True):
        return self.tool("plan.py", *args, "--notes", self.notes, ok=ok)

    def plans(self):
        return self.data("focus", self.fid, "plans.json")["plans"]

    def worker(self):
        return next(w for w in self.record(self.fid)["workers"] if w["id"] == W1)

    def test_placeholder_is_listed_as_not_reported(self):
        self.assertEqual(lines(self.plan("list"), "PLAN")[0][1:], ["open", W1, "x-plan", "<not reported>"])
        self.assertEqual(list(self.plans()), ["pending:" + W1])
        self.assertEqual(self.worker()["plan"], "pending:" + W1)

    def test_attach_sets_the_key_and_keeps_identity(self):
        before = self.plans()["pending:" + W1]
        out = self.plan("attach", W1, "--path", self.elsewhere)
        path = os.path.realpath(self.elsewhere)
        self.assertEqual(lines(out, "PLAN_ATTACHED")[0][1:4], [W1, "x-plan", path])
        self.assertEqual(list(self.plans()), [path])
        entry = self.plans()[path]
        for key in ("worker", "name", "state", "since"):
            self.assertEqual(entry[key], before[key], key)
        self.assertEqual(self.worker()["plan"], path)

    def test_attach_moves_an_entry_registered_at_a_wrong_path(self):
        wrong = os.path.join(self.notes, "focus", self.fid, "briefs", "x-plan.md")
        self.focus("own", "--worker", W2, "--name", "y-plan")
        self.plan("mark", W2, "--path", wrong)
        self.plan("attach", "y-plan", "--path", self.elsewhere)
        entry = self.plans()[os.path.realpath(self.elsewhere)]
        self.assertEqual((entry["worker"], entry["name"], entry["state"]), (W2, "y-plan", "open"))
        self.assertNotIn(os.path.realpath(wrong), self.plans())

    def test_attach_refuses_a_missing_or_relative_path(self):
        out = self.plan("attach", W1, "--path", os.path.join(self._tmp.name, "nope.md"), ok=False)
        self.assertIn("no plan file", out)
        out = self.plan("attach", W1, "--path", "anywhere/x-plan.md", ok=False)
        self.assertIn("absolute", out)
        self.assertEqual(list(self.plans()), ["pending:" + W1])

    def test_attach_refuses_an_approved_plan(self):
        self.plan("attach", W1, "--path", self.elsewhere)
        self.plan("approve", W1)
        self.assertIn("reopen", self.plan("attach", W1, "--path", self.elsewhere, ok=False))

    def test_approve_before_attach_prints_the_hint_and_records_nothing(self):
        out = self.plan("approve", W1, ok=False)
        self.assertIn("no plan file reported yet", out)
        self.assertIn(f"plan.py attach {W1} --path", out)
        self.assertEqual(self.plans()["pending:" + W1]["state"], "open")
        self.assertEqual(self.plans()["pending:" + W1]["sha"], "")

    def test_attach_then_approve_records_the_sha(self):
        self.plan("attach", W1, "--path", self.elsewhere)
        self.assertIn("PLAN_APPROVED", self.plan("approve", W1))
        entry = self.plans()[os.path.realpath(self.elsewhere)]
        self.assertEqual(entry["state"], "approved")
        self.assertEqual(len(entry["sha"]), 64)


    def test_a_cli_worker_id_is_found_by_id(self):
        agent = "a3f9c2d41b7e5a60"  # a CLI worker is an Agent id: no `local_` prefix
        self.focus("own", "--worker", agent, "--name", "cli-plan")
        self.plan("mark", agent)
        out = self.plan("attach", agent, "--path", self.elsewhere)
        self.assertEqual(lines(out, "PLAN_ATTACHED")[0][1:3], [agent, "cli-plan"])
        self.assertIn("PLAN_APPROVED", self.plan("approve", agent))
        entry = self.plans()[os.path.realpath(self.elsewhere)]
        self.assertEqual((entry["worker"], entry["state"]), (agent, "approved"))


class DocLinkTest(ProjectCase):
    """A Claude Docs link as the plan: no file to hash, so the owner approves a rev of it."""

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)
        self.focus("own", "--worker", W1, "--name", "x-plan")
        self.plan("mark", W1)  # `Plan output:` with no value: make-plan reports a link

    def plan(self, *args, ok=True):
        return self.tool("plan.py", *args, "--notes", self.notes, ok=ok)

    def plans(self):
        return self.data("focus", self.fid, "plans.json")["plans"]

    def test_attach_and_approve_link(self):
        out = self.plan("attach", W1, "--path", f"https://claude.ai/code/artifact/X-Plan-{DOC_ID}", "--rev", "3")
        self.assertEqual(lines(out, "PLAN_ATTACHED")[0][1:4], [W1, "x-plan", LINK])
        self.assertEqual(list(self.plans()), [LINK])
        self.assertEqual(next(w for w in self.record(self.fid)["workers"] if w["id"] == W1)["plan"], LINK)
        self.assertIn("--rev", self.plan("approve", W1, ok=False))
        self.plan("approve", W1, "--rev", "0", ok=False)
        self.assertEqual(self.plans()[LINK]["state"], "open")
        self.assertIn("PLAN_APPROVED", self.plan("approve", LINK, "--rev", "24"))
        entry = self.plans()[LINK]
        self.assertEqual((entry["state"], entry["rev"], entry["sha"]), ("approved", 24, ""))
        other = "https://claude.ai/artifact/HvcYawpSfZWd6Sctsuw7T3"  # a doc no worker owns
        self.plan("approve", "--path", other, ok=False)
        self.plan("approve", "--path", other, "--rev", "5")
        self.assertEqual((self.plans()[other]["state"], self.plans()[other]["rev"]), ("approved", 5))
        self.assertIn("not a Claude Docs link", self.plan("approve", "--path", "https://claude.ai/chat/x1", "--rev", "1",
                                                          ok=False))

    def test_attach_link_needs_rev(self):
        self.assertIn("--rev", self.plan("attach", W1, "--path", LINK, ok=False))
        self.assertEqual(list(self.plans()), ["pending:" + W1])

    def test_revising_link_needs_newer_rev(self):
        self.plan("attach", W1, "--path", LINK, "--rev", "24")

        def revising():  # what the hook does when the master relays the owner's answers
            data = self.data("focus", self.fid, "plans.json")
            data["plans"][LINK].update(state="revising", relayed_at=data["plans"][LINK]["since"])
            self.write(json.dumps(data), "focus", self.fid, "plans.json")

        revising()
        for rev in ("23", "24"):
            self.assertIn("not revised since the answers", self.plan("approve", W1, "--rev", rev, ok=False))
        self.assertEqual(self.plans()[LINK]["state"], "revising")
        self.assertIn("PLAN_APPROVED", self.plan("approve", W1, "--rev", "24", "--as-is", "answers kept the plan"))
        self.plan("reopen", W1)
        revising()
        self.plan("approve", W1, "--rev", "24", ok=False)  # the approved rev is the one seen now
        self.plan("approve", W1, "--rev", "25")
        self.assertEqual((self.plans()[LINK]["state"], self.plans()[LINK]["rev"]), ("approved", 25))


if __name__ == "__main__":
    unittest.main()
