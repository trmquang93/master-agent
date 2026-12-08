import json
import os
import re
import subprocess
import sys
import unittest

from helpers import A, B, C, SKILL, ProjectCase, lines
import bridge_common as common

LEASE = ("state", "memory-lease.json")


class MemoryCase(ProjectCase):
    def two(self):
        return self.create("web", me=A), self.create("ios", me=B)

    def notes_text(self):
        return self.read("notes.md")

    def set_watching(self, fid, seconds_ago=0):
        rec = self.record(fid)
        rec["session"]["watch"] = (common.now() - common.datetime.timedelta(seconds=seconds_ago)).isoformat()
        self.write(json.dumps(rec), "focus", fid, "focus.json")

    def expire_lease(self):
        lease = self.data(*LEASE)
        lease["expires"] = (common.now() - common.datetime.timedelta(seconds=1)).isoformat()
        self.write(json.dumps(lease), *LEASE)


class AddTest(MemoryCase):
    def test_creates_notes_with_a_dated_tagged_entry(self):
        a = self.create("web")
        out = self.memory("add", "--kind", "decision", "ship on Friday")
        self.assertIn("ADDED", out)
        self.assertRegex(self.notes_text(),
                         r"## Log\n- \d{4}-\d\d-\d\d \d\d:\d\d \[%s\] decision: ship on Friday\n" % a)

    def test_keeps_existing_text_and_appends_at_the_end_of_the_log(self):
        self.create("web")
        before = "# Notes\n\n## Rules\nr1\n\n## Log\n- old\n\n## After\nkeep\n"
        self.write(before, "notes.md")
        self.memory("add", "--kind", "fact", "new fact")
        text = self.notes_text()
        entry = re.search(r"- \d{4}.*new fact\n", text).group(0)
        self.assertEqual(text, before.replace("- old\n", "- old\n" + entry))

    def test_adds_log_section_when_missing(self):
        self.create("web")
        self.write("# Notes\n\n### 2026-11-23 older entry", "notes.md")
        self.memory("add", "--kind", "fact", "x")
        self.assertRegex(self.notes_text(), r"^# Notes\n\n### 2026-11-23 older entry\n\n## Log\n- .*fact: x\n$")

    def test_entry_is_one_line(self):
        self.create("web")
        self.memory("add", "--kind", "rule", "first\n## not a heading\n\n| not | a table |")
        self.assertIn("rule: first ## not a heading | not | a table |\n", self.notes_text())

    def test_rejects_empty_text_and_unknown_kind(self):
        self.create("web")
        self.memory("add", "--kind", "fact", "  \n ", ok=False)
        self.memory("add", "--kind", "gossip", "x", ok=False)
        self.assertFalse(os.path.exists(self.path("notes.md")))

    def test_needs_an_attached_session(self):
        out = self.memory("add", "--kind", "fact", "x", ok=False)
        self.assertIn("NOT_ATTACHED", out)

    def test_memory_parallel_appends(self):
        self.two()
        self.write("filler line\n" * 200_000, "notes.md")  # a slow rewrite, so an unlocked race shows
        env = {"PATH": os.environ["PATH"]}
        procs = [subprocess.Popen(
            [sys.executable, "-I", os.path.join(SKILL, "memory.py"), "add", "--notes", self.notes,
             "--kind", "fact", f"entry-{i:02d}"],
            env={**env, "CLAUDE_CODE_HOST_SESSION_ID": A if i % 2 else B}, stdout=subprocess.DEVNULL)
            for i in range(16)]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * 16)
        self.assertEqual(sorted(re.findall(r"entry-\d\d", self.notes_text())),
                         [f"entry-{i:02d}" for i in range(16)])


class PushTest(MemoryCase):
    def test_pushes_to_other_focuses_only(self):
        a, b = self.two()
        c = self.create("released", me=C)
        rec = self.record(c)
        rec["session"] = None
        self.write(json.dumps(rec), "focus", c, "focus.json")
        self.memory("add", "--kind", "decision", "use blue", me=A)
        self.assertEqual(self.inbox(a), [])
        self.assertEqual(self.inbox(c), [])
        event, = self.inbox(b)
        self.assertEqual((event["type"], event["from"], event["kind"], event["text"]),
                         ("memory", a, "decision", "use blue"))
        self.assertTrue(event["ts"])

    def test_notify_only_for_sessions_not_watching(self):
        a, b = self.two()
        out = self.memory("add", "--kind", "fact", "x", me=A)
        self.assertEqual(lines(out, "NOTIFY"), [["NOTIFY", B, b, "app=Claude"]])
        message, = lines(out, "MESSAGE")
        self.assertIn(a, message[1])
        self.assertIn("not approval", message[1])
        self.assertIn("fact: x", message[1])
        self.set_watching(b)
        out = self.memory("add", "--kind", "fact", "y", me=A)
        self.assertEqual(lines(out, "NOTIFY") + lines(out, "MESSAGE"), [])
        self.assertEqual(len(self.inbox(b)), 2)

    def test_stale_watch_counts_as_not_watching(self):
        a, b = self.two()
        self.set_watching(b, seconds_ago=120)
        self.assertEqual(len(lines(self.memory("add", "--kind", "fact", "x", me=A), "NOTIFY")), 1)

    def test_other_app_gets_inbox_but_no_message(self):
        a = self.create("web", me=A)
        b = self.create("ios", me=B, app="Claude-2")
        out = self.memory("add", "--kind", "fact", "x", me=A)
        self.assertEqual(lines(out, "NOTIFY"), [])
        self.assertEqual(lines(out, "UNREACHABLE"), [["UNREACHABLE", b, "app=Claude-2"]])
        self.assertEqual(len(self.inbox(b)), 1)


class LockTest(MemoryCase):
    def test_add_while_another_edits_is_queued_pushed_and_flushed_on_unlock(self):
        a, b = self.two()
        self.write("# Notes\n", "notes.md")
        self.assertIn("LOCKED", self.memory("lock", me=A))
        out = self.memory("add", "--kind", "fact", "while locked", me=B)
        self.assertIn("QUEUED", out)
        self.assertEqual(self.notes_text(), "# Notes\n")
        self.assertEqual(len(self.inbox(a)), 1)
        self.write("# Notes rewritten\n", "notes.md")
        self.memory("unlock", "--changed", "rewrote the rules", me=A)
        self.assertRegex(self.notes_text(), r"^# Notes rewritten\n\n## Log\n- .*while locked\n$")
        self.assertFalse(os.path.exists(self.path(*LEASE)))

    def test_holder_adds_directly(self):
        self.two()
        self.memory("lock", me=A)
        self.assertIn("ADDED", self.memory("add", "--kind", "fact", "mine", me=A))

    def test_lock_held_by_another_is_refused_and_own_lock_renews(self):
        a, b = self.two()
        self.memory("lock", me=A)
        out = self.memory("lock", me=B, ok=False)
        self.assertIn(a, out)
        first = self.data(*LEASE)["expires"]
        self.memory("lock", me=A)
        self.assertGreaterEqual(self.data(*LEASE)["expires"], first)
        self.memory("unlock", me=B, ok=False)
        self.assertTrue(os.path.exists(self.path(*LEASE)))

    def test_expired_lock_can_be_taken_and_queue_is_flushed(self):
        a, b = self.two()
        self.memory("lock", me=A)
        self.memory("add", "--kind", "fact", "queued one", me=B)
        self.expire_lease()
        self.memory("lock", me=B)
        self.assertIn("queued one", self.notes_text())
        out = self.memory("unlock", me=A, ok=False)
        self.assertIn(b, out)

    def test_add_after_expiry_writes_queued_entries_first(self):
        self.two()
        self.memory("lock", me=A)
        self.memory("add", "--kind", "fact", "first", me=B)
        self.expire_lease()
        self.memory("add", "--kind", "fact", "second", me=B)
        self.assertRegex(self.notes_text(), r"(?s)first.*second")
        self.assertEqual(self.notes_text().count("first"), 1)

    def test_unlock_pushes_when_notes_were_edited(self):
        a, b = self.two()
        self.write("v1\n", "notes.md")
        self.memory("lock", me=A)
        self.write("v2\n", "notes.md")
        out = self.memory("unlock", me=A)
        self.assertEqual(len(lines(out, "NOTIFY")), 1)
        self.assertIn("notes.md was edited", self.inbox(b)[-1]["text"])

    def test_unlock_without_edit_pushes_nothing(self):
        a, b = self.two()
        self.write("v1\n", "notes.md")
        self.memory("lock", me=A)
        self.assertEqual(lines(self.memory("unlock", me=A), "NOTIFY"), [])
        self.assertEqual(self.inbox(b), [])

    def test_unlock_without_a_lock_is_an_error(self):
        self.two()
        self.memory("unlock", me=A, ok=False)



class RotateTest(MemoryCase):
    """notes.md grew to 464 lines: "keep it under ~150" was a prompt rule nobody ran."""

    def setUp(self):
        super().setUp()
        self.fid = self.create("web", me=A)
        self.top = "# Notes\n\n## Rules\n" + "".join(f"rule {i}\n" for i in range(100)) + "\n"
        log = "".join(f"- 2026-11-{1 + i // 10:02d} 10:{i % 60:02d} [main] fact: entry {i}\n" for i in range(60))
        self.write(self.top + "## Log\n" + log + "  continued line of entry 59\n", "notes.md")

    def test_log_rotates_beyond_30_entries_and_keeps_the_rest_byte_for_byte(self):
        out = self.memory("add", "--kind", "fact", "newest")
        self.assertIn("ROTATED", out)
        text = self.notes_text()
        self.assertTrue(text.startswith(self.top + "## Log\n"))
        entries = [l for l in text.splitlines() if l.startswith("- ")]
        self.assertEqual(len(entries), 30)
        self.assertTrue(entries[-1].endswith("newest"))
        self.assertIn("entry 59\n  continued line of entry 59\n", text)
        moved = self.read("archive", "notes-log-2026-11.md")
        self.assertIn("entry 0\n", moved)
        self.assertEqual(moved.count("\n- "), 31)  # 61 entries, the newest 30 stay

    def test_rotation_never_moves_a_rule_out_of_notes(self):
        log = "- 2026-10-01 09:00 [main] rule: prices wait for the user\n  second line\n" + self.read("notes.md").split("## Log\n")[1]
        self.write(self.top + "## Log\n" + log, "notes.md")
        self.assertIn("ROTATED", self.memory("add", "--kind", "fact", "newest"))
        text = self.notes_text()
        self.assertIn("rule: prices wait for the user\n  second line\n", text)
        self.assertNotIn("prices wait", self.read("archive", "notes-log-2026-11.md"))
        self.assertFalse(os.path.exists(self.path("archive", "notes-log-2026-10.md")))

    def test_no_rotation_while_a_hand_edit_holds_the_lock(self):
        self.memory("lock")
        out = self.memory("add", "--kind", "fact", "during the edit")
        self.assertNotIn("ROTATED", out)
        self.assertFalse(os.path.exists(self.path("archive", "notes-log-2026-11.md")))

    def test_short_notes_are_not_rotated(self):
        self.write("## Log\n" + "".join(f"- 2026-11-01 10:00 [m] fact: e{i}\n" for i in range(40)), "notes.md")
        self.assertNotIn("ROTATED", self.memory("add", "--kind", "fact", "x"))


if __name__ == "__main__":
    unittest.main()
