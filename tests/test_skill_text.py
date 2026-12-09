"""SKILL.md is what the master follows: every command in it must exist and run as written."""
import os
import re
import shlex
import unittest

from helpers import A, B, SKILL, W1, ProjectCase

SCRIPTS = ("bridge.py", "focus.py", "memory.py", "items.py", "bridge-inbox.py", "sweep.py", "reports.py",
           "pending-start.py", "plan.py")
SPAN = re.compile(r"`(?:python3 -I \S*/)?((?:%s) [^`]*)`" % "|".join(map(re.escape, SCRIPTS)))

with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as handle:
    TEXT = handle.read()


def commands():
    # The cron prompt quotes its commands with backticks too, so this finds them as well.
    return sorted(set(SPAN.findall(TEXT)))


class SkillTextTest(ProjectCase):
    def argv(self, command, other):
        values = {"N": self.notes, "id": other, "sid": W1, "name": "job", "title": "t", "path": "apps/web",
                  "branch": "feat/x", "worktree": self.repo, "n": "7", "text": "words", "kind": "fact",
                  "brief": "/tmp/brief.md", "file": "-", "a few words of the task": "web", "topic": "words"}

        def value(match):
            self.assertIn(match.group(1), values, f"unknown placeholder in: {command}")
            return shlex.quote(values[match.group(1)])

        command = command.replace("ask|wait|later", "ask").replace(' [--session <sid>] [--due "YYYY-MM-DD HH:MM"]', "")
        command = command.replace("(or `fact`, `rule`)", "")
        return shlex.split(re.sub(r"<([A-Za-z ]+)>", value, command))

    def test_every_command_is_accepted_by_its_script(self):
        self.git_init()
        self.create("web", me=A)
        other = self.create("ios", me=B)
        self.assertGreater(len(commands()), 12)
        for command in commands():
            with self.subTest(command=command):
                script, *args = self.argv(command, other)
                if args[:1] == ["watch"]:
                    args.append("--once")
                if args[:2] == ["hooks", "install"]:
                    continue  # covered by test_hooks, needs a settings file
                r = self.run_script(script, args, me=A, stdin="[]", cwd=self.repo)  # notes from the cwd
                self.assertNotRegex(r.stderr, r"(?i)usage:|Traceback")

    def test_the_whole_flow_is_covered(self):
        found = " | ".join(commands())
        for needed in ("bridge.py start", "bridge.py stop", "bridge.py doctor", "bridge.py footer",
                       "bridge.py hooks install", "focus.py own", "focus.py move", "focus.py claim",
                       "memory.py add", "memory.py lock", "memory.py unlock", "items.py add", "items.py done",
                       "bridge-inbox.py watch", "pending-start.py owner", "pending-start.py add",
                       "pending-start.py agent-start", "pending-start.py agent-done", "pending-start.py done",
                       "plan.py approve", "plan.py drop", "plan.py list"):
            self.assertIn(needed, found)

    def test_short_enough_to_follow(self):
        # The old 327-line text was skimmed: rules the hooks and scripts now enforce stay out of it.
        self.assertLessEqual(TEXT.count("\n"), 100)

    def test_no_relative_notes_path(self):
        for command in commands():
            self.assertNotRegex(command, r"--notes (?!<N>)")

    def test_nothing_from_the_single_bridge_setup_is_left(self):
        for old in ("--nonce", "register --repo", "{linked:true}", "BRIDGE_NOTES", "linked: true"):
            self.assertNotIn(old, TEXT)
        self.assertNotRegex(TEXT.lower(), r"pivo|unitvn|gitbook|cd-ctl")

    def test_front_matter_keeps_the_name(self):
        self.assertRegex(TEXT, r"\A---\nname: master-agent\ndescription: [^\n]+\n---\n")
        description = TEXT.split("\ndescription: ", 1)[1].split("\n", 1)[0]
        self.assertNotIn(": ", description)  # unquoted YAML: a second colon breaks the front matter
        self.assertLessEqual(len(description), 1024)


if __name__ == "__main__":
    unittest.main()
