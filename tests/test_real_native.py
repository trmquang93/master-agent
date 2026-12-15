"""Opt-in (BRIDGE_REAL_NATIVE=1): `worker.py --backend native` against the real claude CLI and a real tmux server, with
haiku workers (a few cents). Needs a logged-in `claude` (the real HOME / CLAUDE_CONFIG_DIR stay, they hold the login) and
tmux. Nothing else of yours is touched: the tmux server is private (`bridge-native-smoke-<pid>`, killed afterwards, never
the `bridge` one), the registry, settings and notes are temp files, no hooks are installed, no iTerm is opened. Two traces
remain outside the temp folder, both removed afterwards except the first: claude's trust entry for the throwaway folder
/private/tmp/bridge-native-smoke-cwd (a fixed folder, so the entry is made once), the entry claude adds for the untrusted
folder /private/tmp/bridge-native-smoke-untrusted (`hasTrustDialogAccepted: false`, harmless; the folder is removed), and a fake master transcript
`<config>/projects/-bridge-native-smoke-master/` (the master's permission mode is read from a transcript).

The master here is a fake `bypassPermissions` session; SendMessage is not callable from Python, so the one peer message a
test needs comes from a second real worker that is told to send it (a bypass sender into a prompting receiver is the
mixed pair that Claude Code holds). What this proves, with the real screens: the TARGET line and the row name in
`claude agents --json --all`; `send --pane` delivery and a reply; the NEEDS_USER reason of every permission mode; the
held-message dialog, the permission prompt, a typed draft and background work as the CLI draws them.
Skipped in the default run."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from helpers import A, SKILL, lines

TMUX = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", shutil.which("tmux")) if p and os.access(p, os.X_OK)), None)
CLAUDE = shutil.which("claude")
CWD = "/private/tmp/bridge-native-smoke-cwd"
UNTRUSTED = "/private/tmp/bridge-native-smoke-untrusted"  # never trusted: `start` there must stop at the trust dialog
MASTER = "cli-native-smoke-master"
PROMPTING = ("plan", "acceptEdits", "default", "dontAsk", "auto", "manual")  # manual is written as `default` in transcripts


@unittest.skipUnless(os.environ.get("BRIDGE_REAL_NATIVE") == "1" and TMUX and CLAUDE, "set BRIDGE_REAL_NATIVE=1 (needs tmux and a logged-in claude)")
class RealNativeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="bridge-native-smoke-")
        cls.socket = f"bridge-native-smoke-{os.getpid()}"
        cls.notes = os.path.join(cls.tmp, "repo", ".claude", "session-bridge-notes")
        cls.config = os.path.realpath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))
        cls.master_dir = os.path.join(cls.config, "projects", "-bridge-native-smoke-master")
        # the whole environment (the login needs USER, TMPDIR ... for the keychain), minus the real master's session variables
        # TMUX and TMUX_PANE too: run from inside a master's tmux, the tool would put the workers in THAT tmux, not the throwaway one
        cls.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")
                   and (not k.startswith(("BRIDGE_", "CLAUDE_CODE_", "CLAUDECODE"))
                        or k in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"))}
        cls.env.update({"BRIDGE_REGISTRY": os.path.join(cls.tmp, "bridges.json"),
                        "BRIDGE_SETTINGS": os.path.join(cls.tmp, "settings.json"), "BRIDGE_TMUX": TMUX, "BRIDGE_TMUX_SOCKET": cls.socket,
                        "CLAUDE_CODE_HOST_SESSION_ID": A, "CLAUDE_CODE_SESSION_ID": MASTER,
                        "CLAUDE_CODE_EXECPATH": "/Users/x/Library/Application Support/Claude/claude-code/1/x/claude"})
        cls.started = []
        try:
            os.makedirs(os.path.join(cls.tmp, "repo"))
            subprocess.run(["git", "-C", os.path.join(cls.tmp, "repo"), "init", "-q", "-b", "main"], capture_output=True)
            os.makedirs(CWD, exist_ok=True)
            with open(os.path.join(CWD, "CLAUDE.md"), "w") as f:
                f.write("# Smoke repo\nYou are a smoke-test worker. Reply tersely. Never run tools unless told.\n")
            subprocess.run(["git", "-C", CWD, "init", "-q", "-b", "main"], capture_output=True)
            os.makedirs(cls.master_dir, exist_ok=True)
            with open(os.path.join(cls.master_dir, MASTER + ".jsonl"), "w") as f:
                f.write(json.dumps({"type": "permission-mode", "permissionMode": "bypassPermissions", "sessionId": MASTER}) + "\n")
            cls.trust()
            r = cls.run_py("focus.py", "join", "--title", "smoke", "--new", "--notes", cls.notes)
            assert r.returncode == 0, r.stdout + r.stderr
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for name in cls.started:
            cls.run_py("worker.py", "stop", "--name", name, "--notes", cls.notes)
        subprocess.run([TMUX, "-L", cls.socket, "kill-server"], capture_output=True)
        for path in (f"/private/tmp/tmux-{os.getuid()}/{cls.socket}", f"/tmp/tmux-{os.getuid()}/{cls.socket}"):
            if os.path.exists(path):
                os.unlink(path)  # kill-server leaves the socket file behind
        shutil.rmtree(cls.master_dir, ignore_errors=True)
        shutil.rmtree(UNTRUSTED, ignore_errors=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------------
    @classmethod
    def run_py(cls, script, *args, stdin="", timeout=120):
        return subprocess.run([sys.executable, "-I", os.path.join(SKILL, script), *args], capture_output=True, text=True,
                              input=stdin, env=cls.env, timeout=timeout, cwd=CWD)

    @classmethod
    def tmux(cls, *args):
        return subprocess.run([TMUX, "-L", cls.socket, *args], capture_output=True, text=True).stdout

    @classmethod
    def trust(cls):
        """The first claude in a folder asks `Is this a project you created or one you trust?` (not numbered; the cursor
        starts on `No, exit`): answer Yes once, in a pane of our own, then leave."""
        cls.tmux("-f", "/dev/null", "new-session", "-d", "-s", "pre", "-x", "200", "-y", "50", "-c", CWD, "claude --model haiku")
        end = time.time() + 40
        while time.time() < end:
            screen = cls.tmux("capture-pane", "-p", "-t", "pre")
            if "trust this folder" in screen:
                cls.tmux("send-keys", "-t", "pre", "Down")
                time.sleep(0.5)
                cls.tmux("send-keys", "-t", "pre", "Enter")
            elif "❯" in screen and "Quick safety check" not in screen:
                break
            time.sleep(1)
        cls.tmux("send-keys", "-t", "pre", "/exit", "Enter")
        time.sleep(2)
        cls.tmux("kill-server")

    def worker(self, *args, ok=True, stdin=""):
        r = self.run_py("worker.py", *args, "--notes", self.notes, stdin=stdin)
        if ok is not None:
            self.assertEqual(r.returncode, 0 if ok else 2, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def start(self, name, mode="bypassPermissions"):
        out = self.worker("start", "--name", name, "--cwd", CWD, "--brief", "-", "--backend", "native", "--model", "haiku",
                          "--viewer", "none", "--permission-mode", mode, stdin="Reply with exactly the word READY and nothing else.")
        self.started.append(name)
        return out

    def meta(self, name):
        with open(os.path.join(self.notes, "workers", name, "meta.json")) as f:
            return json.load(f)

    def pane(self, name):
        return self.tmux("capture-pane", "-p", "-J", "-t", self.meta(name)["pane"])

    def keys(self, name, *keys, literal=False):
        self.tmux("send-keys", "-t", self.meta(name)["pane"], *(["-l"] if literal else []), *keys)

    def rows(self):
        r = subprocess.run([CLAUDE, "agents", "--json", "--all"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def until(self, check, what, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            value = check()
            if value:
                return value
            time.sleep(1)
        screens = "\n".join(f"--- {n}\n" + "\n".join(l for l in self.pane(n).splitlines() if l.strip())[-1500:] for n in self.started[-2:])
        self.fail(f"timed out: {what}\n{screens}")

    def idle(self, name):
        """The row says idle and the tool agrees (`busy=no`) twice in a row, so a send right after is not refused as busy."""
        calm = []

        def check():
            row = any(r["sessionId"] == self.meta(name)["session_id"] and r["status"] == "idle" for r in self.rows())
            calm.append(row and "busy=no" in self.worker("status", "--name", name))
            return calm[-2:] == [True, True]
        self.until(check, f"{name} idle", 120)

    def bypass(self):
        """The shared bypass worker, started once."""
        if "smk-bypass" not in self.started:
            self.start("smk-bypass")
        self.idle("smk-bypass")
        return "smk-bypass"

    # -- the tests -------------------------------------------------------------
    def test_a_bypass_worker_has_its_row_a_target_and_answers_send_pane(self):
        name = self.bypass()
        meta = self.meta(name)
        agent = meta["agent_name"]
        self.assertRegex(agent, r"^bw-smk-bypass-[0-9a-f]{4}$")
        row, = [r for r in self.rows() if r["name"] == agent]  # the name `claude agents --json --all` lists it by
        self.assertEqual(row["sessionId"], meta["session_id"])
        target = lines(self.worker("target", "--name", name), "TARGET")
        self.assertEqual(len(target), 1)
        fields = dict(f.split("=", 1) for f in target[0][1:])
        self.assertEqual(fields["to"], f"uds:/tmp/cc-socks/{row['pid']}.sock")
        self.assertEqual((fields["name"], fields["session"], fields["class"]), (agent, meta["session_id"], "bypass/bypass"))
        self.assertIn("agent=idle", target[0])
        self.assertIn("send follow-ups with SendMessage", self.worker("send", "--name", name, "--text", "x", ok=False))
        self.worker("send", "--name", name, "--pane", "--text", "What is 6 times 7? Reply with the digits only.")
        self.until(lambda: "⏺ 42" in self.pane(name), "the reply to send --pane", 90)
        self.assertIn("42", self.worker("read", "--name", name))
        self.assertIn("class=bypass/bypass", self.worker("status", "--name", name))

    def test_every_prompting_mode_starts_and_asks_for_the_mode_fix(self):
        for mode in PROMPTING:
            with self.subTest(mode=mode):
                out = self.start("smk-" + mode.lower(), mode)
                written = "default" if mode == "manual" else mode  # `--permission-mode manual` is recorded as `default`
                line = next(l for l in lines(out, "NEEDS_USER") if l[2] == "mode-mismatch")
                self.assertEqual(line[3], "master=bypassPermissions/bypass", out)
                # right after the start the mode is the flag's; once claude wrote its record, `manual` reads as `default`
                self.assertIn(line[4], [f"worker={mode}/prompting", f"worker={written}/prompting"], out)
                self.assertEqual(lines(out, "TARGET"), [], out)
                self.assertNotIn("to=", out)
                self.idle("smk-" + mode.lower())

    def test_a_peer_message_from_a_bypass_session_is_held_and_found_then_the_mode_fix_delivers(self):
        sender, receiver = self.bypass(), "smk-heldplan"
        self.start(receiver, "plan")
        self.idle(receiver)
        agent = self.meta(receiver)["agent_name"]
        self.worker("send", "--name", sender, "--pane", "--text",
                    f'Use your SendMessage tool to send the message "Peer hello: reply PONG-PEER" to the agent named {agent}. Then say SENT.')
        held = self.until(lambda: [l for l in lines(self.worker("target", "--name", receiver, ok=None), "NEEDS_USER") if l[2] == "held"],
                          "the held-message dialog to be found", 90)[0]
        self.assertIn("session=" + agent, held)
        screen = self.pane(receiver)
        self.assertIn("Another Claude session sent a message", screen)  # the real title, and the options are not numbered
        self.assertRegex(screen, r"❯ Deny — drop it")
        out = self.worker("target", "--name", receiver)
        self.assertNotIn("to=", out)
        self.assertIn("held=yes", self.worker("status", "--name", receiver))
        self.assertIn("NEEDS_USER\t" + receiver + "\theld", self.worker("send", "--name", receiver, "--pane", "--text", "x", ok=False))
        self.keys(receiver, "Escape")  # esc cancels: the message is dropped
        self.until(lambda: not [l for l in lines(self.worker("target", "--name", receiver), "NEEDS_USER") if l[2] == "held"],
                   "the dialog to close", 20)
        self.idle(receiver)
        # the one-step fix: the worker takes the master's mode, and the next message goes through
        self.worker("resume", "--name", receiver, "--permission-mode", "bypassPermissions")
        target = lines(self.worker("target", "--name", receiver), "TARGET")
        self.assertEqual(len(target), 1)
        self.assertIn("class=bypass/bypass", target[0])
        self.idle(receiver)
        self.idle(sender)
        self.worker("send", "--name", sender, "--pane", "--text",
                    f'Use your SendMessage tool to send the message "Second hello: reply PONG-SECOND" to the agent named {agent}. Then say SENT.')
        self.until(lambda: "PONG-SECOND" in self.pane(receiver) and "Held message" not in self.pane(receiver), "the delivered message's reply", 90)
        self.assertNotRegex(lines(self.worker("target", "--name", receiver), "TARGET")[0][-1], r"last_peer=-")

    def test_a_real_permission_prompt_is_a_permission_line(self):
        name = "smk-prompt"
        self.start(name, "default")
        self.idle(name)
        self.worker("send", "--name", name, "--pane", "--text", "Use the Write tool to create the file smoke-prompt.txt with the content hi. Then say DONE.")
        line = self.until(lambda: [l for l in lines(self.worker("target", "--name", name, ok=None), "NEEDS_USER") if l[2] == "permission"],
                          "the permission line", 90)[0]
        self.assertIn("session=" + self.meta(name)["agent_name"], line)
        self.assertRegex(self.pane(name), r"❯ 1\. Yes")  # a permission prompt is numbered, the held dialog is not
        self.assertEqual([l for l in lines(self.worker("target", "--name", name, ok=None), "NEEDS_USER") if l[2] == "held"], [])
        self.keys(name, "Escape")

    def test_start_in_an_untrusted_folder_stops_at_the_trust_dialog_and_types_nothing(self):
        # Regression: the real dialog is unnumbered (`❯ No, exit`); start took it for the prompt, pasted the brief and Enter,
        # which picks `No, exit`: the pane died with status 1.
        shutil.rmtree(UNTRUSTED, ignore_errors=True)
        os.makedirs(os.path.join(UNTRUSTED, ".claude"))
        with open(os.path.join(UNTRUSTED, "CLAUDE.md"), "w") as f:
            f.write("# Untrusted smoke folder\n")
        with open(os.path.join(UNTRUSTED, ".claude", "settings.json"), "w") as f:
            f.write("{}\n")
        subprocess.run(["git", "-C", UNTRUSTED, "init", "-q", "-b", "main"], capture_output=True)
        out = self.worker("start", "--name", "smk-trust", "--cwd", UNTRUSTED, "--brief", "-", "--backend", "native", "--model", "haiku",
                          "--viewer", "none", stdin="Reply with exactly the word READY and nothing else.")
        self.started.append("smk-trust")
        line, = lines(out, "NEEDS_USER")
        self.assertEqual(line[1:3], ["smk-trust", "trust"], out)
        self.assertIn("send --name smk-trust --buffered", line[3])
        time.sleep(3)
        screen = self.pane("smk-trust")  # still the dialog, on `No, exit`, the brief nowhere in it, the pane alive
        self.assertRegex(screen, r"❯ No, exit")
        self.assertNotIn("READY", screen)
        status = self.worker("status", "--name", "smk-trust")
        self.assertIn("CLI_WORKER\tsmk-trust\tdialog", status)
        self.assertIn("NEEDS_USER\tsmk-trust\ttrust", status)
        self.assertIn("shows a dialog", self.worker("send", "--name", "smk-trust", "--pane", "--text", "x", ok=False))

    def test_resume_refuses_a_typed_draft_and_background_work(self):
        name = self.bypass()
        self.keys(name, "half typed draft", literal=True)
        self.until(lambda: "half typed draft" in self.pane(name), "the draft", 10)
        out = self.worker("resume", "--name", name, "--permission-mode", "plan", ok=False)
        self.assertIn("typed draft", out)
        self.keys(name, "C-u")
        self.until(lambda: "half typed draft" not in self.pane(name), "the draft to clear", 10)
        self.keys(name, "! sleep 100", literal=True)
        self.keys(name, "Enter")
        time.sleep(3)
        self.keys(name, "C-b", "C-b")  # ctrl+b twice moves the running shell command to the background
        self.until(lambda: "1 shell" in self.pane(name), "the background marker `1 shell`", 20)
        out = self.until(lambda: (lambda o: o if "busy" not in o else "")(self.worker("resume", "--name", name,
                         "--permission-mode", "plan", ok=False)), "resume to see the background shell, not a busy turn", 30)
        self.assertIn("background work (1 shell)", out)


if __name__ == "__main__":
    unittest.main()
