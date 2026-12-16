"""worker.py with the tmux backend, on fake tmux and fake osascript: what is passed to tmux, when, and what the
master gets back. Nothing here starts a real tmux server, claude or iTerm."""
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import A, B, SKILL, ProjectCase, lines

import bridge_common  # noqa: E402 (helpers puts the skill folder on sys.path)

PY = shlex.quote(sys.executable)
FAKE_TMUX = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_tmux.py'))}"
FAKE_OSA = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_osascript.py'))}"
FAKE_PS = f"{PY} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_ps.py'))}"
BUSY = "✻ Working… (3s · esc to interrupt)\n"
IDLE = "done\n❯ "
TRUST = "Is this a project you created or one you trust?\n❯ 1. Yes, I trust this folder\n  2. No, exit"  # the numbered form (older CLI)
# The folder-trust dialog as claude 2.1.347 draws it (captured from a real pane, 200 columns): unnumbered, the cursor
# starts on `No, exit`, so an Enter typed into it ends the pane with status 1.
TRUST_REAL = "────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────\n Accessing workspace:\n\n /private/tmp/bridge-trust-probe2\n\n Quick safety check: Is this a project you created or one you trust? (Like your own code, a well-known open source project, or work from your team). If not, take a moment to review what's in this\n folder first.\n\n Claude Code'll be able to read, edit, and execute files here.\n\n Trusting this folder loads .claude/settings.json.\n Files here can run code and change settings without asking. Security guide\n\n ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm · esc to cancel"


def columns_of(panes, window):
    """The worker panes of a tmux window as columns, left to right, each top to bottom."""
    cols = {}
    for p in panes:
        if p["window"] == window and p["opts"].get("@worker"):
            cols.setdefault(p["left"], []).append(p)
    return [sorted(c, key=lambda p: p["top"]) for _, c in sorted(cols.items())]


class TmuxCase(ProjectCase):
    def fake(self, *argv):
        """Run a tmux command on the fake as the user would (a pane closed by hand, ...)."""
        subprocess.run([sys.executable, "-I", os.path.join(SKILL, "tests", "fake_tmux.py"), *argv], check=True,
                       env={**os.environ, "FAKE_TMUX_STATE": self.state_file})

    def assert_grid(self, shape, window=None, height=50, board=None):
        """The worker panes of `window` are columns of `shape` panes, every column the same width, the panes of a column
        the same height, each column as tall as the window, and no worker is in any other window. A grid that does not
        fill (a last column with fewer workers than the others) has the status board in the empty cells, below the
        workers of that column, and then every worker pane has the same size (`board`: False = the board is off, that
        column's workers are taller)."""
        panes = self.state()["panes"]
        window = window or next(p["window"] for p in panes if p["opts"].get("@worker"))
        cols = columns_of(panes, window)
        boards = [p for p in panes if p["window"] == window and p["opts"].get("@bridge_board")]
        spare = len(shape) > 1 and shape[-1] < max(shape)
        self.assertEqual(len(boards), 1 if (spare if board is None else board and spare) else 0, boards)
        self.assertEqual([len(c) for c in cols], shape, [(p["id"], p["left"], p["top"], p["width"], p["height"]) for c in cols for p in c])
        widths = [c[0]["width"] for c in cols]
        self.assertLessEqual(max(widths) - min(widths), 1, widths)
        for c in cols:
            heights = [p["height"] for p in c]
            below = [b for b in boards if b["left"] == c[0]["left"]]
            self.assertEqual({p["width"] for p in c + below}, {c[0]["width"]})
            self.assertLessEqual(max(heights) - min(heights), 1, heights)
            self.assertEqual(sum(heights) + len(heights) - 1 + sum(b["height"] + 1 for b in below), height, heights)
            self.assertTrue(all(b["top"] > c[-1]["top"] for b in below))
        if boards:
            sizes = [p["height"] for c in cols for p in c]
            self.assertLessEqual(max(sizes) - min(sizes), 1, sizes)
        self.assertEqual({p["window"] for p in panes if p["opts"].get("@worker")}, {window})

    def assert_view(self, out, n, shape):
        """The `VIEW <n> workers <columns>x<rows>` line, with `board` last when the status board fills the grid."""
        spare = len(shape) > 1 and shape[-1] < max(shape)
        self.assertEqual(lines(out, "VIEW")[0][1:], [f"{n} worker" + ("s" if n > 1 else ""), f"{len(shape)}x{max(shape)}"] + ["board"] * spare)

    def setUp(self):
        super().setUp()
        self.git_init()
        self.fid = self.create("web", me=A)
        self.state_file = os.path.join(self._tmp.name, "tmux.json")
        self.osa_log = os.path.join(self._tmp.name, "osa.log")
        self.env = {"BRIDGE_TMUX": FAKE_TMUX, "FAKE_TMUX_STATE": self.state_file, "BRIDGE_OSASCRIPT": FAKE_OSA,
                    "FAKE_OSA_LOG": self.osa_log, "BRIDGE_CLAUDE": "claude-stub", "BRIDGE_TMUX_PAUSE": "0",
                    "BRIDGE_TMUX_SUBMIT_S": "0.3", "BRIDGE_TMUX_READY_S": "2", "BRIDGE_TMUX_BUSY_S": "0",
                    "BRIDGE_TMUX_FILE_S": "0", "FAKE_TMUX_WATCH": self.path("focus", self.fid, "focus.json")}

    def worker(self, *args, ok=True, stdin="", env=None, me=A):
        r = self.run_script("worker.py", list(args) + ["--notes", self.notes], me=me, stdin=stdin,
                            extra_env={**self.env, **(env or {})}, timeout=60)
        self.assertEqual(r.returncode, 0 if ok else 2, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def state(self):
        if not os.path.exists(self.state_file):
            return {}  # fake_tmux fills in its defaults
        with open(self.state_file) as f:
            return json.load(f)

    def edit(self, **fields):
        state = self.state()
        state.update(fields)
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def pane(self, index=0):
        return self.state()["panes"][index]

    def set_screen(self, text, index=0):
        state = self.state()
        state["panes"][index]["screen"] = text
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def start(self, name="api", brief="the brief", *extra, viewer="none"):
        extra = list(extra) + ([] if "--viewer" in extra else ["--viewer", viewer])
        out = self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin=brief)
        return lines(out, "STARTED")[0]

    def meta(self, name="api"):
        return self.data("workers", name, "meta.json")

    def transcript(self, sid, *records):
        path = os.path.join(self._tmp.name, ".claude", "projects", "p", sid + ".jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def says(self, text, stop="end_turn"):
        return {"type": "assistant", "message": {"role": "assistant", "stop_reason": stop,
                                                 "content": [{"type": "text", "text": text}]}}

    def calls(self, command):
        return [c for c in self.state()["log"] if command in c["argv"]]


class StartTest(TmuxCase):
    def test_start_runs_claude_in_a_pane_in_the_folder_and_types_the_brief(self):
        started = self.start("api", "line one\nline two", "--model", "haiku")
        self.assertEqual(started[1:3][0], "api")
        sid, pane = started[2], started[4]
        self.assertEqual((started[3], pane), ("tmux", "%0"))
        p = self.pane()
        self.assertEqual(p["cwd"], self.repo)
        self.assertEqual(p["session"], "bridge-" + self.fid)
        argv = shlex.split(p["command"])
        self.assertEqual(argv[0], "env")
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        self.assertEqual((p["opts"]["@worker"], p["opts"]["@notes"], p["title"]), ("api", self.notes, "api"))
        self.assertEqual(p["submitted"], ["line one\nline two"])
        meta = self.meta()
        self.assertEqual((meta["backend"], meta["pane"], meta["session_id"], meta["cwd"]), ("tmux", "%0", sid, self.repo))

    def test_the_brief_never_goes_through_argv_or_send_keys_only_stdin(self):
        brief = "secret-ish; -rf `x` $HOME\n/leading slash\n!bang\ttab ü"
        self.start("api", brief)
        log = self.state()["log"]
        self.assertFalse([c for c in log if "secret-ish" in " ".join(c["argv"])])
        self.assertEqual([c["stdin"] for c in log if "load-buffer" in c["argv"]], [brief])
        self.assertEqual(self.calls("send-keys")[0]["argv"][-1], "Enter")
        for root, _, names in os.walk(self.path("workers")):  # no file holds it
            for name in names:
                with open(os.path.join(root, name)) as f:
                    self.assertNotIn("secret-ish", f.read(), name)
        paste = self.calls("paste-buffer")[0]["argv"]
        self.assertIn("-p", paste)  # bracketed: its newlines stay one message

    def test_the_worker_is_registered_as_cli_id_before_the_brief_is_pasted(self):
        # Regression: it was recorded by its raw session id, which the Stop hook's host (`cli_<id>`) never matches.
        sid = self.start()[2]
        self.assertEqual([(w["id"], w["name"]) for w in self.record(self.fid)["workers"]], [("cli_" + sid, "api")])
        self.assertIn("cli_" + sid, self.calls("paste-buffer")[0]["watch"])

    def test_the_masters_identity_is_scrubbed_from_tmux_and_from_the_pane_command(self):
        # Regression: a pane inherits the server's env; the master's host id would become the worker's `host`.
        self.start()
        command = shlex.split(self.pane()["command"])
        for name in bridge_common.SCRUB_ENV:
            self.assertEqual(command[command.index(name) - 1], "-u", name)
        self.assertTrue(self.state()["log"])
        self.assertEqual([c["argv"][0] for c in self.state()["log"] if c["leak"]], [])

    def test_server_options_and_the_pane_died_hook(self):
        self.start()
        state = self.state()
        self.assertEqual((state["options"]["exit-empty"], state["options"]["remain-on-exit"]), ("off", "on"))
        hook = state["hooks"]["pane-died"]
        self.assertIn("worker.py", hook)
        self.assertIn("_died", hook)
        self.assertIn("#{pane_id}", hook)

    def test_every_worker_shares_one_window_however_many_there_are(self):
        for i in range(5):
            self.start(f"w{i}")
        panes = self.state()["panes"]
        self.assertEqual([p["window"] for p in panes], ["@0"] * 6)  # five workers and the status board
        self.assertEqual({p["session"] for p in panes}, {"bridge-" + self.fid})
        self.assertEqual(sorted(p["opts"].get("@worker", "-") for p in panes), ["-", "w0", "w1", "w2", "w3", "w4"])
        self.assertEqual(self.calls("new-window"), [])
        self.assert_grid([2, 2, 1])  # 200x50: three columns of 66, the board in the empty cell

    def test_a_shell_window_iterm_added_to_the_session_never_gets_a_worker(self):
        self.start("w0")
        state = self.state()
        state["panes"].append({"id": "%9", "session": "bridge-" + self.fid, "window": "@9", "cwd": "", "command": "bash",
                               "name": None, "screen": "$ ", "input": "", "submitted": [], "opts": {}, "dead": False,
                               "dead_status": 0, "title": ""})
        self.edit(panes=state["panes"], n_pane=10)
        for i in range(1, 5):
            self.start(f"w{i}")
        workers = [p for p in self.state()["panes"] if p["opts"].get("@worker")]
        self.assertNotIn("@9", [p["window"] for p in workers])
        self.assertEqual(sorted(p["window"] for p in workers), ["@0"] * 5)
        self.assertEqual([p["window"] for p in self.state()["panes"] if not p["opts"].get("@worker") and not p["opts"].get("@bridge_board")], ["@9"])

    def test_a_running_name_is_refused_and_a_stopped_one_may_be_reused(self):
        self.start()
        self.assertIn("is running", self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-",
                                                "--viewer", "none", stdin="again", ok=False))
        self.worker("stop", "--name", "api")
        self.assertNotEqual(self.start("api", "fresh")[2], "")
        self.assertEqual(len(self.state()["panes"]), 1)

    def check_trust_start(self, screen):
        self.edit(initial_screen=screen)
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="B")
        line = lines(out, "NEEDS_USER")[0]
        self.assertEqual(line[1:3], ["api", "trust"])
        self.assertIn("send --name api --buffered", line[3])  # the one-step hint
        self.assertIn("do NEEDS_USER:", out)
        state = self.state()
        self.assertEqual(state["panes"][0]["submitted"], [])
        self.assertEqual(self.calls("send-keys"), [])  # not even a key
        self.assertEqual(self.calls("paste-buffer"), [])  # never pasted
        self.assertEqual(state["buffers"], {"brief-api": "B"})
        self.assertEqual(lines(self.worker("status"), "NEEDS_USER")[0][1:3], ["api", "trust"])
        self.assertIn("--force", self.worker("send", "--name", "api", "--text", "x", ok=False))
        self.set_screen("❯ ")  # the user answered in the pane
        self.edit(submit_screen=BUSY)
        self.assertIn("SENT", self.worker("send", "--name", "api", "--buffered"))
        self.assertEqual(self.pane()["submitted"], ["B"])

    def test_the_real_unnumbered_trust_dialog_is_never_answered_and_the_brief_waits_in_tmux(self):
        # Regression: the real dialog is `❯ No, exit` / `Yes, I trust this folder`; start took it for a ready pane and
        # pasted the brief + Enter, which picks `No, exit` and ends the pane with status 1.
        self.check_trust_start(TRUST_REAL)

    def test_the_numbered_trust_dialog_is_never_answered_and_the_brief_waits_in_tmux(self):
        self.check_trust_start(TRUST)

    def test_the_trust_options_alone_are_the_dialog_when_the_title_is_out_of_view(self):
        # Regression: a 12-row pane (or a narrow wrap) pushes the title out of the live tail; `❯ No, exit` was then
        # taken for the input box, and the brief + Enter picked `No, exit`.
        short = "\n".join(TRUST_REAL.splitlines()[-10:])  # a 12-row pane: only the bottom of the dialog
        self.assertNotIn("safety check", short)
        self.check_trust_start(short)

    def test_the_trust_options_after_a_narrow_wrapped_title_are_the_dialog(self):
        words = TRUST_REAL.split("Quick safety check:")[1].split("\n\n")[0].split()
        wrapped = "\n".join(" ".join(words[i:i + 2]) for i in range(0, len(words), 2))  # a 12-column wrap
        self.check_trust_start(wrapped + "\n\nTrusting this folder\n\n ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm")

    def test_send_into_the_trust_dialog_says_trust(self):
        self.edit(initial_screen=TRUST_REAL)
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="B")
        out = self.worker("send", "--name", "api", "--text", "x", ok=False)
        self.assertEqual(lines(out, "NEEDS_USER")[0][1:3], ["api", "trust"])

    def test_buffered_send_waits_for_the_input_box(self):
        self.edit(initial_screen=TRUST_REAL)
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="B")
        self.set_screen("loading...")  # answered, but claude has not drawn its input box yet
        self.assertIn("not at its input box", self.worker("send", "--name", "api", "--buffered", ok=False))
        self.assertEqual(self.pane()["submitted"], [])
        self.assertEqual(self.state()["buffers"], {"brief-api": "B"})
        self.assertTrue(self.meta()["buffered"])  # still waiting: nothing was consumed

    def test_tmux_missing_falls_back_to_headless_with_a_notice_and_an_explicit_tmux_is_an_error(self):
        env = {"BRIDGE_TMUX": "/nonexistent/tmux", "BRIDGE_CLAUDE": f"{PY} {os.path.join(SKILL, 'tests', 'fake_claude.py')}"}
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", stdin="x", env=env)
        self.assertIn("NOTICE\ttmux not found", out)
        self.assertEqual(self.meta()["backend"], "headless")
        self.worker("stop", "--name", "api", env=env)
        self.assertIn("tmux not found", self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-",
                                                    "--backend", "tmux", stdin="x", env=env, ok=False))

    def test_resume_of_a_headless_worker_is_start_resume_and_needs_the_brief(self):
        env = {"BRIDGE_TMUX": "/nonexistent/tmux", "BRIDGE_CLAUDE": f"{PY} {os.path.join(SKILL, 'tests', 'fake_claude.py')}"}
        sid = lines(self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", stdin="x", env=env),
                    "STARTED")[0][2]
        self.worker("stop", "--name", "api", env=env)
        self.assertIn("--brief", self.worker("resume", "--name", "api", env=env, ok=False))
        out = self.worker("resume", "--name", "api", "--brief", "-", stdin="back", env=env)
        self.assertEqual(lines(out, "STARTED")[0][2], sid)
        self.assertEqual(self.meta()["backend"], "headless")
        self.worker("stop", "--name", "api", env=env)

    def test_a_bad_cwd_is_refused_before_anything_runs(self):
        self.worker("start", "--name", "api", "--cwd", "relative", "--brief", "-", stdin="x", ok=False)
        self.assertEqual(self.state()["log"] if os.path.exists(self.state_file) else [], [])


class SendTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.set_screen(IDLE)
        self.edit(submit_screen=BUSY)

    def send(self, *args, ok=True, **kw):
        return self.worker("send", "--name", "api", *args, ok=ok, **kw)

    def test_an_idle_worker_gets_the_text_through_a_bracketed_paste(self):
        self.assertIn("SENT\tapi", self.send("--text", "second; -x"))
        self.assertEqual(self.pane()["submitted"][-1], "second; -x")
        self.assertFalse([c for c in self.state()["log"] if "second" in " ".join(c["argv"])])
        self.assertIn("-p", self.calls("paste-buffer")[-1]["argv"])

    def test_a_busy_worker_refuses_send_unless_queue(self):
        # Regression: a message typed into a working pane joins the running turn: one Stop, one mixed answer.
        self.send("--text", "first")
        self.assertEqual(self.pane()["screen"], BUSY)
        refused = self.send("--text", "second", ok=False)
        self.assertIn("ERROR\tbusy", refused)
        self.assertIn("--queue", refused)
        self.assertEqual(self.pane()["submitted"].count("second"), 0)
        self.assertIn("SENT", self.send("--text", "second", "--queue"))
        self.assertEqual(self.pane()["submitted"][-1], "second")

    def test_a_send_a_moment_ago_counts_as_busy_before_the_screen_repaints(self):
        self.send("--text", "first")
        self.set_screen(IDLE)  # the pane looks idle again (or has not repainted yet)
        self.assertIn("ERROR\tbusy", self.send("--text", "second", ok=False, env={"BRIDGE_TMUX_BUSY_S": "60"}))

    def test_text_from_stdin_and_empty_text(self):
        self.send(stdin="from\nstdin")
        self.assertEqual(self.pane()["submitted"][-1], "from\nstdin")
        self.send("--text", "  ", ok=False)

    def test_a_slash_or_bang_line_is_refused_unless_raw(self):
        self.assertIn("ERROR", self.send("--text", "/clear", ok=False))
        self.assertIn("ERROR", self.send("--text", "!rm -rf x", ok=False))
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.assertIn("SENT", self.send("--text", "/clear", "--raw"))
        self.set_screen(IDLE)
        self.assertIn("SENT", self.send("--text", "see /etc/hosts"))  # a slash inside is just text

    def test_the_tool_records_what_it_typed_so_it_is_not_returned_as_user_msg(self):
        self.send("--text", "PONG-1")
        ledger = [json.loads(l)["h"] for l in self.read("workers", "api", "sent.jsonl").splitlines()]
        self.assertEqual(ledger, [bridge_common.echo_hash("the brief"), bridge_common.echo_hash("PONG-1")])
        self.assertNotIn("PONG-1", self.read("workers", "api", "sent.jsonl"))  # hashes only
        self.assertEqual(oct(os.stat(self.path("workers", "api", "sent.jsonl")).st_mode & 0o777), "0o600")

    def test_a_refused_send_is_not_recorded(self):
        self.send("--text", "first")
        self.send("--text", "second", ok=False)
        self.assertEqual(len(self.read("workers", "api", "sent.jsonl").splitlines()), 2)  # brief, first

    def test_a_pane_that_never_starts_the_turn_is_an_error_after_one_more_enter(self):
        self.edit(submit_screen=None)
        self.set_screen(IDLE)
        self.assertIn("ERROR\tnot_submitted", self.send("--text", "hello", ok=False))
        self.assertEqual(len(self.calls("send-keys")), 1 + 2)  # the brief's Enter, then this one and the retry

    def test_a_transcript_that_moved_proves_the_submit(self):
        self.edit(submit_screen=None)
        self.set_screen(IDLE)
        self.transcript(self.meta()["session_id"], {"type": "user"})
        before = os.path.getsize(os.path.join(self._tmp.name, ".claude", "projects", "p", self.meta()["session_id"] + ".jsonl"))
        self.assertGreater(before, 0)
        self.assertIn("ERROR\tnot_submitted", self.send("--text", "hello", ok=False))  # nothing grew after the paste

    def test_dead_gone_and_stopped_workers_refuse_send_and_name_resume(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        refused = self.send("--text", "x", ok=False)
        self.assertIn("is dead", refused)
        self.assertIn("worker.py resume --name api", refused)
        self.edit(panes=[])
        self.assertIn("is gone", self.send("--text", "x", ok=False))

    def test_a_dialog_refuses_send_with_needs_user(self):
        self.set_screen(TRUST)
        out = self.send("--text", "x", ok=False)
        self.assertIn("NEEDS_USER\tapi\ttrust", out)  # the folder-trust dialog, not a generic one


class ReadWaitStatusTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.sid = self.start()[2]
        self.set_screen(IDLE)

    def test_read_shows_the_screen_with_secrets_redacted(self):
        self.set_screen("hello\npassword=hunter2hunter2\n❯ ")
        out = self.worker("read", "--name", "api")
        screen = [l[2] for l in lines(out, "SCREEN")]
        self.assertIn("hello", screen)
        self.assertNotIn("hunter2", out)
        self.assertIn("[redacted]", out)
        self.assertEqual(lines(out, "READ")[0][:3], ["READ", "api", "alive"])

    def test_read_history_is_the_transcript_once(self):
        self.transcript(self.sid, {"type": "user", "message": {"content": "hi"}}, self.says("answer one"))
        first = self.worker("read", "--name", "api", "--history")
        self.assertEqual(lines(first, "TEXT")[0][1:], ["api", "answer one"])
        again = self.worker("read", "--name", "api", "--history")
        self.assertEqual(lines(again, "TEXT"), [])
        self.assertEqual(len(lines(self.worker("read", "--name", "api", "--all"), "TEXT")), 1)

    def test_wait_returns_the_turn_that_ended_once(self):
        self.transcript(self.sid, {"type": "user"}, {"type": "assistant", "message": {"stop_reason": "tool_use", "content": []}})
        self.assertEqual(lines(self.worker("wait", "--name", "api", "--timeout", "1"), "TIMEOUT")[0][:2], ["TIMEOUT", "api"])
        self.transcript(self.sid, self.says("all done\nline two"), {"type": "system", "subtype": "stop_hook_summary"})
        out = self.worker("wait", "--name", "api", "--timeout", "5")
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "false", "all done\\nline two"])
        self.assertIn("do RESULT:", out)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "1"))  # the trailing records are not a turn

    def test_wait_does_not_return_while_the_pane_is_still_working(self):
        self.transcript(self.sid, self.says("partial"))
        self.set_screen(BUSY)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "1"))
        self.set_screen(IDLE)
        self.assertIn("RESULT", self.worker("wait", "--name", "api", "--timeout", "5"))

    def config_transcript(self, dirname, text):
        config = os.path.join(self._tmp.name, dirname)
        path = os.path.join(config, "projects", "-some-cwd", self.sid + ".jsonl")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write(json.dumps(self.says(text)) + "\n")
        return config

    def test_wait_finds_a_transcript_under_a_custom_claude_config_dir(self):
        config = self.config_transcript(".claude-second", "second account answer")
        out = self.worker("wait", "--name", "api", "--timeout", "5", env={"CLAUDE_CONFIG_DIR": config})
        self.assertEqual(lines(out, "RESULT")[0], ["RESULT", "api", "false", "second account answer"])

    def test_wait_finds_a_transcript_in_a_sibling_claude_directory_without_the_variable(self):
        self.config_transcript(".claude-third", "third answer")
        self.assertEqual(lines(self.worker("wait", "--name", "api", "--timeout", "5"), "RESULT")[0][3], "third answer")

    def test_wait_falls_back_to_the_idle_screen_when_no_transcript_exists_anywhere(self):
        env = {"BRIDGE_TMUX_NOFILE_S": "1"}
        self.set_screen(BUSY)
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "3", env=env))  # working: never a result
        self.set_screen("the final words\n" + IDLE)
        out = self.worker("wait", "--name", "api", "--timeout", "8", env=env)
        result = lines(out, "RESULT")[0]
        self.assertIn("[from the screen, no transcript found]", result[3])
        self.assertIn("the final words", result[3])
        self.assertIn("TIMEOUT", self.worker("wait", "--name", "api", "--timeout", "3", env=env))  # reported once per send

    def test_wait_reports_a_dead_pane_and_a_dialog(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        self.assertIn("is dead", self.worker("wait", "--name", "api", "--timeout", "2", ok=False))
        state["panes"][0].update(dead=False, screen=TRUST)
        self.edit(panes=state["panes"])
        self.assertIn("NEEDS_USER", self.worker("wait", "--name", "api", "--timeout", "2"))

    def test_status_names_every_state(self):
        def status():
            return lines(self.worker("status"), "CLI_WORKER")[0]
        row = status()
        self.assertEqual(row[:6], ["CLI_WORKER", "api", "alive", "tmux", "%0", self.repo])
        self.assertEqual((row[6], row[7]), (self.sid, "busy=no"))
        self.set_screen(BUSY)
        self.assertEqual(status()[7], "busy=yes")
        self.set_screen(TRUST)
        self.assertEqual(status()[2], "dialog")
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        out = self.worker("status", "--name", "api")
        self.assertEqual(status()[2], "dead")
        self.assertEqual(lines(out, "PANE_GONE")[0], ["PANE_GONE", "api", "dead"])
        self.assertIn("do PANE_GONE:", out)
        self.edit(panes=[])
        self.assertEqual(status()[2], "gone")

    def test_a_pane_with_another_worker_name_is_not_this_worker(self):
        state = self.state()
        state["panes"][0]["opts"]["@worker"] = "someone-else"  # the server restarted and reused %0
        self.edit(panes=state["panes"])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "gone")


class ResumeStopTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.sid = self.start()[2]

    def test_stop_kills_the_pane_and_keeps_the_session_for_resume(self):
        out = self.worker("stop", "--name", "api")
        self.assertEqual(lines(out, "WORKER_STOPPED")[0][1:], ["api", self.sid])
        self.assertEqual(self.state()["panes"], [])
        self.assertEqual(self.record(self.fid)["workers"], [])  # a stopped worker leaves its focus (no `cli_` prune exists)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "stopped")
        self.assertIn("ERROR", self.worker("send", "--name", "api", "--text", "x", ok=False))
        self.edit(initial_screen="❯ ", submit_screen=BUSY)
        started = lines(self.worker("resume", "--name", "api", "--brief", "-", stdin="welcome back"), "STARTED")[0]
        self.assertEqual(started[2], self.sid)
        argv = shlex.split(self.pane()["command"])
        self.assertEqual(argv[argv.index("--resume") + 1], self.sid)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(self.pane()["submitted"], ["welcome back"])
        self.assertEqual([w["id"] for w in self.record(self.fid)["workers"]], ["cli_" + self.sid])
        self.assertFalse(self.meta()["stopped"])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")

    def test_stop_and_resume_never_leave_a_brief_buffer_in_tmux(self):
        # Regression: the brief waiting for a dialog answer stayed in the server's memory (a `prefix ]` paste).
        self.edit(buffers={"brief-api": "secret"})
        self.worker("stop", "--name", "api")
        self.assertEqual(self.state()["buffers"], {})
        self.edit(buffers={"brief-api": "secret"})
        meta = self.meta()
        meta["buffered"] = True
        with open(self.path("workers", "api", "meta.json"), "w") as f:
            json.dump(meta, f)
        self.edit(initial_screen="❯ ")
        out = self.worker("resume", "--name", "api")
        self.assertEqual(self.state()["buffers"], {})
        self.assertIn("send --name api", out)
        self.assertFalse(self.meta()["buffered"])

    def test_stop_keep_leaves_the_worker_in_its_focus(self):
        self.worker("stop", "--name", "api", "--keep")
        self.assertEqual([w["id"] for w in self.record(self.fid)["workers"]], ["cli_" + self.sid])

    def test_a_dead_pane_is_respawned_in_place(self):
        state = self.state()
        state["panes"][0]["dead"] = True
        self.edit(panes=state["panes"])
        self.worker("resume", "--name", "api")
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(self.calls("respawn-pane")[0]["argv"][:3], ["respawn-pane", "-k", "-t"])
        self.assertFalse(self.pane()["dead"])
        self.assertEqual(self.meta()["pane"], "%0")

    def test_a_running_worker_is_not_resumed(self):
        self.assertIn("is running", self.worker("resume", "--name", "api", ok=False))

    def test_attach_is_for_headless_workers(self):
        self.assertIn("worker.py viewer", self.worker("attach", "--name", "api", ok=False))


class ViewerTest(TmuxCase):
    def osa(self):
        if not os.path.exists(self.osa_log):
            return []
        with open(self.osa_log) as f:
            return [json.loads(l) for l in f]

    def test_the_first_start_opens_an_iterm_window_with_native_splits_and_the_second_does_not(self):
        out = self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x")
        opened, = lines(out, "VIEWER_OPENED")
        self.assertIn("-CC attach -t '=bridge-" + self.fid, opened[2])
        script, = self.osa()
        self.assertIn('tell application "iTerm" to create window with default profile command', script)
        self.assertIn("-CC attach -t '=bridge-" + self.fid, script)
        self.assertIn("do VIEWER_OPENED:", out)
        second = self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-", stdin="x")
        self.assertEqual(lines(second, "VIEWER_ATTACHED")[0][1], "bridge-" + self.fid)
        self.assertEqual(len(self.osa()), 1)

    def test_a_failed_viewer_never_stops_the_worker(self):
        out = self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x",
                          env={"FAKE_OSA_MODE": "denied"})
        failed, = lines(out, "VIEWER_FAILED")
        self.assertIn("-1743", failed[1])
        self.assertIn("-CC attach -t '=bridge-" + self.fid, failed[2])  # the command the user can run
        self.assertEqual(len(lines(out, "STARTED")), 1)
        self.assertEqual(self.pane()["submitted"], ["x"])
        out = self.worker("start", "--name", "b", "--cwd", self.repo, "--brief", "-", stdin="x",
                          env={"BRIDGE_OSASCRIPT": "/nonexistent/osascript"})
        self.assertIn("VIEWER_FAILED", out)

    def test_viewer_none_and_plain(self):
        self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
        self.assertEqual(self.osa(), [])
        self.worker("viewer", "--viewer", "plain")
        script, = self.osa()
        self.assertIn("attach -t '=bridge-" + self.fid, script)
        self.assertNotIn("-CC", script)

    def test_detach_closes_the_viewer_and_leaves_the_workers(self):
        self.worker("start", "--name", "a", "--cwd", self.repo, "--brief", "-", stdin="x")
        self.assertEqual(len(self.state()["clients"]), 1)
        out = self.worker("viewer", "--detach")
        self.assertIn("VIEWER_DETACHED", out)
        self.assertEqual(self.state()["clients"], [])
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")


MASTER_UUID = "3F2A9C1E-7B44-4D0A-9E15-0A1B2C3D4E5F"
# A master really in iTerm: the env iTerm sets, and its terminal (the fake ps finds ttys777 in a parent process; the
# worker itself has none, as when the Bash tool runs it) is the tty of the iTerm session with that id.
IN_ITERM = {"ITERM_SESSION_ID": "w0t2p0:" + MASTER_UUID, "TERM_PROGRAM": "iTerm.app", "BRIDGE_PS": FAKE_PS,
            "FAKE_OSA_MASTER_TTY": "/dev/ttys777"}


class SplitViewerTest(TmuxCase):
    """The default viewer: a split on the right of the master's own iTerm pane, running a plain tmux attach."""

    def osa(self):
        if not os.path.exists(self.osa_log):
            return []
        with open(self.osa_log) as f:
            return [json.loads(l) for l in f]

    def start_in_iterm(self, name, viewer="split", env=None):
        extra = ["--viewer", viewer] if viewer else []
        return self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin="x",
                           env={**IN_ITERM, **(env or {})})

    def viewer(self, *args, env=None):
        """`worker.py viewer` from the iTerm master; the server holds a worker first (a viewer needs a session)."""
        if not self.state().get("panes"):
            self.start("w0")
        return self.worker("viewer", *args, env={**IN_ITERM, **(env or {})})

    def phone(self, tty="/dev/ttysphone", control=False):
        """A client the tool did not open (Termius on a phone, the user's own attach, an old -CC window)."""
        self.edit(clients=self.state().get("clients", []) + [{"session": "bridge-" + self.fid, "control": control, "tty": tty}])

    def clients(self):
        return [c["tty"] for c in self.state().get("clients", [])]

    def test_the_default_viewer_splits_the_masters_pane_to_the_right_with_a_plain_attach(self):
        out = self.start_in_iterm("a", viewer=None)
        opened, = lines(out, "VIEWER_OPENED")
        self.assertEqual(opened[3:], ["split", "FAKE-ITERM-SPLIT-1"])
        self.assertNotIn("NOTICE", out)
        script, = self.osa()
        self.assertIn(MASTER_UUID, script)
        self.assertIn('if (tty of s) is not "/dev/ttys777" then return "WRONGTTY"', script)  # the master's own terminal
        self.assertIn("split vertically with default profile)", script)  # the user's shell, not the command...
        self.assertRegex(script, r"tell n to write text \".*attach -t '=bridge-" + self.fid + r"' && exit\"")  # ...typed into it
        self.assertNotIn("default profile command", script)  # a command that ends at once would close the pane unread
        self.assertNotIn("-CC", script)
        self.assertNotIn("create window", script)
        self.assertLess(script.index("split vertically"), script.index("select s"))  # the master keeps the keyboard
        self.assertEqual(self.state()["clients"], [{"session": "bridge-" + self.fid, "control": False, "tty": "/dev/ttysfake1"}])
        self.assertEqual(self.state()["options"]["@viewer_iterm"], "FAKE-ITERM-SPLIT-1 /dev/ttysfake1")

    def test_without_iterm_or_with_a_stale_id_or_when_the_pane_is_not_found_it_opens_the_old_window(self):
        self.start("w0")
        no_tty = {**IN_ITERM, "FAKE_PS_TTY": "??"}  # no process up the chain has a terminal
        for label, env, sent in (
                ("no id", {}, False),
                ("bad id", {"ITERM_SESSION_ID": 'w0t0p0:x" & (do shell script "id") & "', "TERM_PROGRAM": "iTerm.app"}, False),
                ("VS Code with an id inherited from the iTerm that started it", {**IN_ITERM, "TERM_PROGRAM": "vscode"}, False),
                ("a tmux started in an old iTerm tab", {**IN_ITERM, "TMUX": "/tmp/tmux-1/default,1,0"}, False),
                ("the master's terminal is unknown", no_tty, False),
                ("the id names another pane", {**IN_ITERM, "FAKE_OSA_MASTER_TTY": "/dev/ttys999"}, True),
                ("not found", {**IN_ITERM, "FAKE_OSA_MODE": "notfound"}, True),
                ("not running", {**IN_ITERM, "FAKE_OSA_MODE": "notrunning"}, True),
                ("the pane's id cannot be read", {**IN_ITERM, "FAKE_OSA_MODE": "missingvalue"}, True)):
            with self.subTest(label):
                self.edit(clients=[])
                os.path.exists(self.osa_log) and os.remove(self.osa_log)
                r = self.run_script("worker.py", ["viewer", "--notes", self.notes], extra_env={**self.env, **env})
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                notice, = lines(r.stdout, "NOTICE")
                self.assertIn("opening an iTerm window instead", notice[1])
                self.assertEqual(len(lines(r.stdout, "VIEWER_OPENED")), 1)
                scripts = self.osa()
                self.assertEqual(any("split vertically" in x for x in scripts), sent, scripts)  # a stale id never reaches iTerm
                self.assertIn('create window with default profile command', scripts[-1])
                self.assertIn("-CC attach -t '=bridge-" + self.fid, scripts[-1])
                self.assertNotIn("do shell script", "".join(scripts))

    def test_the_stale_id_notice_says_why(self):
        self.start("w0")
        out = self.worker("viewer", env={**IN_ITERM, "FAKE_OSA_MASTER_TTY": "/dev/ttys999"})
        self.assertIn("stale", lines(out, "NOTICE")[0][1])
        out = self.worker("viewer", "--detach")
        out = self.worker("viewer", env={**IN_ITERM, "TERM_PROGRAM": "Apple_Terminal"})
        self.assertIn("TERM_PROGRAM", lines(out, "NOTICE")[0][1])

    def test_a_second_viewer_does_not_open_a_second_split(self):
        self.start_in_iterm("a")
        second = self.start_in_iterm("b")
        self.assertEqual(lines(second, "VIEWER_ATTACHED")[0][1], "bridge-" + self.fid)
        self.assertEqual(len(self.osa()), 1)
        self.assertIn("VIEWER_ATTACHED", self.worker("viewer", env=IN_ITERM))
        self.assertEqual(len(self.osa()), 1)

    def test_two_viewers_at_the_same_moment_open_one_split(self):
        # Regression: no lock between "is a client attached?" and the split: two simultaneous start/viewer calls
        # both saw none and opened two splits.
        self.start("w0")
        results = []

        def call():
            results.append(self.worker("viewer", env={**IN_ITERM, "FAKE_OSA_DELAY": "1"}))

        threads = [threading.Thread(target=call) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum("split vertically" in x for x in self.osa()), 1)
        self.assertEqual(len(self.state()["clients"]), 1)
        self.assertEqual(sorted(len(lines(r, "VIEWER_OPENED")) for r in results), [0, 0, 1])
        self.assertEqual(sorted(len(lines(r, "VIEWER_ATTACHED")) for r in results), [0, 1, 1])

    def test_closing_the_right_pane_leaves_the_workers_and_viewer_reopens_it(self):
        self.start_in_iterm("a")
        self.edit(clients=[])  # the user closed the right pane with the mouse: only the client is gone
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")
        self.assertIn("VIEWER_OPENED", self.worker("viewer", env=IN_ITERM))
        self.assertEqual(len(self.osa()), 2)
        self.assertIn("split vertically", self.osa()[1])
        self.assertEqual(len(self.state()["clients"]), 1)

    def test_detach_in_split_mode_only_detaches_and_never_kills_a_pane(self):
        self.start_in_iterm("a")
        self.start_in_iterm("b")
        self.assertIn("VIEWER_DETACHED", self.worker("viewer", "--detach", env=IN_ITERM))
        self.assertEqual(self.state()["clients"], [])
        self.assertEqual(len(self.state()["panes"]), 2)
        self.assertEqual(self.calls("kill-pane"), [])
        self.assertIn("VIEWER_OPENED", self.worker("viewer", env=IN_ITERM))

    def test_a_foreign_client_is_not_the_viewer_it_neither_blocks_the_split_nor_gets_detached(self):
        # Regression: any client (a phone's Termius, a leftover -CC window) meant VIEWER_ATTACHED, so no split was
        # ever opened, and --detach (detach-client -s) detached every client, the phone's too.
        self.start("w0")
        self.phone("/dev/ttysphone")
        self.phone("/dev/ttysold", control=True)
        out = self.worker("viewer", env=IN_ITERM)
        self.assertEqual(len(lines(out, "VIEWER_OPENED")), 1, out)
        self.assertNotIn("VIEWER_ATTACHED", out)
        self.assertEqual(self.clients(), ["/dev/ttysphone", "/dev/ttysold", "/dev/ttysfake1"])
        self.assertIn("VIEWER_DETACHED", self.worker("viewer", "--detach", env=IN_ITERM))
        self.assertEqual(self.clients(), ["/dev/ttysphone", "/dev/ttysold"])  # only the split's own client went

    def test_detach_with_only_foreign_clients_detaches_nothing_and_says_so(self):
        self.start("w0")
        self.phone()
        out = self.worker("viewer", "--detach", env=IN_ITERM)
        self.assertNotIn("VIEWER_DETACHED", out)
        self.assertIn("NOTICE", out)
        self.assertEqual(self.clients(), ["/dev/ttysphone"])
        self.assertEqual(self.calls("detach-client"), [])

    def test_a_split_whose_command_failed_is_a_notice_not_a_viewer_and_not_a_second_window(self):
        # Regression: the split's pane closed with its failing command before its id was read (-1700, then a second
        # window), and the tool printed VIEWER_OPENED after waiting 5 s for a client that never came.
        self.start("w0")
        out = self.worker("viewer", env={**IN_ITERM, "FAKE_OSA_MODE": "noattach", "BRIDGE_TMUX_VIEWER_S": "0.5"})
        self.assertNotIn("VIEWER_OPENED", out)
        notice, = lines(out, "NOTICE")
        self.assertIn("no tmux client attached", notice[1])
        self.assertIn("attach -t '=bridge-" + self.fid, notice[1])  # the command to run by hand
        self.assertEqual(len(self.osa()), 1)  # no second, silent window
        self.assertEqual(self.state()["clients"], [])
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][2], "alive")

    def test_a_split_for_a_session_that_is_gone_says_so(self):
        self.start("w0")
        self.worker("stop", "--name", "w0")
        self.edit(panes=[])  # the session died with its last pane
        out = self.worker("viewer", env={**IN_ITERM, "FAKE_OSA_MODE": "noattach", "BRIDGE_TMUX_VIEWER_S": "0.5"})
        self.assertIn("the session is gone", lines(out, "NOTICE")[0][1])
        self.assertNotIn("VIEWER_OPENED", out)

    def test_every_worker_is_shown_at_once_in_one_window_all_the_same_size_for_one_to_eight_workers(self):
        shapes = {1: [1], 2: [1, 1], 3: [2, 1], 4: [2, 2], 5: [2, 2, 1], 6: [2, 2, 2], 7: [3, 3, 1], 8: [3, 3, 2]}  # 200x50: 58 columns a pane at least
        for n in range(1, 9):
            out = self.start_in_iterm(f"w{n}")
            self.assert_grid(shapes[n])
            self.assert_view(out, n, shapes[n])
        self.assertEqual(self.calls("new-window"), [])
        self.assertEqual(len(self.osa()), 1)  # one split, one client
        self.assertEqual(len(self.state()["clients"]), 1)
        self.assertEqual({p["width"] for c in columns_of(self.state()["panes"], "@0") for p in c}, {66})  # three columns of the 200
        # the new pane is never the active pane or the current window
        self.assertEqual(self.state()["windows"]["@0"]["active"], "%0")

    def test_stopping_a_worker_evens_the_rest_out_and_so_does_a_pane_that_vanished(self):
        for n in range(1, 7):
            self.start_in_iterm(f"w{n}")
        self.assert_grid([2, 2, 2])
        out = self.worker("stop", "--name", "w2")
        self.assert_grid([2, 2, 1])  # the empty cell is the board's
        self.assert_view(out, 5, [2, 2, 1])
        self.worker("stop", "--name", "w5")
        self.worker("stop", "--name", "w1")
        self.assert_grid([2, 1])
        self.start_in_iterm("w7")
        self.assert_grid([2, 2])  # the grid fills: the board goes
        w4 = next(p["id"] for p in self.state()["panes"] if p["opts"].get("@worker") == "w4")
        self.fake("kill-pane", "-t", w4)  # the user closed one by hand: nobody dragged anything, the next change evens it
        self.start_in_iterm("w8")
        self.assert_grid([2, 2])

    def test_a_border_the_user_dragged_stays_until_viewer_rebalance_and_the_next_change_evens_it_again(self):
        for n in range(1, 4):
            self.start_in_iterm(f"w{n}")
        state = self.state()
        for pane, (top, height) in zip(state["panes"], ((0, 30), (31, 19))):  # dragged: the border of the first column
            pane["top"], pane["height"] = top, height
        self.edit(panes=state["panes"], log=[])
        out = self.start_in_iterm("w4")
        self.assertEqual(self.calls("select-layout"), [])
        self.assertEqual(lines(out, "VIEW")[0][1:4], ["4 workers", "manual layout (worker.py viewer --rebalance evens it)", "board"])  # the board stays as it is
        heights = lambda: {p["id"]: p["height"] for p in self.state()["panes"]}
        self.assertEqual(heights()["%1"], 19)  # the other border stays where the user put it
        self.worker("stop", "--name", "w4")  # removing one does not undo it either
        self.assertEqual(self.calls("select-layout"), [])  # (the fake gives the freed rows to the whole column; tmux gives them to one neighbour)
        self.worker("viewer", env=IN_ITERM)
        self.assertEqual(self.calls("select-layout"), [])  # a plain `viewer` leaves it too
        self.worker("viewer", "--rebalance", env=IN_ITERM)  # the user asks for it
        self.assert_grid([2, 1])
        self.start_in_iterm("w5")  # the grid is ours again
        self.assert_grid([2, 2])

    def test_workers_of_a_second_window_from_the_old_rule_are_pulled_in_and_the_empty_window_goes(self):
        for n in range(1, 4):
            self.start_in_iterm(f"w{n}")
        state = self.state()
        state["panes"].append({"id": "%9", "session": "bridge-" + self.fid, "window": "@7", "cwd": "", "command": "claude", "name": "old",
                               "screen": "", "input": "", "submitted": [], "opts": {"@worker": "old"}, "dead": False, "dead_status": 0,
                               "title": "", "left": 0, "top": 0, "width": 200, "height": 50, "tty": "/dev/ttys777", "hooks": {}})
        state["windows"]["@7"] = {"height": 50, "width": 200, "active": "%9"}
        state["current"]["bridge-" + self.fid] = "@7"  # the viewer shows that window
        self.edit(panes=state["panes"], windows=state["windows"], current=state["current"])
        self.worker("viewer", env=IN_ITERM)
        self.assert_grid([2, 2])
        state = self.state()
        self.assertEqual({p["window"] for p in state["panes"]}, {"@0"})
        self.assertEqual(state["current"]["bridge-" + self.fid], "@0")  # its window vanished: the client follows the workers
        self.assertEqual(self.calls("new-window"), [])

    def test_panes_that_would_be_too_short_get_another_column_not_another_window(self):
        self.start_in_iterm("w0")
        state = self.state()
        state["windows"]["@0"]["height"] = 20  # a small terminal: 2 panes of 8 rows at most per column
        state["panes"][0]["height"] = 20
        self.edit(windows=state["windows"], panes=state["panes"])
        for n, shape in ((2, [1, 1]), (3, [1, 1, 1]), (4, [2, 2]), (5, [2, 2, 1]), (6, [2, 2, 2])):
            self.start_in_iterm(f"w{n - 1}")
            self.assert_grid(shape, height=20)
            self.assertTrue(all(p["height"] >= 8 for p in self.state()["panes"]), self.state()["panes"])
        self.assertEqual(self.calls("new-window"), [])
    def test_viewer_cc_still_opens_the_new_window_even_inside_iterm(self):
        out = self.start_in_iterm("a", viewer="cc")
        self.assertEqual(len(lines(out, "VIEWER_OPENED")[0]), 3)
        script, = self.osa()
        self.assertIn("create window with default profile command", script)
        self.assertIn("-CC attach", script)
        self.assertNotIn("split vertically", script)
        self.assertNotIn("NOTICE", out)


class PlacementTest(TmuxCase):
    """Where a new worker's pane goes, and that it never moves what the user is looking at."""

    def test_a_new_pane_never_takes_the_active_pane_or_the_current_window_from_the_user(self):
        # Regression: split-window and new-window without -d made the new pane the active pane / the new window the
        # current one: the user's keystrokes for worker A landed in worker B, the screen jumped to the 5th window.
        for i in range(5):
            self.start(f"w{i}")
        for command in ("split-window", "new-window"):
            for call in self.calls(command):
                self.assertIn("-d", call["argv"], call["argv"])
        self.assertEqual(self.state()["windows"]["@0"]["active"], "%0")
        self.assertEqual(self.state()["current"][ "bridge-" + self.fid], "@0")
        titles = [c for c in self.calls("select-pane") if "-T" in c["argv"]]
        self.assertEqual(len(titles), 5)  # titles, never a focus change; the board's input is switched off (-d), it is not selected
        self.assertTrue(all(c["argv"][:2] == ["select-pane", "-d"] for c in self.calls("select-pane") if c not in titles))

    def test_a_dead_pane_stays_in_the_grid_so_every_worker_stays_visible(self):
        for i in range(4):
            self.start(f"w{i}")
        state = self.state()
        state["panes"][3]["dead"] = True  # remain-on-exit keeps it, with its @worker and its last screen
        self.edit(panes=state["panes"])
        self.start("w4")
        self.assertEqual([p["window"] for p in self.state()["panes"]], ["@0"] * 6)  # the five workers and the board
        self.assertEqual(self.calls("new-window"), [])
        self.assert_grid([2, 2, 1])

    def test_the_grid_has_the_same_shape_for_every_viewer_mode(self):
        for mode in ("none", "plain", "cc"):
            for n in range(4):
                self.start(f"{mode}{n}", viewer=mode)
            self.assert_grid([2, 2])
            for n in range(4):
                self.worker("stop", "--name", f"{mode}{n}")

    def test_zoom_is_left_alone_and_evened_by_the_next_change(self):
        self.start("w0")
        self.start("w1")
        state = self.state()
        state["windows"]["@0"]["zoomed"] = True
        self.edit(windows=state["windows"], log=[])
        self.start("w2")
        self.assertEqual(self.calls("select-layout"), [])  # a layout step would unzoom the window
        state = self.state()
        state["windows"]["@0"]["zoomed"] = False
        self.edit(windows=state["windows"])
        self.start("w3")  # the pane set changed outside a layout of ours: tmux only reflowed, nobody dragged
        self.assert_grid([2, 2])

class PaneDiedTest(TmuxCase):
    def died(self, pane, status="0"):
        r = self.run_script("worker.py", ["_died", "--pane", pane, f"--status={status}"], me=None, extra_env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))  # a hook: never output, never a failure

    def test_a_pane_that_ended_reaches_the_owner_as_a_stop(self):
        sid = self.start()[2]
        self.died("%0", "3")
        event, = self.inbox(self.fid)
        self.assertEqual((event["type"], event["host"], event["session"]), ("stop", "cli_" + sid, sid))
        self.assertEqual(event["text"], "[pane ended, exit status 3]")
        self.assertEqual(event["cwd"], self.repo)
        out = self.tool("bridge-inbox.py", "watch", "--once", "--notes", self.notes, me=A, extra_env={"BRIDGE_DEBOUNCE": "0"})
        self.assertEqual(lines(out, "STOPPED")[0][2:3], ["cli_" + sid])
        self.assertIn("pane ended", out)

    def test_a_stopped_worker_a_stale_pane_and_a_foreign_pane_say_nothing(self):
        self.start()
        self.died("%7")  # no such pane
        self.died("not-a-pane-id")
        state = self.state()
        state["panes"][0]["opts"]["@worker"] = "nobody"  # a pane of a worker without a folder
        self.edit(panes=state["panes"])
        self.died("%0")
        state["panes"][0]["opts"]["@worker"] = "api"
        self.edit(panes=state["panes"])
        self.worker("stop", "--name", "api")
        self.died("%0")
        self.assertEqual(self.inbox(self.fid), [])

    def test_the_hook_text_holds_no_pane_data_so_no_path_can_break_out_of_its_quoting(self):
        # Regression: the hook had `--notes '#{@notes}'`: a folder name with a quote ran as shell.
        self.start()
        hook = self.state()["hooks"]["pane-died"]
        for field in ("#{@notes}", "#{@worker}", "#{pane_title}", "#{pane_current_path}"):
            self.assertNotIn(field, hook)
        self.assertIn("#{pane_id}", hook)
        self.assertIn("--status=#{pane_dead_status}", hook)

    def test_died_reads_the_notes_from_the_pane_even_when_the_path_has_every_quote_in_it(self):
        self.start()
        pane = self.state()["panes"][0]
        pane["opts"]["@notes"] = self.notes + "/x'\";$(touch pwned)`touch pwned2`\nz"
        self.edit(panes=[pane])
        self.died("%0")  # no such notes folder: nothing happens, nothing is run
        self.assertEqual(self.inbox(self.fid), [])
        self.assertFalse(os.path.exists("pwned"))


BOX = "╭────╮\n│ ❯  │\n╰────╯\n  ? for shortcuts"
SOURCE_SCREEN = ('DIALOGS = ("Is this a project you created or one you trust", "Yes, I trust this folder",\n'
                 'BUSY_MARK = "esc to interrupt"\n- esc to interrupt\nesc to interrupt\n' + BOX)
PR_SCREEN = ("Is this a project you created or one you trust?\n❯ 1. Yes, I trust this folder\n  2. No, exit\n\n"
             "The review says the list above is a misdetection.\n" + BOX)
WORKING = "● Reading files\n\n✻ Thinking… (12s · ↑ 1.2k tokens · esc to interrupt)\n\n" + BOX
REAL_TRUST = ("Quick safety check: Is this a project you created or one you trust? (Like your own code)\n\n /tmp/x\n\n"
              " ❯ 1. Yes, I trust this folder\n   2. No, exit\n\n Enter to confirm · Esc to cancel")


class ScreenReadingTest(TmuxCase):
    """The state of a pane is read from its live bottom region: words in a worker's output are not a dialog or work."""

    def setUp(self):
        super().setUp()
        self.start()
        self.edit(submit_screen=BUSY)

    def status(self):
        return lines(self.worker("status"), "CLI_WORKER")[0]

    def test_source_code_or_pr_text_with_the_dialog_and_busy_words_is_an_alive_idle_worker(self):
        # Regression: the strings were searched in the whole screen: send refused, wait said NEEDS_USER, no way out.
        for screen in (SOURCE_SCREEN, PR_SCREEN):
            self.set_screen(screen)
            row = self.status()
            self.assertEqual((row[2], row[7]), ("alive", "busy=no"), screen)
            self.assertIn("SENT", self.worker("send", "--name", "api", "--text", "go on"))
            self.set_screen(screen)
        self.assertEqual(self.pane()["submitted"][-1], "go on")

    def test_the_unnumbered_trust_words_in_a_workers_output_are_not_a_dialog(self):
        quoted = TRUST_REAL + "\n\nThat is the dialog text, quoted in a review.\n" + BOX
        self.set_screen(quoted)
        row = self.status()
        self.assertEqual((row[2], row[7]), ("alive", "busy=no"))
        self.assertIn("SENT", self.worker("send", "--name", "api", "--text", "go on"))

    def test_the_real_dialogs_and_the_real_status_line_are_still_found(self):
        for screen in (TRUST, REAL_TRUST, TRUST_REAL):
            self.set_screen(screen)
            self.assertEqual(self.status()[2], "dialog", screen)
        self.set_screen(WORKING)
        self.assertEqual((self.status()[2], self.status()[7]), ("alive", "busy=yes"))

    def test_force_types_into_a_pane_the_tool_takes_for_a_dialog_or_for_busy(self):
        self.set_screen(TRUST)
        self.assertIn("--force", self.worker("send", "--name", "api", "--text", "x", ok=False))
        self.assertIn("SENT", self.worker("send", "--name", "api", "--text", "x", "--force"))
        self.set_screen(WORKING)
        self.assertIn("--force", self.worker("send", "--name", "api", "--text", "y", ok=False))
        self.assertIn("SENT", self.worker("send", "--name", "api", "--text", "y", "--force"))
        self.assertEqual(self.pane()["submitted"][-2:], ["x", "y"])


class MessageTextTest(TmuxCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.set_screen(IDLE)
        self.edit(submit_screen=BUSY)

    def send(self, *args, ok=True, **kw):
        return self.worker("send", "--name", "api", *args, ok=ok, **kw)

    def test_a_multiline_message_starting_with_a_slash_or_bang_is_refused_unless_raw(self):
        # Regression: only a one-line text was checked: `/compact\nmore` ran the slash command.
        for text in ("/compact\nthen the rest", "\n  /clear\nx", "!ls\nmore"):
            self.assertIn("ERROR", self.send("--text", text, ok=False))
        self.assertEqual(self.pane()["submitted"], ["the brief"])
        self.assertIn("SENT", self.send("--text", "/compact\nmore", "--raw"))

    def test_a_brief_starting_with_a_path_or_a_bang_gets_a_harmless_first_line(self):
        for brief in ("/Volumes/x/plan.md\nread it", "!rm -rf x\nno"):
            self.worker("stop", "--name", "api")
            self.edit(initial_screen="❯ ")
            self.start("api", brief)
            self.assertEqual(self.pane()["submitted"][-1], "Brief:\n" + brief)
        sent = [json.loads(l)["h"] for l in self.read("workers", "api", "sent.jsonl").splitlines()]
        self.assertEqual(sent, [bridge_common.echo_hash("Brief:\n!rm -rf x\nno")])  # the ledger holds what was typed
        self.worker("stop", "--name", "api")
        self.edit(initial_screen="❯ ")
        self.worker("resume", "--name", "api", "--brief", "-", stdin="/path/in/the/resume/brief")
        self.assertEqual(self.pane()["submitted"][-1], "Brief:\n/path/in/the/resume/brief")

    def test_control_characters_are_removed_before_the_ledger_hash_and_the_paste(self):
        # Regression: tmux pastes an ESC as the literal `^[`, so the typed text never matched its ledger hash.
        dirty = "red \x1b[31mtext\x1b[0m \x1b]0;title\x07and \x03ctrl\r\nsecond\tline\rthird"
        clean = "red text and ctrl\nsecond\tline\nthird"
        self.send("--text", dirty)
        self.assertEqual(self.pane()["submitted"][-1], clean)
        ledger = [json.loads(l)["h"] for l in self.read("workers", "api", "sent.jsonl").splitlines()]
        self.assertEqual(ledger[-1], bridge_common.echo_hash(clean))
        self.set_screen(IDLE)
        self.assertIn("ERROR", self.send("--text", "\x1b[0m\x03", ok=False))  # nothing left to send
        self.worker("stop", "--name", "api")
        self.edit(initial_screen="❯ ")
        self.start("api", "brief \x1b[1mbold\x1b[0m")
        self.assertEqual(self.pane()["submitted"][-1], "brief bold")


class WorkerSafetyTest(TmuxCase):
    def test_every_send_has_a_buffer_of_its_own_and_the_paste_deletes_it(self):
        self.start()
        for text in ("one", "two"):
            self.set_screen(IDLE)
            self.edit(submit_screen=BUSY)
            self.worker("send", "--name", "api", "--text", text)
        names = [c["argv"][c["argv"].index("-b") + 1] for c in self.calls("load-buffer")]
        self.assertEqual(len(set(names)), 3, names)  # the brief and two sends
        self.assertTrue(all(n.startswith(("send-api-", "brief-api")) for n in names), names)
        self.assertEqual(self.state()["buffers"], {})
        for c in self.calls("paste-buffer"):
            self.assertIn("-d", c["argv"])

    def test_a_worker_command_waits_for_the_workers_lock(self):
        # Regression: start, send and stop of one worker ran at the same time (orphan panes, mixed buffers).
        import fcntl
        self.start()
        lock_path = self.path("state", "worker-api.lock")
        self.assertTrue(os.path.exists(lock_path))
        results = []
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            thread = threading.Thread(target=lambda: results.append(self.worker("stop", "--name", "api")))
            thread.start()
            thread.join(1.5)
            self.assertTrue(thread.is_alive(), "stop ran while another command held the worker's lock")
            self.assertEqual(len(self.state()["panes"]), 1)
            fcntl.flock(held, fcntl.LOCK_UN)
        thread.join(20)
        self.assertIn("WORKER_STOPPED", results[0])

    def test_two_starts_of_one_name_make_one_pane_and_the_other_gets_a_clean_error(self):
        results = []
        def run():
            r = self.run_script("worker.py", ["start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none",
                                              "--notes", self.notes], me=A, stdin="x", extra_env=self.env, timeout=60)
            results.append((r.returncode, r.stdout + r.stderr))
        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(sorted(code for code, _ in results), [0, 2], results)
        self.assertNotIn("Traceback", "".join(text for _, text in results))
        self.assertEqual(len(self.state()["panes"]), 1)

    def test_a_folder_that_appeared_meanwhile_is_a_worker_error_not_a_traceback(self):
        sys.path.insert(0, SKILL)
        import worker_tmux
        a = SimpleNamespace(name="api", resume=None, cwd=self.repo, model="", permission_mode="x", focus=self.fid)
        d = os.path.join(self.notes, "workers", "api")
        os.makedirs(d)
        with mock.patch.dict(os.environ, {"BRIDGE_TMUX": FAKE_TMUX, "FAKE_TMUX_STATE": self.state_file}), \
                mock.patch.object(worker_tmux.os.path, "isdir", return_value=False):
            with self.assertRaises(bridge_common.BridgeError) as caught:
                worker_tmux.start(a, self.notes, d, {}, "b", lambda sid: None, "bridge-x")
        self.assertIn("exists", str(caught.exception))

    def test_another_focus_cannot_send_to_stop_or_resume_this_focus_worker_without_the_flag(self):
        self.start()
        self.set_screen(IDLE)
        self.assertEqual(self.meta()["focus"], self.fid)
        other = self.create("other", me=B)
        for args in (("send", "--text", "hi"), ("stop",), ("resume",)):
            refused = self.worker(*args[:1], "--name", "api", *args[1:], me=B, ok=False)
            self.assertIn(f"belongs to focus {self.fid}", refused)
            self.assertIn(other, refused)
        self.assertEqual(len(self.state()["panes"]), 1)
        self.assertFalse(self.meta().get("stopped"))
        self.assertIn("SENT", self.worker("send", "--name", "api", "--text", "hi", "--any-focus", me=B))
        self.assertIn("WORKER_STOPPED", self.worker("stop", "--name", "api", "--any-focus", me=B))

    def test_sessions_and_the_viewer_are_always_targeted_exact_so_one_focus_never_reaches_another(self):
        # Regression: `-t bridge-ab` is a prefix match for `bridge-abc`.
        for i in range(5):
            self.start(f"w{i}")
        self.worker("viewer", "--detach")
        self.assertIn("-CC attach -t '=bridge-", self.worker("viewer"))
        self.worker("viewer", "--detach")
        targets = {}
        for command in ("list-clients", "show-options"):
            targets[command] = [c["argv"][c["argv"].index("-t") + 1] for c in self.calls(command) if "@viewer_iterm" in c["argv"] or command != "show-options"]
        self.assertTrue(targets["list-clients"] and all(t == "=bridge-" + self.fid for t in targets["list-clients"]))
        self.assertTrue(targets["show-options"] and all(t == "=bridge-" + self.fid + ":" for t in targets["show-options"]))  # tmux wants the colon here
        detached, = [c["argv"] for c in self.calls("detach-client")]  # by the viewer's own tty, never a whole session (-s)
        self.assertEqual(detached[detached.index("-t") + 1], self.state()["options"]["@viewer_iterm"].split()[1])
        self.assertNotIn("-s", detached)

    def test_the_whole_claude_and_bridge_environment_is_scrubbed_except_the_allowlist(self):
        # Regression: a denylist let CLAUDE_EFFORT, CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS... reach the worker.
        env = {"CLAUDE_EFFORT": "max", "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS": "1", "BRIDGE_ANYTHING": "x",
               "CLAUDE_CONFIG_DIR": "/keep/me", "CLAUDE_CODE_USE_BEDROCK": "1"}
        self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x", env=env)
        command = shlex.split(self.pane()["command"])
        unset = [command[i + 1] for i, word in enumerate(command) if word == "-u"]
        for name in ("CLAUDE_EFFORT", "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS", "BRIDGE_ANYTHING", "BRIDGE_TMUX",
                     "CLAUDE_CODE_HOST_SESSION_ID"):
            self.assertIn(name, unset)
        self.assertEqual({"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "BRIDGE_REGISTRY"} & set(unset), set())
        self.assertTrue(self.state()["log"])
        self.assertEqual([c["leak"] for c in self.state()["log"] if c["leak"]], [])  # tmux and so the server env: clean

    # A pane inherits the SERVER's environment, not the master's: a worker always runs under its master's account.
    OTHER = "/Users/x/.claude-other"
    MINE = "/Users/x/.claude-mine"

    def words(self):
        return shlex.split(self.pane()["command"])

    def test_a_master_without_an_account_unsets_the_config_dir_the_server_holds(self):
        self.edit(server_env=["CLAUDE_CONFIG_DIR=" + self.OTHER])
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x")
        words = self.words()
        self.assertEqual([w for w in words if w.startswith("CLAUDE_CONFIG_DIR=")], [])
        self.assertIn("CLAUDE_CONFIG_DIR", [words[i + 1] for i, w in enumerate(words) if w == "-u"])
        self.assertTrue(any("NOTICE" in l and self.OTHER in l and "(unset)" in l for l in out.splitlines()), out)
        self.assertEqual(lines(self.worker("status"), "CLI_WORKER")[0][-1], "acct=default")

    def test_a_master_with_an_account_sets_it_in_the_pane_whatever_the_server_holds(self):
        self.edit(server_env=["CLAUDE_CONFIG_DIR=" + self.OTHER])
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x",
                          env={"CLAUDE_CONFIG_DIR": self.MINE})
        words = self.words()
        self.assertIn("CLAUDE_CONFIG_DIR=" + self.MINE, words)
        self.assertNotIn("CLAUDE_CONFIG_DIR", [words[i + 1] for i, w in enumerate(words) if w == "-u"])
        self.assertTrue(any("NOTICE" in l and self.OTHER in l and self.MINE in l for l in out.splitlines()), out)
        self.assertEqual(lines(self.worker("status", env={"CLAUDE_CONFIG_DIR": self.MINE}), "CLI_WORKER")[0][-1], "acct=.claude-mine")

    def test_no_notice_when_the_server_already_holds_the_masters_account(self):
        self.edit(server_env=["CLAUDE_CONFIG_DIR=" + self.MINE])
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x",
                          env={"CLAUDE_CONFIG_DIR": self.MINE})
        self.assertIn("CLAUDE_CONFIG_DIR=" + self.MINE, self.words())
        self.assertEqual([l for l in out.splitlines() if "CLAUDE_CONFIG_DIR" in l], [])

    # `claude --resume <id>` finds a session only in the config dir that holds it: resume runs the pane there.
    def stopped_worker(self, account):
        """A stopped worker whose meta has `account` (None: absent, a worker from before it was recorded)."""
        sid = self.start()[2]
        self.worker("stop", "--name", "api")
        meta = self.meta()
        meta.pop("account")
        if account is not None:
            meta["account"] = account
        with open(self.path("workers", "api", "meta.json"), "w") as f:
            json.dump(meta, f)
        self.edit(initial_screen="❯ ", submit_screen=BUSY)
        return sid

    def resume(self, env=None):
        return self.worker("resume", "--name", "api", "--brief", "-", stdin="back", env=env or {})

    def transcript_under(self, dirname, sid):
        config = os.path.join(self._tmp.name, dirname)
        path = os.path.join(config, "projects", "-some-cwd", sid + ".jsonl")
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        return os.path.realpath(config)

    def test_resume_runs_under_the_dir_that_holds_the_transcript_not_the_masters(self):
        sid = self.stopped_worker(None)
        config = self.transcript_under(".claude-other", sid)
        out = self.resume(env={"CLAUDE_CONFIG_DIR": self.MINE})
        self.assertIn("CLAUDE_CONFIG_DIR=" + config, self.words())
        self.assertNotIn("CLAUDE_CONFIG_DIR=" + self.MINE, self.words())
        self.assertEqual(self.meta()["account"], config)
        self.assertTrue(any("NOTICE" in l and "resumes under" in l and config in l and self.MINE in l
                            for l in out.splitlines()), out)

    def test_resume_of_a_default_dir_session_unsets_the_masters_config_dir(self):
        sid = self.stopped_worker(None)
        self.transcript(sid)  # <HOME>/.claude/projects/p/<sid>.jsonl
        self.resume(env={"CLAUDE_CONFIG_DIR": self.MINE})
        words = self.words()
        self.assertEqual([w for w in words if w.startswith("CLAUDE_CONFIG_DIR=")], [])
        self.assertIn("CLAUDE_CONFIG_DIR", [words[i + 1] for i, w in enumerate(words) if w == "-u"])
        self.assertEqual(self.meta()["account"], "")

    def test_resume_runs_under_the_account_recorded_at_start(self):
        self.stopped_worker(self.OTHER)
        out = self.resume(env={"CLAUDE_CONFIG_DIR": self.MINE})
        self.assertIn("CLAUDE_CONFIG_DIR=" + self.OTHER, self.words())
        self.assertEqual(self.meta()["account"], self.OTHER)
        self.assertTrue(any("NOTICE" in l and "resumes under" in l and self.OTHER in l for l in out.splitlines()), out)

    def test_resume_keeps_the_masters_account_when_the_session_is_nowhere(self):
        self.stopped_worker(None)
        out = self.resume(env={"CLAUDE_CONFIG_DIR": self.MINE})
        self.assertIn("CLAUDE_CONFIG_DIR=" + self.MINE, self.words())
        self.assertEqual(self.meta()["account"], self.MINE)
        self.assertEqual([l for l in out.splitlines() if "resumes under" in l], [])

    def test_the_dedicated_server_ignores_the_users_tmux_conf(self):
        self.start()
        self.assertTrue(all("-f" in c["head"] and c["head"][c["head"].index("-f") + 1] == "/dev/null"
                            for c in self.state()["log"]), [c["head"] for c in self.state()["log"]])

    def test_a_backend_typo_is_an_error_not_a_silent_headless_worker(self):
        out = self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="x",
                          env={"BRIDGE_BACKEND": "tmxu"}, ok=False)
        self.assertIn("BRIDGE_BACKEND must be tmux, headless or native", out)
        self.assertFalse(os.path.exists(self.path("workers", "api")))
        self.assertIn("STARTED", self.worker("start", "--name", "api", "--cwd", self.repo, "--brief", "-", "--viewer", "none",
                                             stdin="x", env={"BRIDGE_BACKEND": "tmux"}))


class RedactionTest(TmuxCase):
    SECRETS = ["Authorization: Bearer abcdef1234567890", 'curl -H "Authorization: Token s3cr3tTokenValue"',
               "https://x.test/cb?access_token=Zq81hello9&x=1", "run --token=hunter2hunter2 now", "run --token hunter3hunter3 now",
               "curl -u admin:pa55w0rdvalue https://h"]
    LEAKS = ["abcdef1234567890", "s3cr3tTokenValue", "Zq81hello9", "hunter2hunter2", "hunter3hunter3", "pa55w0rdvalue"]

    def setUp(self):
        super().setUp()
        self.sid = self.start()[2]
        self.set_screen(IDLE)

    def assert_clean(self, out):
        for leak in self.LEAKS:
            self.assertNotIn(leak, out)
        self.assertIn("[redacted]", out)

    def test_history_tool_and_result_lines_are_redacted_like_the_screen(self):
        # Regression: only `read` of the screen redacted; --history, TOOL and RESULT lines carried the secret to the master.
        records = [{"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use", "content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": s}} for s in self.SECRETS] + [
            {"type": "text", "text": "I ran " + "; ".join(self.SECRETS)}]}},
            self.says("done: " + " | ".join(self.SECRETS))]
        self.transcript(self.sid, *records)
        history = self.worker("read", "--name", "api", "--history")
        self.assertEqual(len(lines(history, "TOOL")), len(self.SECRETS))
        self.assert_clean(history)
        self.assert_clean(self.worker("wait", "--name", "api", "--timeout", "5"))
        self.set_screen("\n".join(self.SECRETS) + "\n❯ ")
        self.assert_clean(self.worker("read", "--name", "api"))


SOCK = "/tmp/fake-tmux/default"


class MasterTest(TmuxCase):
    """The master runs in the user's own tmux (TMUX, TMUX_PANE, the master pane's tty): workers are panes of THAT
    server, a right-hand column of the master's window; the bridge server and iTerm are not used."""

    def setUp(self):
        super().setUp()
        self.menv = {"TMUX": SOCK + ",4242,0", "TMUX_PANE": "%0", "BRIDGE_PS": FAKE_PS}
        self.make_master(200)

    def fake(self, *argv):
        """Run a tmux command on the fake as the user would (a pane closed by hand, ...)."""
        subprocess.run([sys.executable, "-I", os.path.join(SKILL, "tests", "fake_tmux.py"), *argv], check=True,
                       env={**os.environ, "FAKE_TMUX_STATE": self.state_file})

    def make_master(self, width):
        self.fake("new-session", "-d", "-s", "master", "-x", str(width), "-y", "50", "sh")

    def mstart(self, name="w1", *extra, env=None):
        extra = list(extra) + ([] if "--viewer" in extra else ["--viewer", "split"])
        out = self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", *extra, stdin="hi",
                          env={**self.menv, **(env or {})})
        return out

    def geometry(self):
        return {p["id"]: (p["window"], p["left"], p["width"], p["top"], p["height"]) for p in self.state()["panes"]}

    def test_the_first_worker_splits_to_the_right_of_the_master_pane_and_the_master_keeps_its_width_and_focus(self):
        out = self.mstart("w1")
        self.assertEqual(lines(out, "STARTED")[0][3:], ["tmux", "%1"])
        geo = self.geometry()
        self.assertEqual(geo["%0"], ("@0", 0, 99, 0, 50))  # the master pane: full height, half the width
        self.assertEqual(geo["%1"], ("@0", 100, 100, 0, 50))
        split, = self.calls("split-window")
        self.assertEqual(split["argv"][:7], ["split-window", "-d", "-h", "-l", "50%", "-t", "%0"])  # no -Z: it would zoom
        self.assertEqual(split["head"][:2], ["-S", SOCK])  # the master's own server, not `-L bridge`
        self.assertEqual(self.state()["windows"]["@0"]["active"], "%0")
        meta = self.meta("w1")
        self.assertEqual((meta["server"], meta["session"], meta["master_pane"]), (SOCK, "$0", "%0"))
        self.assertNotIn("VIEWER", out)
        self.assertEqual(self.osa_calls(), 0)

    def osa_calls(self):
        return os.path.getsize(self.osa_log) if os.path.exists(self.osa_log) else 0

    def test_workers_form_one_even_grid_right_of_the_master_for_one_to_eight_workers_in_one_window(self):
        shapes = {1: [1], 2: [2], 3: [3], 4: [4], 5: [5], 6: [3, 3], 7: [4, 3], 8: [4, 4]}  # 100 columns right of the master: two columns of 49 once one column would give panes under 8 rows
        for n in range(1, 9):
            out = self.mstart(f"w{n}")
            geo = self.geometry()
            self.assertEqual(geo["%0"], ("@0", 0, 99, 0, 50), n)  # never narrower, never moved
            self.assert_grid(shapes[n])
            self.assert_view(out, n, shapes[n])
        self.assertEqual(self.calls("new-window"), [])
        self.assertTrue(all(c["argv"][0] == "select-layout" and len(c["argv"]) == 4 and "-E" not in c["argv"] for c in self.calls("select-layout")))
        self.assertEqual(self.state()["windows"]["@0"]["active"], "%0")  # the master keeps focus
        self.assertTrue(all("-d" in c["argv"] for c in self.calls("split-window")))
        for n in (8, 7):  # and a worker that ends: the rest grows to the same size again, the master keeps its width
            out = self.worker("stop", "--name", f"w{n}", env=self.menv)
            self.assert_grid(shapes[n - 1])
            self.assertEqual(self.geometry()["%0"], ("@0", 0, 99, 0, 50))
            self.assertEqual(lines(out, "VIEW")[0][1], f"{n - 1} workers")
    def test_a_window_narrower_than_120_columns_gets_a_tmux_window_not_a_column(self):
        self.state_reset()
        self.make_master(100)
        self.mstart("w1")
        self.assertEqual(self.geometry()["%1"][0], "@1")
        self.assertEqual(self.geometry()["%0"][1:3], (0, 100))
        self.assertEqual(self.calls("split-window"), [])
        self.mstart("w2", env={"BRIDGE_TMUX_MIN_COLS": "100"})  # the limit is a setting
        self.assertEqual(self.geometry()["%2"][0], "@0")

    def state_reset(self):
        os.unlink(self.state_file)

    def test_nothing_global_is_set_on_the_users_server_and_the_pane_carries_its_own_options_and_hook(self):
        self.mstart("w1")
        for call in self.state()["log"]:
            argv = call["argv"]
            self.assertNotIn(argv[0], ("start-server", "kill-server"))
            if argv[0] in ("set-option", "set-hook"):
                self.assertIn("-p", argv, argv)  # pane-level only: never -g or -s
        pane = self.state()["panes"][1]
        self.assertEqual((pane["opts"]["remain-on-exit"], pane["opts"]["@bridge_master"], pane["opts"]["@worker"]), ("on", "%0", "w1"))
        hook = pane["hooks"]["pane-died"]
        self.assertIn("_died --server " + SOCK + " --pane #{pane_id}", hook)
        for field in ("#{@notes}", "#{@worker}", self.repo):
            self.assertNotIn(field, hook)
        self.assertEqual(self.state()["hooks"], {})
        self.assertNotIn("BRIDGE_TMUX_SOCKET", hook)

    def test_a_died_hook_of_the_masters_server_reaches_the_owning_focus(self):
        sid = self.mstart("w1") and self.meta("w1")["session_id"]
        r = self.run_script("worker.py", ["_died", "--server", SOCK, "--pane", "%1", "--status=3"], me=None, extra_env=self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        event, = self.inbox(self.fid)
        self.assertEqual((event["host"], event["text"]), ("cli_" + sid, "[pane ended, exit status 3]"))
        self.run_script("worker.py", ["_died", "--pane", "%1", "--status=3"], me=None, extra_env=self.env)  # the bridge server's hook: not this worker
        self.assertEqual(len(self.inbox(self.fid)), 1)

    def test_an_unusable_tmux_environment_falls_back_to_the_bridge_server_and_says_why(self):
        for n, (why, env) in enumerate((("TMUX_PANE %7", {"TMUX_PANE": "%7"}),  # a pane the server does not have
                         ("own terminal", {"FAKE_PS_TTY": "ttys999"}),  # the pane is somebody else's
                         ("older than 3.3", {"FAKE_TMUX_VERSION": "3.2"}),
                         ("not usable", {"TMUX": "relative/socket,1,0"}))):
            with self.subTest(why):
                name = f"fallback{n}"  # unique and stable (a hash of `why` can collide, and varies per run)
                out = self.mstart(name, env=env)
                self.assertIn("not using your tmux", out)
                self.assertIn(why, out)
                meta = self.meta(name)
                self.assertEqual((meta.get("server", ""), meta["session"]), ("", "bridge-" + self.fid))
        self.assertNotIn("not using your tmux", self.mstart("quiet", env={"BRIDGE_TMUX_MASTER": "0"}))

    def test_a_zoomed_master_and_a_dragged_border_are_left_alone_until_rebalance(self):
        self.mstart("w1")
        self.mstart("w2")
        state = self.state()
        state["windows"]["@0"]["zoomed"] = True
        self.edit(windows=state["windows"])
        before = len(self.calls("select-layout"))
        self.mstart("w3")
        self.assertIn("-Z", self.calls("split-window")[-1]["argv"])  # only a zoomed window: it stays zoomed
        self.assertNotIn("-Z", self.calls("split-window")[0]["argv"])
        self.assertEqual(len(self.calls("select-layout")), before)  # not evened while zoomed
        state = self.state()
        state["windows"]["@0"]["zoomed"] = False
        self.edit(windows=state["windows"])
        self.mstart("w4")  # unzoomed: the pane set changed meanwhile, nobody dragged: ours again
        self.assert_grid([4])
        state = self.state()
        state["panes"][2]["height"] += 5  # the user dragged a border
        state["panes"][3]["height"] -= 5
        state["panes"][3]["top"] -= 5
        self.edit(panes=state["panes"])
        before = len(self.calls("select-layout"))
        out = self.mstart("w5")
        self.assertEqual(len(self.calls("select-layout")), before)  # a layout step would undo the drag
        self.assertEqual(self.state()["panes"][0]["opts"]["@bridge_grid"], "manual")  # on the master pane, never the user's window
        self.assertIn("manual layout", lines(out, "VIEW")[0][2])
        self.worker("stop", "--name", "w5", env=self.menv)
        self.assertEqual(len(self.calls("select-layout")), before)  # removing one keeps it too
        out = self.worker("viewer", "--rebalance", env=self.menv)
        self.assert_grid([4])
        self.assertIn("4 workers", out)
        self.mstart("w6")
        self.assert_grid([5])  # after the user asked: every change evens it again

    def test_workers_of_an_older_second_window_are_pulled_into_the_grid_on_the_next_add_or_viewer(self):
        self.mstart("w1")
        self.mstart("w2", "--viewer", "plain")  # its own window, as the old overflow rule made them
        self.mstart("w3", "--viewer", "none")
        self.assertEqual([self.geometry()[p][0] for p in ("%2", "%3")], ["@1", "@2"])
        self.mstart("w4")  # a column add pulls them in
        self.assert_grid([4])
        self.assertEqual({p["window"] for p in self.state()["panes"]}, {"@0"})  # the emptied windows are gone
        self.mstart("w5", "--viewer", "none")
        self.assertEqual(self.geometry()["%5"][0], "@3")
        out = self.worker("viewer", env=self.menv)
        self.assert_grid([5])
        self.assertIn("joined=1", out)

    def test_a_hidden_worker_stays_hidden_when_another_one_starts_and_comes_back_with_viewer(self):
        self.mstart("w1")
        self.worker("viewer", "--detach", env=self.menv)
        self.mstart("w2")
        geo = self.geometry()
        self.assertEqual((geo["%1"][0], geo["%2"][:3]), ("@1", ("@0", 100, 100)))
        self.worker("viewer", env=self.menv)
        self.assert_grid([2])
    def test_scrubbed_names_the_users_server_holds_are_unset_in_the_pane_command(self):
        self.edit(server_env=["CLAUDE_CODE_HOST_SESSION_ID=host-1", "-BRIDGE_LEFTOVER", "CLAUDE_CODE_USE_BEDROCK=1", "PATH=/x"])
        self.mstart("w1")
        command = shlex.split(self.state()["panes"][1]["command"])
        unset = [command[i + 1] for i, x in enumerate(command) if x == "-u"]
        self.assertIn("CLAUDE_CODE_HOST_SESSION_ID", unset)
        self.assertIn("BRIDGE_LEFTOVER", unset)
        self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", unset)  # an allowlist name stays
        self.assertNotIn("PATH", unset)

    def test_a_bridge_worker_and_a_master_worker_each_use_their_own_server(self):
        self.worker("start", "--name", "old", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")  # not in tmux
        self.mstart("new")
        self.assertEqual(self.meta("old").get("server", ""), "")
        self.assertEqual(self.meta("new")["server"], SOCK)
        self.worker("status")  # both, without any tmux environment
        for name, head in (("old", ["-L"]), ("new", ["-S", SOCK])):
            self.worker("stop", "--name", name)
            kill = [c for c in self.calls("kill-pane") if c["argv"][2] == self.meta(name)["pane"]][-1]
            self.assertEqual(kill["head"][:len(head)], head, name)
        self.assertEqual(self.meta("old")["pane"], "%1")
        self.assertEqual([c["head"][0] for c in self.state()["log"] if "list-panes" in c["argv"] and c["head"][0] == "-L"][:1], ["-L"])

    def test_a_gone_master_worker_is_resumed_as_a_new_pane_in_the_column(self):
        self.mstart("w1")
        self.fake("kill-pane", "-t", "%1")  # the user closed it
        self.assertIn("gone", self.worker("status"))
        self.worker("resume", "--name", "w1", env=self.menv)
        meta = self.meta("w1")
        self.assertEqual((meta["server"], meta["pane"]), (SOCK, "%2"))
        self.assertEqual(self.geometry()["%2"][1], 100)
        self.assertIn("alive", self.worker("status"))

    def test_viewer_plain_and_none_open_a_tmux_window_and_cc_is_a_notice_that_acts_as_split(self):
        self.mstart("w1", "--viewer", "plain")
        self.mstart("w2", "--viewer", "none")
        self.assertEqual([self.geometry()[p][0] for p in ("%1", "%2")], ["@1", "@2"])
        out = self.mstart("w3", "--viewer", "cc")
        self.assertIn("--viewer cc needs the bridge server", out)
        self.assertEqual(self.geometry()["%3"][:3], ("@0", 100, 100))

    def test_viewer_detach_breaks_the_column_into_windows_and_viewer_brings_it_back(self):
        for name in ("w1", "w2"):
            self.mstart(name)
        out = self.worker("viewer", "--detach", env=self.menv)
        self.assertIn("VIEWER_DETACHED", out)
        geo = self.geometry()
        self.assertEqual(geo["%0"], ("@0", 0, 200, 0, 50))  # the master is full width again
        self.assertEqual(sorted(geo[p][0] for p in ("%1", "%2")), ["@1", "@2"])
        self.assertIn("alive", self.worker("status"))  # the workers keep running
        self.assertIn("no worker column", self.worker("viewer", "--detach", env=self.menv))
        out = self.worker("viewer", env=self.menv)
        self.assertIn("joined=2", out)
        geo = self.geometry()
        self.assertEqual((geo["%0"][1:3], geo["%1"][:3], geo["%2"][:3]), ((0, 99), ("@0", 100, 100), ("@0", 100, 100)))
        self.assertNotIn("@bridge_hidden", self.state()["panes"][1]["opts"])
        self.assertIn("VIEWER_ATTACHED", self.worker("viewer", env=self.menv))

    def test_viewer_does_not_join_hidden_panes_into_a_narrow_window(self):
        self.mstart("w1")
        self.worker("viewer", "--detach", env=self.menv)
        out = self.worker("viewer", env={**self.menv, "BRIDGE_TMUX_MIN_COLS": "300"})
        self.assertIn("stay in their own tmux windows", out)
        self.assertEqual(self.geometry()["%1"][0], "@1")

    def test_the_pane_command_unsets_tmux_and_tmux_pane_so_a_worker_never_takes_itself_for_a_master(self):
        for name, env in (("m1", self.menv), ("b1", {})):  # the master's tmux and the bridge server
            self.mstart(name, env=env) if env else self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi")
            command = shlex.split(self.state()["panes"][-1]["command"])
            unset = [command[i + 1] for i, x in enumerate(command) if x == "-u"]
            self.assertIn("TMUX", unset, name)
            self.assertIn("TMUX_PANE", unset, name)

    def test_a_claude_that_exits_at_once_is_a_notice_and_a_gone_worker_that_resume_continues(self):
        self.edit(vanish=True)
        out = self.mstart("w1")
        self.assertIn("STARTED\tw1", out)
        self.assertIn("ended at once", out)
        self.assertNotIn("failed", out)
        self.assertIn("gone", self.worker("status"))
        self.assertTrue(os.path.exists(self.path("workers", "w1", "meta.json")))
        self.edit(vanish=False)
        self.worker("resume", "--name", "w1", env=self.menv)
        self.assertIn("alive", self.worker("status"))

    def test_viewer_from_outside_tmux_says_the_workers_are_in_the_users_tmux(self):
        self.mstart("w1")
        out = self.worker("viewer", "--viewer", "none")  # the master is not in tmux now
        self.assertIn("NOTICE", out)
        self.assertIn("w1", out)
        self.assertIn("your own tmux", out)
        self.worker("stop", "--name", "w1")
        self.assertNotIn("your own tmux", self.worker("viewer", "--viewer", "none"))

    def test_two_starts_in_one_window_wait_for_the_column_lock(self):
        # Without it both starts see an empty column and split the master's pane twice.
        import fcntl
        lock_path = self.path("state", "column-_0__0.lock")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        results = []
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            thread = threading.Thread(target=lambda: results.append(self.mstart("w1")))
            thread.start()
            thread.join(1.5)
            self.assertTrue(thread.is_alive(), "a start placed its pane while the column lock was held")
            self.assertEqual(len(self.state()["panes"]), 1)
            fcntl.flock(held, fcntl.LOCK_UN)
        thread.join(20)
        self.assertIn("STARTED\tw1", results[0])


class BoardTest(TmuxCase):
    """The status board: a read-only pane in the grid's empty cell, never a worker."""

    def boards(self):
        return [p for p in self.state()["panes"] if p["opts"].get("@bridge_board")]

    def workers(self):
        return [p for p in self.state()["panes"] if p["opts"].get("@worker")]

    def test_the_board_fills_the_empty_cell_when_the_workers_do_not_fill_the_grid_and_goes_when_they_do(self):
        shapes = {1: [1], 2: [1, 1], 3: [2, 1], 4: [2, 2], 5: [2, 2, 1], 6: [2, 2, 2], 7: [3, 3, 1], 8: [3, 3, 2]}
        for n in range(1, 9):
            self.start(f"w{n}")
            self.assert_grid(shapes[n])
            self.assertEqual(len(self.workers()), n)
            self.assertEqual(len(self.boards()), int(shapes[n][-1] < max(shapes[n])), n)
        for n in range(7, 0, -1):  # and back down: the board comes and goes with the empty cells
            self.worker("stop", "--name", f"w{n + 1}")
            self.assert_grid(shapes[n])
            self.assertEqual(len(self.boards()), int(shapes[n][-1] < max(shapes[n])), n)

    def test_the_board_does_not_outlive_the_last_worker(self):
        for n in range(3):
            self.start(f"w{n}")
        self.assertEqual(len(self.boards()), 1)
        for name in ("w1", "w2"):  # closed by hand: no layout step ran, the board is still there
            self.fake("kill-pane", "-t", next(p["id"] for p in self.workers() if p["opts"]["@worker"] == name))
        self.assertEqual(len(self.boards()), 1)
        self.worker("stop", "--name", "w0")
        self.assertEqual(self.state()["panes"], [])  # nothing left to show: the board went, so did the window

    def test_the_board_pane_runs_board_py_read_only_and_closes_with_its_process(self):
        for n in range(3):
            self.start(f"w{n}")
        board, = self.boards()
        self.assertEqual(board["opts"]["@bridge_board"], "1")
        self.assertEqual(board["opts"]["remain-on-exit"], "off")  # the bridge server keeps dead panes by default: not this one
        self.assertNotIn("@worker", board["opts"])
        self.assertEqual(board["cwd"], self.notes)
        words = shlex.split(board["command"])
        self.assertEqual(words[0], "env")
        self.assertIn(os.path.join(SKILL, "board.py"), words)
        self.assertEqual(words[words.index("--notes") + 1], self.notes)
        self.assertEqual(words[words.index("--session") + 1], "bridge-" + self.fid)
        self.assertEqual(words[words.index("--server") + 1], "")
        self.assertIn("-I", words)
        self.assertEqual([c["argv"] for c in self.calls("select-pane") if "-d" in c["argv"]], [["select-pane", "-d", "-t", board["id"]]])  # input off

    def test_the_board_is_never_a_worker_for_status_stop_or_send(self):
        for n in range(3):
            self.start(f"w{n}")
        board, = self.boards()
        meta = self.meta("w0")
        bridge_common.write_json(os.path.join(self.notes, "workers", "w0", "meta.json"), {**meta, "pane": board["id"]})  # a meta that names the board's pane
        out = self.worker("status", "--name", "w0")
        self.assertEqual(lines(out, "CLI_WORKER")[0][2], "gone")
        before = len(self.state()["panes"])
        self.worker("stop", "--name", "w0")
        self.assertEqual(len(self.boards()), 1)  # the board pane was not killed as w0's
        self.assertEqual(len(self.state()["panes"]), before)
        self.assertEqual(self.pane_named(board["id"])["submitted"], [])

    def pane_named(self, pane_id):
        return next(p for p in self.state()["panes"] if p["id"] == pane_id)

    def test_a_board_closed_by_hand_comes_back_with_the_next_layout_and_a_misplaced_one_is_made_again(self):
        for n in range(3):
            self.start(f"w{n}")
        self.fake("kill-pane", "-t", self.boards()[0]["id"])
        self.assertEqual(self.boards(), [])
        self.worker("viewer", "--rebalance", env=IN_ITERM)
        self.assert_grid([2, 1])
        state = self.state()
        state["panes"].insert(0, state["panes"].pop())  # the board is the first pane in the window now, not the last
        self.edit(panes=state["panes"])
        first = self.state()["panes"][0]["id"]
        self.worker("viewer", "--rebalance", env=IN_ITERM)
        self.assert_grid([2, 1])
        self.assertNotEqual(self.boards()[0]["id"], first)
        self.assertEqual(self.state()["panes"][-1]["id"], self.boards()[0]["id"])

    def test_a_board_that_does_not_fit_a_cell_of_eight_rows_is_not_made(self):
        self.start("w0")
        state = self.state()
        state["windows"]["@0"]["height"] = 20  # a small terminal
        state["panes"][0]["height"] = 20
        self.edit(windows=state["windows"], panes=state["panes"])
        for n in range(1, 5):
            self.start(f"w{n}")
        self.assert_grid([2, 2, 1], height=20)  # 2 rows of 9: the board's cell shows enough
        self.assertEqual(len(self.boards()), 1)
        state = self.state()
        state["windows"]["@0"]["height"] = 16  # the window shrinks: 2 rows of 7
        self.edit(windows=state["windows"])
        self.worker("viewer", "--rebalance", env=IN_ITERM)
        self.assertEqual(self.boards(), [])  # no board that shows less than 8 rows: the cell stays with its column's worker
        self.assert_grid([2, 2, 1], height=16, board=False)

    def test_the_board_can_be_switched_off_and_the_last_column_is_taller_then(self):
        env = {"BRIDGE_TMUX_BOARD": "0"}
        for n in range(5):
            self.worker("start", "--name", f"w{n}", "--cwd", self.repo, "--brief", "-", "--viewer", "none", stdin="hi", env=env)
        self.assertEqual(self.boards(), [])
        self.assert_grid([2, 2, 1], board=False)
        last = columns_of(self.state()["panes"], "@0")[-1]
        self.assertEqual(last[0]["height"], 50)  # tmux cannot leave a cell empty: the last worker takes the column

    def test_in_the_masters_own_tmux_the_board_sits_in_the_workers_columns_and_detach_drops_it(self):
        menv = {"TMUX": SOCK + ",4242,0", "TMUX_PANE": "%0", "BRIDGE_PS": FAKE_PS}
        self.fake("new-session", "-d", "-s", "master", "-x", "400", "-y", "50", "sh")  # the master 199 wide, 200 for the workers
        for n in range(1, 6):
            self.worker("start", "--name", f"w{n}", "--cwd", self.repo, "--brief", "-", "--viewer", "split", stdin="hi", env=menv)
        self.assert_grid([2, 2, 1])
        board, = self.boards()
        self.assertEqual(board["opts"]["@bridge_board"], "%0")  # whose board: the master's pane
        words = shlex.split(board["command"])
        self.assertEqual((words[words.index("--server") + 1], words[words.index("--master") + 1]), (SOCK, "%0"))
        geometry = {p["id"]: (p["left"], p["width"], p["top"], p["height"]) for p in self.state()["panes"]}
        self.assertEqual(geometry["%0"], (0, 199, 0, 50))  # the master keeps its width
        self.assertIn("VIEWER_DETACHED", self.worker("viewer", "--detach", env=menv))
        self.assertEqual(self.boards(), [])  # hidden workers: nothing for the board to show
        self.worker("viewer", env=menv)
        self.assert_grid([2, 2, 1])

    def test_workers_closed_by_hand_leave_no_board_to_halve_the_master_with(self):
        menv = {"TMUX": SOCK + ",4242,0", "TMUX_PANE": "%0", "BRIDGE_PS": FAKE_PS}
        self.fake("new-session", "-d", "-s", "master", "-x", "400", "-y", "50", "sh")
        start = lambda name: self.worker("start", "--name", name, "--cwd", self.repo, "--brief", "-", "--viewer", "split", stdin="hi", env=menv)
        for name in ("w1", "w2", "w3"):
            start(name)
        self.assertEqual(len(self.boards()), 1)
        for pane in [p["id"] for p in self.workers()]:
            self.fake("kill-pane", "-t", pane)
        start("w4")
        self.assertEqual(self.boards(), [])
        self.assertEqual(self.pane_named("%0")["width"], 199)  # as after the first split, not a quarter

    def test_board_py_ends_once_its_window_has_no_worker_pane(self):
        for n in range(3):
            self.start(f"w{n}")
        board_id = self.boards()[0]["id"]
        sys.path.insert(0, SKILL)
        import board
        with mock.patch.dict(os.environ, self.env):
            self.assertFalse(board.alone("", board_id))
            for pane in [p["id"] for p in self.workers()]:
                self.fake("kill-pane", "-t", pane)
            self.assertTrue(board.alone("", board_id))

    def test_board_py_lists_the_workers_with_state_age_and_prs_and_counts_items_without_their_text(self):
        for name in ("alpha", "beta", "gamma"):
            self.start(name)
        state = self.state()
        for pane in state["panes"]:
            if pane["opts"].get("@worker") == "alpha":
                pane["screen"] = IDLE
            elif pane["opts"].get("@worker") == "beta":
                pane["screen"] = BUSY
            elif pane["opts"].get("@worker") == "gamma":
                pane["dead"] = True
        self.edit(panes=state["panes"])
        self.focus("own", "--worker", "cli_" + self.meta("alpha")["session_id"], "--pr", "33")
        self.tool("items.py", "add", "--notes", self.notes, "--kind", "ask", "secret-token-1234 for the user", me=A)
        self.tool("items.py", "add", "--notes", self.notes, "--kind", "wait", "another one", me=A)
        r = self.run_script("board.py", ["--notes", self.notes, "--session", "bridge-" + self.fid, "--once"], me=A, extra_env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = {l.split()[0]: l.split() for l in r.stdout.splitlines()}
        self.assertEqual(rows["WORKERS"][1], "3")
        self.assertEqual(rows["alpha"][1:], ["idle", rows["alpha"][2], "#33"])
        self.assertTrue(rows["alpha"][2].endswith(("s", "m", "h", "d")), rows["alpha"])
        self.assertEqual(rows["beta"][1], "busy")
        self.assertEqual(rows["gamma"][1], "ended")
        self.assertEqual(rows["gamma"][-1], "-")
        self.assertEqual(rows["OPEN"][:3], ["OPEN", "ITEMS", "2"])
        self.assertNotIn("secret-token", r.stdout)

    def test_board_py_fits_a_small_pane_and_skips_other_masters_workers_and_stopped_ones(self):
        for name in ("a1", "a2", "a3", "a4", "a5"):
            self.start(name)
        self.worker("stop", "--name", "a5")
        other = self.meta("a1")
        other_dir = os.path.join(self.notes, "workers", "elsewhere")
        os.makedirs(other_dir)
        bridge_common.write_json(os.path.join(other_dir, "meta.json"), {**other, "name": "elsewhere", "session": "bridge-other"})
        sys.path.insert(0, SKILL)
        import board
        with mock.patch.dict(os.environ, self.env):
            frame = board.frame(self.notes, "", "", "bridge-" + self.fid, 40, 6)
        self.assertEqual(len(frame), 6)
        self.assertEqual(frame[0].split()[:2], ["WORKERS", "4"])
        self.assertIn("+2 more", frame[-2])
        self.assertTrue(frame[-1].startswith("OPEN ITEMS"))
        self.assertNotIn("elsewhere", "\n".join(frame))
        self.assertTrue(all(len(l) <= 40 for l in frame))


class GridMathTest(unittest.TestCase):
    """The pure part of the grid: panes per column, and the layout string tmux is given."""

    AREAS = ((193, 104), (154, 104), (120, 50), (200, 50))  # the owner's viewer, another session's window, a small one, a wide short one
    TABLE = {  # workers per column, n = 1..12 (the table in the PR that made the grid aspect-driven)
        (193, 104): [[1], [2], [2, 1], [2, 2], [3, 2], [3, 3], [4, 3], [4, 4], [3, 3, 3], [4, 4, 2], [4, 4, 3], [4, 4, 4]],
        (154, 104): [[1], [2], [3], [2, 2], [3, 2], [3, 3], [4, 3], [4, 4], [5, 4], [5, 5], [6, 5], [6, 6]],
        (120, 50): [[1], [2], [2, 1], [2, 2], [3, 2], [3, 3], [4, 3], [4, 4], [5, 4], [5, 5], [6, 5], [6, 6]],
        (200, 50): [[1], [1, 1], [2, 1], [2, 2], [2, 2, 1], [2, 2, 2], [3, 3, 1], [3, 3, 2], [3, 3, 3], [4, 4, 2], [4, 4, 3], [4, 4, 4]],
    }

    def setUp(self):
        os.environ.setdefault("FAKE_TMUX_STATE", os.devnull)
        sys.path.insert(0, os.path.join(SKILL, "tests"))
        import fake_tmux
        import worker_tmux
        self.fake, self.tm = fake_tmux, worker_tmux

    def size(self, shape, area):
        """(columns, rows) of one worker cell, and how many cells stay empty."""
        cols, rows = len(shape), max(shape)
        return (area[0] - (cols - 1)) / cols, (area[1] - (rows - 1)) / rows, cols * rows - sum(shape)

    def test_the_shape_for_one_to_twelve_workers_in_each_area(self):
        for area, shapes in self.TABLE.items():
            self.assertEqual([self.tm.grid_shape(n, *area) for n in range(1, 13)], shapes, area)

    def test_the_panes_of_a_tall_area_are_never_strips_and_never_stack_five_in_a_column(self):
        # Regression (PR 32): 5 workers in 193x104 were ONE column of 193x20, an aspect of 9.6 columns per row.
        self.assertEqual(self.tm.grid_shape(5, 193, 104), [3, 2])
        for area in ((193, 104), (154, 104)):
            for n in range(1, 13):
                w, h, _ = self.size(self.tm.grid_shape(n, *area), area)
                self.assertTrue(1.4 <= w / h <= 4.7, (area, n, w, h))
        for area in self.AREAS:
            for n in range(1, 9):
                w, h, _ = self.size(self.tm.grid_shape(n, *area), area)
                self.assertLessEqual(w / h, 6, (area, n, w, h))

    def test_a_grid_that_fills_is_preferred_and_the_empty_cells_are_the_last_columns_and_fewer_than_its_rows(self):
        for area in self.AREAS:
            for n in range(1, 25):
                for board in (True, False):
                    shape = self.tm.grid_shape(n, *area, board)
                    self.assertEqual(sum(shape), n)
                    self.assertTrue(all(c == shape[0] for c in shape[:-1]) and 1 <= shape[-1] <= shape[0], (area, n, shape))
        self.assertEqual([self.tm.grid_shape(n, 193, 104) for n in (4, 6, 9, 12)], [[2, 2], [3, 3], [3, 3, 3], [4, 4, 4]])  # they fill: no board
        self.assertEqual(self.tm.grid_shape(5, 200, 50, board=False), [2, 2, 1])  # one more empty cell costs more without a board

    def test_no_pane_is_narrower_than_the_narrowest_and_a_column_is_given_up_only_for_panes_under_eight_rows(self):
        for area in self.AREAS:
            for n in range(1, 13):
                shape = self.tm.grid_shape(n, *area)
                w, h, _ = self.size(shape, area)
                self.assertTrue(w >= self.tm.NARROWEST_COLS or len(shape) == 1, (area, n, w))
                if w < self.tm.MIN_PANE_COLS:  # a narrow pane only where one column fewer would make the panes too short
                    fewer = self.tm.grid_shape(n, area[0] - 2 * self.tm.MIN_PANE_COLS, area[1])
                    self.assertLess(self.size(fewer, area)[1], self.tm.MIN_PANE_ROWS, (area, n, shape, fewer))
        self.assertEqual(self.tm.grid_shape(8, 100, 50), [4, 4])  # right of a 200-column master: 49 columns, not 8 strips of 5 rows

    def test_a_pane_just_under_the_minimum_width_never_beats_a_layout_that_keeps_it(self):
        # Regression: the shortfall was rounded to 0.1, so panes of 55 to 57 columns tied with 58 and the aspect decided.
        self.assertEqual(self.tm.grid_shape(2, 112, 24), [2])  # stacked 112x11, not side by side 55x24
        self.assertEqual(self.tm.grid_shape(2, 117, 24), [1, 1])  # 58 columns each: the aspect decides again
        for width in range(100, 130):
            shape = self.tm.grid_shape(2, width, 24)
            if len(shape) > 1:
                self.assertGreaterEqual((width - 1) // 2, self.tm.MIN_PANE_COLS, (width, shape))

    def test_a_short_window_and_a_narrow_one_never_give_up_a_worker(self):
        self.assertEqual(self.tm.grid_shape(6, 100, 20), [3, 3])  # 2 columns of 49 and 6 rows: the least short
        self.assertEqual(self.tm.grid_shape(4, 100, 5), [2, 2])
        self.assertEqual(self.tm.grid_shape(9, 30, 50), [9])  # a narrow one: one column, shorter panes (all still there)
        self.assertEqual(self.tm.grid_shape(1, 10, 3), [1])
        self.assertEqual(self.tm.grid_shape(7, 200, 20), [2, 2, 2, 1])  # 4 columns of 49 and 9 rows

    def test_the_layout_string_tiles_the_window_with_equal_panes_and_the_anchor_keeps_its_width(self):
        for n in range(1, 17):
            for anchor in (None, "%99"):
                for board in (True, False):
                    width, height = 200, 50
                    shape = self.tm.grid_shape(n, width - (100 if anchor else 0), height, board)
                    spare = max(shape) * len(shape) - n
                    ids = [f"%{i}" for i in range(n)]
                    text = self.tm.grid_layout(width, height, shape, ids, anchor, 99 if anchor else 0, "%98" if board and spare else None)
                    leaves = self.fake.parse_layout(text)  # verifies the checksum too
                    self.assertEqual(len(leaves), n + bool(anchor) + bool(board and spare))
                    taken = set()
                    for x, y, w, h in leaves:
                        cells = {(x + i, y + j) for i in range(w) for j in range(h)}
                        self.assertFalse(taken & cells, (n, anchor))
                        taken |= cells
                    self.assertEqual((max(x + w for x, y, w, h in leaves), max(y + h for x, y, w, h in leaves)), (width, height))
                    if anchor:
                        self.assertEqual(leaves[0], (0, 0, 99, height))
                    grid = leaves[1:] if anchor else leaves
                    widths = {w for x, y, w, h in grid}
                    self.assertLessEqual(max(widths) - min(widths), 1, (n, anchor))
                    start = 0
                    for i, count in enumerate(shape):
                        under = int(bool(board and spare) and i == len(shape) - 1)  # the board's leaf closes the last column
                        column = grid[start:start + count + under]
                        start += count + under
                        heights = [h for x, y, w, h in column]
                        self.assertEqual(sum(heights) + len(column) - 1, height)
                        if not under:
                            self.assertLessEqual(max(heights) - min(heights), 1)
                    if board and spare:  # every worker cell the same size, the board takes what is left
                        sizes = [h for x, y, w, h in grid[:n]]
                        self.assertLessEqual(max(sizes) - min(sizes), 1, (n, sizes))


if __name__ == "__main__":
    unittest.main()
