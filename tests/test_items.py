"""items.py: open items as data. Free-form open-items.md went stale (rows from days ago still "running")."""
import json
import unittest

from helpers import A, W1, W2, lines
import bridge_common as common  # noqa: E402 (helpers puts the skill on sys.path)
from test_hooks import HookCase, listed, row
from test_sweep import SweepCase


class ItemsTest(HookCase):
    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)

    def items(self, *args, ok=True):
        return self.tool("items.py", args[0], "--notes", self.notes, *args[1:], ok=ok)

    def rendered(self):
        return self.read("focus", self.fid, "open-items.md")

    def test_add_done_and_render(self):
        first = lines(self.items("add", "--kind", "ask", "--session", W1, "Pick the default?"), "ITEM")[0]
        second = lines(self.items("add", "--kind", "later", "--due", "2026-12-24", "Tag v1"), "ITEM")[0]
        self.assertEqual((first[1], second[1]), ("i1", "i2"))
        text = self.rendered()
        self.assertIn("## Waiting on the user", text)
        self.assertIn(f"Pick the default? | [{W1}](#{W1})", text)
        self.assertIn("| 2026-12-24 |", text)
        self.items("done", "i1")
        self.assertNotIn("Pick the default?", self.rendered())
        self.assertEqual([l[1] for l in lines(self.items("list"), "ITEM")], ["i2"])
        self.assertIn("no such item", self.items("done", "i9", ok=False))
        self.assertIn("--due", self.items("add", "--kind", "ask", "--due", "soon", "x", ok=False))

    def test_render_keeps_legacy_block_and_counts_it(self):
        legacy = "# Open items: web\n\n| Task | State |\n| --- | --- |\n| old row | running 04/12 |\n"
        self.write(legacy, "focus", self.fid, "open-items.md")
        self.items("add", "--kind", "wait", "Bot review on #7")
        self.assertEqual(self.read("focus", self.fid, "open-items.legacy.md"), legacy)
        text = self.rendered()
        self.assertIn("| old row | running 04/12 |", text)
        self.assertIn("Bot review on #7", text)
        self.items("render")
        self.assertEqual(self.read("focus", self.fid, "open-items.legacy.md"), legacy)  # not re-captured
        out = self.focus("list")
        self.assertIn("items=2", out)

    def test_worker_rows_come_from_the_focus_not_from_typing(self):
        self.items("render")
        self.focus("own", "--worker", W1, "--name", "one")
        self.hook("post-tool", listed(row(W1, branch="fix/one", prNumber=12)))
        self.assertIn("| [one](#%s) | fix/one | #12 |" % W1, self.rendered())
        self.hook("post-tool", listed(row(W1, isArchived=True)))
        self.assertNotIn("fix/one", self.rendered())


class ItemsSweepTest(SweepCase):
    def items(self, *args):
        return self.tool("items.py", args[0], "--notes", self.notes, *args[1:], me=A)

    def test_due_item_printed_once(self):
        self.config()
        self.items("add", "--kind", "later", "--due", "2020-01-01", "Recheck the store review")
        self.items("add", "--kind", "later", "--due", "2999-01-01", "Far away")
        self.assertEqual(self.actions(self.sweep(A)), [("DUE", "i1")])
        self.assertEqual(self.actions(self.sweep(A)), [])

    def test_item_of_archived_session_is_stale_once(self):
        self.config()
        self.items("add", "--kind", "ask", "--session", W2, "Answer the mockup question")
        common_rows = [{"sessionId": W2, "isArchived": True}]
        self.write(json.dumps({"at": common.now_iso(), "sessions": common_rows}), "state", "sessions.json")
        def stale():  # the open ask also reaches HOLD on its 2nd sweep (Away mode); this test is about STALE_ITEM
            return [a for a in self.actions(self.sweep(A)) if a[0] != "HOLD"]
        self.assertEqual(stale(), [("STALE_ITEM", "i1")])
        self.assertEqual(stale(), [])


if __name__ == "__main__":
    unittest.main()
