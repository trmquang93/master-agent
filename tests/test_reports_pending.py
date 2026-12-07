import json
import os
import unittest

from helpers import A, B, W1, W2, ProjectCase, lines


def listing(*rows):
    return json.dumps([{"sessionId": s, "isRunning": running, "isArchived": False, "lastActivityAt": stamp,
                        "name": "n", "title": "t"} for s, running, stamp in rows])


class ReportsTest(ProjectCase):
    def setUp(self):
        super().setUp()
        self.create("web", me=A)
        self.create("ios", me=B)
        self.focus("own", "--worker", W1, me=A)
        self.focus("own", "--worker", W2, me=B)

    def reports(self, me, stdin):
        return self.tool("reports.py", "--notes", self.notes, me=me, stdin=stdin)

    def test_reports_keeps_other_focus_state(self):
        both = listing((W1, False, "1"), (W2, False, "1"), ("local_stranger", False, "1"))
        self.assertEqual([l[1] for l in lines(self.reports(A, both), "READ")], [W1])
        self.assertEqual([l[1] for l in lines(self.reports(B, both), "READ")], [W2])
        for me in (A, B):
            out = self.reports(me, both)
            self.assertNotIn("READ", out)
            self.assertIn("SESSIONS_QUIET", out)

    def test_quiet_looks_only_at_my_workers(self):
        rows = listing((W1, False, "1"), (W2, True, "1"))
        self.reports(A, rows)
        self.assertIn("SESSIONS_QUIET", self.reports(A, rows))
        self.assertNotIn("SESSIONS_QUIET", self.reports(B, rows))

    def test_without_stdin_reads_the_session_cache(self):
        self.assertIn("NEED_SESSIONS", self.tool("reports.py", "--notes", self.notes, me=A, stdin="", ok=False))
        self.reports(A, listing((W1, False, "1")))
        self.write(json.dumps({"at": __import__("bridge_common").now_iso(),
                               "sessions": json.loads(listing((W1, False, "2")))}), "state", "sessions.json")
        out = self.tool("reports.py", "--notes", self.notes, me=A, stdin="")
        self.assertEqual([l[1] for l in lines(out, "READ")], [W1])

    def test_seen_survives_a_partial_list(self):
        self.reports(A, listing((W1, False, "1")))
        self.reports(A, listing())
        self.assertNotIn("READ", self.reports(A, listing((W1, False, "1"))))
        self.assertIn("READ", self.reports(A, listing((W1, False, "2"))))

    def test_mark_seen(self):
        self.tool("reports.py", "--notes", self.notes, "--seen", W1, me=A)
        self.assertEqual(self.data("focus", "web-aaaa", "state", "reports-seen.json"), {W1: "seen"})


class PendingTest(ProjectCase):
    def pending(self, me, *args):
        return self.tool("pending-start.py", "--notes", self.notes, *args, me=me)

    def test_owner_message_leaves_other_away_on(self):
        self.create("web", me=A)
        self.create("ios", me=B)
        self.pending(A, "add", "a-job", "/a.md")
        self.pending(B, "add", "b-job", "/b.md")
        for _ in range(2):
            self.pending(B, "tick")
        out = self.pending(A, "owner")
        self.assertIn("a-job", out)
        self.assertNotIn("b-job", out)
        self.assertTrue(self.data("focus", "ios-bbbb", "state", "away-state.json")["on"])
        self.assertEqual(self.data("focus", "web-aaaa", "state", "pending-starts.json")["a-job"]["checks"], 0)

    def test_notes_option_after_the_command_is_the_same_as_before_it(self):
        self.create("web", me=A)
        out = self.tool("pending-start.py", "add", "--notes", self.notes, "job", "/a.md", "A title", me=A)
        self.assertIn("job", out)
        self.assertEqual(self.data("focus", "web-aaaa", "state", "pending-starts.json"),
                         {"job": {"brief": "/a.md", "title": "A title", "checks": 0}})
        self.assertIn("job", self.tool("pending-start.py", "list", "--notes", self.notes, me=A))

    def test_an_option_where_the_name_goes_is_refused_with_the_usage(self):
        self.create("web", me=A)
        for cmd, rest in (("add", ["--bogus", "/a.md"]), ("done", ["-x"]), ("agent-start", ["--b", "br", "/a.md"]),
                          ("agent-done", ["-y"])):
            out = self.tool("pending-start.py", "--notes", self.notes, cmd, *rest, me=A, ok=False)
            self.assertIn("ERROR", out, cmd)
            self.assertIn("--notes <notes> add <name> <brief-file>", out, cmd)
        self.assertFalse(os.path.exists(self.path("focus", "web-aaaa", "state", "pending-starts.json")))

    def test_needs_a_focus(self):
        self.assertIn("NOT_ATTACHED", self.tool("pending-start.py", "--notes", self.notes, "list", ok=False))


if __name__ == "__main__":
    unittest.main()
