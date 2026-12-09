import json
import os
import unittest

import bridge_common as common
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

    def ask(self, me, text, *extra):
        out = self.tool("items.py", "add", "--notes", self.notes, "--kind", "ask", *extra, text, me=me)
        return out.split("\t")[1]

    def away(self, fid="web-aaaa"):
        return self.data("focus", fid, "state", "away-state.json")

    def test_ask_unanswered_for_two_sweeps_turns_away_on(self):
        self.create("web", me=A)
        item = self.ask(A, "merge PR 7?")
        first = self.pending(A, "tick")
        self.assertEqual(first.strip(), "none")
        self.assertFalse(self.away()["on"])
        second = self.pending(A, "tick")
        self.assertIn(f"HOLD        {item} merge PR 7?", second)
        self.assertIn("AWAY        on since", second)
        self.assertTrue(self.away()["on"])
        self.assertTrue(self.away()["since"])
        third = self.pending(A, "tick")
        self.assertNotIn("HOLD", third)  # said once; later sweeps only say HELD
        self.assertIn(f"HELD        {item} sweeps=3", third)

    def test_answered_ask_does_not_turn_away_on(self):
        self.create("web", me=A)
        item = self.ask(A, "which icon?")
        self.pending(A, "tick")
        self.tool("items.py", "done", "--notes", self.notes, item, me=A)
        for _ in range(3):
            self.assertEqual(self.pending(A, "tick").strip(), "none")
        self.assertFalse(self.away()["on"])

    def test_wait_and_later_items_do_not_turn_away_on(self):
        self.create("web", me=A)
        for kind in ("wait", "later"):
            self.tool("items.py", "add", "--notes", self.notes, "--kind", kind, "x", me=A)
        for _ in range(3):
            self.pending(A, "tick")
        self.assertFalse(self.away()["on"])

    def test_user_message_turns_it_off_and_lists_what_waited(self):
        self.create("web", me=A)
        item = self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        out = self.pending(A, "owner")
        self.assertIn(f"HELD        {item} sweeps=2 merge PR 7?", out)
        self.assertIn("AWAY        off", out)
        self.assertFalse(self.away()["on"])
        # the user wrote: the count starts over, one more sweep is not enough
        self.pending(A, "tick")
        self.assertFalse(self.away()["on"])

    def test_owner_lists_only_still_open_asks(self):
        self.create("web", me=A)
        item = self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.tool("items.py", "done", "--notes", self.notes, item, me=A)
        self.assertNotIn("HELD", self.pending(A, "owner"))

    def test_away_from_an_ask_ends_when_no_ask_is_held(self):
        self.create("web", me=A)
        item = self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.tool("items.py", "done", "--notes", self.notes, item, me=A)  # answered in a worker's chat
        out = self.pending(A, "tick")
        self.assertNotIn("AWAY", out)
        self.assertFalse(self.away()["on"])

    def test_ask_of_an_archived_session_never_turns_away_on(self):
        self.create("web", me=A)
        self.ask(A, "mockup?", "--session", W1)
        self.write(json.dumps({"at": common.now_iso(), "sessions": [{"sessionId": W1, "isArchived": True}]}),
                   "state", "sessions.json")
        for _ in range(3):
            self.pending(A, "tick")
        self.assertFalse(self.away()["on"])

    def test_reset_asks_restarts_the_count_and_ends_an_away_an_ask_caused(self):
        self.create("web", me=A)
        self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.assertTrue(self.away()["on"])
        self.assertIn("AWAY        off", self.pending(A, "reset-asks"))
        self.assertEqual(self.away(), {"on": False, "asks": {}})
        self.pending(A, "tick")
        self.assertFalse(self.away()["on"])  # one sweep after the reset is not enough
        self.pending(A, "tick")
        self.assertTrue(self.away()["on"])

    def test_reset_asks_keeps_away_from_a_refused_start(self):
        self.create("web", me=A)
        self.pending(A, "add", "job", "/a.md")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.assertEqual(self.pending(A, "reset-asks").strip(), "none")
        self.assertTrue(self.away()["on"])

    def test_replacing_a_held_ask_keeps_away_on(self):
        self.create("web", me=A)
        first = self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.tool("items.py", "done", "--notes", self.notes, first, me=A)
        self.ask(A, "merge PR 8?")
        self.pending(A, "tick")
        self.assertTrue(self.away()["on"])  # no off-and-on flap while a new ask waits

    def test_corrupt_items_file_does_not_break_tick_or_owner(self):
        self.create("web", me=A)
        self.pending(A, "add", "job", "/a.md")
        self.write("{nope", "focus", "web-aaaa", "items.json")
        self.assertIn("WAIT", self.pending(A, "tick"))
        self.assertIn("AWAY        off", self.pending(A, "owner"))

    def test_pending_start_crossing_while_away_by_ask_keeps_away_after_the_ask_closes(self):
        self.create("web", me=A)
        item = self.ask(A, "merge PR 7?")
        self.pending(A, "tick")
        self.pending(A, "tick")
        self.assertTrue(self.away()["by_ask"])
        self.pending(A, "add", "job", "/a.md")
        self.pending(A, "tick")
        self.assertIn("AGENT", self.pending(A, "tick"))
        self.assertFalse(self.away()["by_ask"])
        self.tool("items.py", "done", "--notes", self.notes, item, me=A)
        self.pending(A, "tick")
        self.assertTrue(self.away()["on"])

    def test_away_from_a_pending_start_does_not_end_without_asks(self):
        self.create("web", me=A)
        self.pending(A, "add", "job", "/a.md")
        self.pending(A, "tick")
        self.assertIn("AGENT", self.pending(A, "tick"))
        self.assertIn("AWAY        on", self.pending(A, "tick"))
        self.assertTrue(self.away()["on"])

    def test_pending_start_only_behaves_as_before(self):
        self.create("web", me=A)
        self.pending(A, "add", "job", "/a.md")
        self.assertIn("WAIT        job checks=1", self.pending(A, "tick"))
        self.assertFalse(self.away()["on"])
        out = self.pending(A, "tick")
        self.assertIn("AGENT       job brief=/a.md", out)
        self.assertNotIn("HOLD", out)
        self.assertTrue(self.away()["on"])
        self.assertIn("SESSION     job", self.pending(A, "owner"))

    def test_asks_of_another_focus_do_not_count(self):
        self.create("web", me=A)
        self.create("ios", me=B)
        self.ask(B, "icon?")
        for _ in range(3):
            self.pending(A, "tick")
        self.assertFalse(self.away()["on"])

    def test_needs_a_focus(self):
        self.assertIn("NOT_ATTACHED", self.tool("pending-start.py", "--notes", self.notes, "list", ok=False))


if __name__ == "__main__":
    unittest.main()
