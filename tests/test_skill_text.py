"""SKILL.md is what the master follows: every command in it must exist and run as written."""
import ast
import os
import re
import shlex
import sys
import unittest

from helpers import A, B, SKILL, W1, ProjectCase

SCRIPTS = ("bridge.py", "focus.py", "memory.py", "items.py", "bridge-inbox.py", "sweep.py", "reports.py",
           "pending-start.py", "plan.py", "worker.py", "termweb.py")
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
                  "brief": "/tmp/brief.md", "link": "https://claude.ai/artifact/Ci3yFZd55tUkaCPq4svVUj", "file": "-", "a few words of the task": "web", "topic": "words", "repo": self.repo}

        def value(match):
            self.assertIn(match.group(1), values, f"unknown placeholder in: {command}")
            return shlex.quote(values[match.group(1)])

        command = command.replace("ask|wait|later", "ask").replace(' [--session <sid>] [--due "YYYY-MM-DD HH:MM"]', "")
        command = command.replace("(or `fact`, `rule`)", "")
        return shlex.split(re.sub(r"<([A-Za-z ]+)>", value, command))

    def kill_workers(self):
        root = self.path("workers")
        for name in os.listdir(root) if os.path.isdir(root) else []:
            try:
                os.killpg(self.data("workers", name, "meta.json")["pid"], 9)
            except (OSError, KeyError):
                pass

    def test_every_command_is_accepted_by_its_script(self):
        self.git_init()
        self.create("web", me=A)
        self.addCleanup(self.kill_workers)
        other = self.create("ios", me=B)
        self.assertGreater(len(commands()), 12)
        for command in commands():
            with self.subTest(command=command):
                script, *args = self.argv(command, other)
                if args[:1] == ["watch"]:
                    args.append("--once")
                if args[:1] == ["wait"]:
                    args += ["--timeout", "2"]  # the first wait took the worker's result: a second one only has to be accepted
                if args[:2] == ["hooks", "install"]:
                    continue  # covered by test_hooks, needs a settings file
                fake = {"BRIDGE_CLAUDE": f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_claude.py'))}"}
                r = self.run_script(script, args, me=A, stdin="[]", cwd=self.repo, extra_env=fake)  # notes from the cwd
                self.assertNotRegex(r.stderr, r"(?i)usage:|Traceback")

    def test_the_whole_flow_is_covered(self):
        found = " | ".join(commands())
        for needed in ("bridge.py start", "bridge.py stop", "bridge.py doctor",
                       "bridge.py hooks install", "focus.py own", "focus.py move", "focus.py claim",
                       "memory.py add", "memory.py lock", "memory.py unlock", "items.py add", "items.py done",
                       "bridge-inbox.py watch", "pending-start.py owner", "pending-start.py add",
                       "pending-start.py agent-start", "pending-start.py agent-done", "pending-start.py done",
                       "worker.py start", "worker.py run", "worker.py ask", "worker.py wait", "worker.py send", "worker.py attach", "worker.py read", "worker.py target",
                       "plan.py approve", "plan.py attach", "plan.py drop", "plan.py list"):
            self.assertIn(needed, found)

    def test_short_enough_to_follow(self):
        # The old 327-line text was skimmed: rules the hooks and scripts now enforce stay out of it.
        self.assertLessEqual(TEXT.count("\n"), 100)

    def test_the_native_line_says_target_first_and_nothing_is_cut_from_the_flow(self):
        line = next(l for l in TEXT.splitlines() if l.lstrip().startswith("- Native"))
        self.assertIn('`worker.py target --name "<name>"`', line)
        for needed in ("`SendMessage`", "`to=`", "NEEDS_USER", "`send --pane`", "never approval", "agent=busy"):
            self.assertIn(needed, line)
        self.assertIn("`Agent`: short read-only jobs only", TEXT)  # the cut bullet's point survives in the lead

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


# Shipped text names no machine, user, project, harness or app: the planning worker chooses where its plan goes.
SPECIFIC = re.compile(r"Application Support|side-session-notes|/Users/|/Volumes/|\.claude/plans|quangtran|unitvn|pivo|"
                      r"tour28|ma-plan", re.I)
SCRATCH = "scratch_dirs"  # the hook's allow-list of an app's scratch folders: out of scope (left as it is)


def files(*names):
    for name in names:
        path = os.path.join(SKILL, name)
        if os.path.isdir(path):
            for entry in sorted(os.listdir(path)):
                yield os.path.join(name, entry)
        else:
            yield name


def strings(path):
    """Docstrings and string constants of a script, minus the scratch-folder allow-list."""
    with open(os.path.join(SKILL, path), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    skip = {id(n) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == SCRATCH for n in ast.walk(f)}
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in skip]


class GeneralTextTest(unittest.TestCase):
    def test_no_specific_text_in_shipped_files(self):
        for path in files("SKILL.md", "README.md"):
            with open(os.path.join(SKILL, path), encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    self.assertIsNone(SPECIFIC.search(line), f"{path}:{number}: {line.strip()}")

    def test_no_specific_text_in_script_docstrings_and_hints(self):
        # bridge_common also holds the code that recognizes the host app: only its DO hints are text to read
        for path in ("plan.py", "bridge-hook.py"):
            for text in strings(path):
                for line in text.splitlines():
                    self.assertIsNone(SPECIFIC.search(line), f"{path}: {line.strip()}")

    def test_no_specific_text_in_do_hints(self):
        import bridge_common
        for tag, hint in bridge_common.DO.items():
            self.assertIsNone(SPECIFIC.search(hint), f"{tag}: {hint}")

    def test_scan_catches_what_it_should(self):
        for bad in ("~/Library/Application Support/x", "side-session-notes", "/Users/me/plan.md", "tour28-plan"):
            self.assertIsNotNone(SPECIFIC.search(bad), bad)


if __name__ == "__main__":
    unittest.main()
