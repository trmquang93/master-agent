import datetime
import json
import os
import subprocess
import sys
import time
import unittest

from helpers import A, B, C, SKILL, W1, W2, ProjectCase, lines

import bridge_common  # noqa: E402 (helpers puts the skill folder on sys.path)

USER = "local_99999999-0000-0000-0000-000000000000"  # a session no focus knows
FAST = {"BRIDGE_DEBOUNCE": "0"}


class InboxCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()

    def inbox_tool(self, cmd, *args, **kw):
        return self.tool("bridge-inbox.py", cmd, "--notes", self.notes, *args, **kw)

    def two(self):
        a, b = self.create("web", me=A), self.create("ios", me=B)
        self.age(a, 1, attached_minutes=90)  # A attached first: it holds the duty
        self.age(b, 1, attached_minutes=50)
        self.inbox_tool("register", me=A)
        self.inbox_tool("register", me=B)
        return a, b

    def stop(self, who, cwd=None, cli=None, text="done", extra=None, transcript=None):
        """Run the Stop hook as the app does for the session `who`."""
        data = {"session_id": cli or "cli-" + (who or "none")[6:10], "cwd": cwd or self.repo,
                "last_assistant_message": text}
        if transcript:
            data["transcript_path"] = transcript
        return self.tool("bridge-inbox.py", "hook", me=who, cli=data["session_id"], stdin=json.dumps(data),
                         extra_env=extra)

    def bridges(self):
        with open(self.registry) as f:
            return json.load(f)["bridges"]


class RegistryTest(InboxCase):
    def test_second_focus_keeps_first_registered(self):
        a, b = self.two()
        self.assertEqual(sorted(x["focus"] for x in self.bridges()), sorted([a, b]))
        self.assertEqual({x["repo"] for x in self.bridges()}, {self.repo})
        self.inbox_tool("register", me=B)
        self.assertEqual(len(self.bridges()), 2)
        self.inbox_tool("unregister", me=B)
        self.assertEqual([x["focus"] for x in self.bridges()], [a])

    def test_concurrent_registry_writes(self):
        # A large registry keeps each read-modify-write open long enough for writers to collide.
        old = [{"repo": f"/r{i}", "notes": f"/n{i}", "session": "s"} for i in range(20000)]
        with open(self.registry, "w") as f:
            json.dump({"bridges": old}, f)
        mes = [f"local_{i:08d}-0000-0000-0000-000000000000" for i in range(10)]
        for i, me in enumerate(mes):
            self.focus("join", "--new", "--title", f"f{i}", me=me)
        env = {"PATH": os.environ["PATH"], "BRIDGE_REGISTRY": self.registry}
        procs = [subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "bridge-inbox.py"), "register",
                                   "--notes", self.notes], env={**env, "CLAUDE_CODE_HOST_SESSION_ID": me},
                                  stdout=subprocess.DEVNULL) for me in mes]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * 10)
        self.assertEqual(len(self.bridges()), len(old) + 10)

    def test_legacy_entry_is_kept_and_can_be_removed(self):
        with open(self.registry, "w") as f:
            json.dump({"bridges": [{"repo": "/other", "notes": "/other/n", "session": "s"}]}, f)
        a = self.create("web")
        self.inbox_tool("register")
        self.assertEqual(len(self.bridges()), 2)
        self.tool("bridge-inbox.py", "unregister", "--notes", "/other/n", "--legacy", me=None)
        self.assertEqual([x["focus"] for x in self.bridges()], [a])


class HookTest(InboxCase):
    def test_hook_routes_to_owner_only(self):
        a, b = self.two()
        self.focus("own", "--worker", W1, me=B)
        self.stop(W1, text="PR opened")
        self.assertEqual(self.inbox(a), [])
        event, = self.inbox(b)
        self.assertEqual((event["type"], event["host"], event["text"]), ("stop", W1, "PR opened"))

    def test_cli_event_host_is_cli_id_when_only_the_session_id_is_set(self):
        a, _ = self.two()
        self.stop(None, cli="zzzz9999-cli")
        event, = self.inbox(a)
        self.assertEqual((event["type"], event["host"], event["session"]), ("unowned", "cli_zzzz9999-cli", "zzzz9999-cli"))

    def test_a_cli_worker_recorded_as_cli_id_is_routed_as_its_stop(self):
        a, b = self.two()
        self.focus("own", "--worker", "cli_zzzz9999-cli", me=B)
        self.stop(None, cli="zzzz9999-cli", text="PR opened")
        self.assertEqual(self.inbox(a), [])
        event, = self.inbox(b)
        self.assertEqual((event["type"], event["host"], event["text"]), ("stop", "cli_zzzz9999-cli", "PR opened"))

    def test_a_cli_worker_recorded_by_its_raw_session_id_is_still_routed(self):
        # Regression: worker.py recorded `<id>` while the Stop hook reports `cli_<id>`: every stop came as UNOWNED.
        a, b = self.two()
        self.focus("own", "--worker", "zzzz9999-cli", "--name", "old", me=B)
        self.stop(None, cli="zzzz9999-cli", text="PR opened")
        self.assertEqual(self.inbox(a), [])
        event, = self.inbox(b)
        self.assertEqual((event["type"], event["host"], event["text"]), ("stop", "cli_zzzz9999-cli", "PR opened"))

    def test_a_stop_that_beat_a_raw_registration_reaches_the_owner(self):
        a, b = self.two()
        self.stop(None, cli="zzzz9999-cli", text="quick")  # before ownership: the duty focus got it as UNOWNED
        self.assertIn("EARLIER_STOP", self.focus("own", "--worker", "zzzz9999-cli", me=B))
        self.assertEqual([(e["type"], e["text"]) for e in self.inbox(b)], [("stop", "quick")])

    def test_a_worker_that_carries_its_masters_id_as_host_is_dropped(self):
        # Documents the identity leak worker.py scrubs from every pane: the hook takes the worker for a master.
        a, b = self.two()
        self.focus("own", "--worker", "cli_zzzz9999-cli", me=B)
        self.stop(B, cli="zzzz9999-cli", text="lost")
        self.assertEqual(self.inbox(a) + self.inbox(b), [])

    def test_hook_ignores_master_stops(self):
        a, b = self.two()
        self.stop(A)
        self.stop(B)
        self.stop(B, cli="cli-after-clear")  # the CLI id changed, the app id did not
        self.stop(None, cli="cli-bbbb")  # no app id: known by the CLI id
        self.assertEqual(self.inbox(a) + self.inbox(b), [])

    def test_taken_over_master_stays_ignored(self):
        a, b = self.two()
        self.focus("attach", b, "--force", me=C)
        self.stop(B)
        self.assertEqual(self.inbox(a) + self.inbox(b), [])

    def test_a_stop_that_beat_ownership_reaches_the_owner(self):
        a, b = self.two()
        self.stop(W1, text="first")
        self.stop(W1, text="quick")  # both before ownership: the duty focus got them
        out = self.focus("own", "--worker", W1, me=B)
        self.assertIn("EARLIER_STOP", out)
        self.assertEqual([(e["type"], e["text"]) for e in self.inbox(b)], [("stop", "quick")])
        self.focus("own", "--worker", W1, "--pr", "3", me=B)
        self.assertEqual(len(self.inbox(b)), 1)

    def test_the_duty_focus_is_reminded_without_a_second_inbox_line(self):
        a, b = self.two()
        self.stop(W1, text="quick")  # A saw it as UNOWNED and may have passed it over
        out = self.focus("own", "--worker", W1, me=A)
        self.assertIn("EARLIER_STOP", out)
        self.assertIn("quick", out)
        self.assertEqual([e["type"] for e in self.inbox(a)], ["unowned"])
        self.assertNotIn("EARLIER_STOP", self.focus("own", "--worker", W1, "--pr", "3", me=A))

    def test_unowned_stop_goes_to_duty_only(self):
        a, b = self.two()
        self.stop(USER)
        self.assertEqual([e["type"] for e in self.inbox(a)], ["unowned"])
        self.assertEqual(self.inbox(b), [])

    def test_unowned_follows_the_duty(self):
        a, b = self.two()
        self.inbox_tool("unregister", me=A)  # A stopped watching: B takes the duty
        self.stop(USER)
        self.assertEqual((len(self.inbox(a)), len(self.inbox(b))), (0, 1))

    def test_owner_found_by_worktree_when_id_is_not_recorded(self):
        a, b = self.two()
        tree = self.worktree("feat/x")
        self.focus("own", "--worker", W1, "--worktree", tree, me=B)
        self.stop(W2, cwd=os.path.join(tree))
        self.assertEqual((len(self.inbox(a)), self.inbox(b)[0]["type"]), (0, "stop"))

    def test_worker_in_the_shared_checkout_does_not_capture_strangers(self):
        a, b = self.two()
        self.focus("own", "--worker", W1, "--worktree", self.repo, me=B)
        self.stop(USER)
        self.assertEqual((len(self.inbox(a)), len(self.inbox(b))), (1, 0))

    def test_shared_checkout_of_another_repo_does_not_capture_strangers(self):
        a, b = self.two()
        other = os.path.join(self._tmp.name, "docs")
        self.git_init(other)
        self.focus("own", "--worker", W1, "--worktree", other, me=B)
        self.stop(USER, cwd=other)
        self.assertEqual(self.inbox(a) + self.inbox(b), [])

    def test_owned_worker_in_another_repo_is_still_routed(self):
        a, b = self.two()
        other = os.path.join(self._tmp.name, "docs")
        self.git_init(other)
        self.focus("own", "--worker", W1, me=B)
        self.stop(W1, cwd=other)
        self.stop(USER, cwd=other)
        self.assertEqual((len(self.inbox(a)), len(self.inbox(b))), (0, 1))

    def test_nothing_registered_writes_nothing(self):
        a = self.create("web")
        self.stop(USER)
        self.assertEqual(self.inbox(a), [])

    def test_legacy_bridge_is_still_served(self):
        old = os.path.join(self._tmp.name, "old-notes")
        with open(self.registry, "w") as f:
            json.dump({"bridges": [{"repo": self.repo, "notes": old, "session": "cli-old"}]}, f)
        self.stop(USER, text="hello")
        self.stop(C, cli="cli-old")  # the old bridge itself
        with open(os.path.join(old, "state", "inbox.jsonl")) as f:
            self.assertEqual([json.loads(l)["text"] for l in f], ["hello"])

    def test_hook_never_fails(self):
        a, b = self.two()
        self.write("{broken", "focus", a, "focus.json")
        for stdin in ("not json", "", json.dumps({"cwd": self.repo, "session_id": "x"})):
            self.assertEqual(self.tool("bridge-inbox.py", "hook", stdin=stdin, me=USER), "")
        with open(self.registry, "w") as f:
            f.write("{broken")
        self.assertEqual(self.stop(USER), "")


class WatchTest(InboxCase):
    def watch(self, me=B, **kw):
        return self.inbox_tool("watch", "--once", me=me, extra_env=FAST, **kw)

    def test_prints_every_memory_line_and_one_line_per_session(self):
        a, b = self.two()
        self.focus("own", "--worker", W1, me=B)
        self.stop(W1, text="first")
        self.stop(W1, text="second")
        self.memory("add", "--kind", "fact", "one", me=A)
        self.memory("add", "--kind", "decision", "two", me=A)
        out = self.watch()
        self.assertEqual([l[1:] for l in lines(out, "MEMORY")], [[a, "fact", "one"], [a, "decision", "two"]])
        stopped, = lines(out, "STOPPED")
        self.assertEqual((stopped[2], stopped[4]), (W1, "second"))
        self.assertEqual(self.watch(), "")  # the offset moved

    def test_unowned_events_are_labelled(self):
        a, b = self.two()
        self.stop(USER)
        self.assertEqual(len(lines(self.watch(me=A), "UNOWNED")), 1)

    def test_events_from_before_the_first_watch_are_not_lost(self):
        a, b = self.two()
        self.memory("add", "--kind", "fact", "early", me=A)
        self.assertIn("early", self.watch())

    def test_half_written_line_waits(self):
        a, b = self.two()
        self.write('{"type": "memory", "from": "x", "kind": "fact", "text": "whole"}\n{"type": "mem',
                   "focus", b, "state", "inbox.jsonl")
        self.assertEqual(len(lines(self.watch(), "MEMORY")), 1)
        with open(self.path("focus", b, "state", "inbox.jsonl"), "a") as f:
            f.write('ory", "from": "x", "kind": "fact", "text": "rest"}\n')
        self.assertIn("rest", self.watch())

    def test_watching_stamps_the_session_so_pushes_need_no_message(self):
        a, b = self.two()
        self.age(b, 60)
        self.watch()
        self.assertIn("watch", self.record(b)["session"])
        self.assertEqual(lines(self.memory("add", "--kind", "fact", "x", me=A), "NOTIFY"), [])
        self.inbox_tool("unregister", me=B)
        self.assertEqual(len(lines(self.memory("add", "--kind", "fact", "y", me=A), "NOTIFY")), 1)

    def test_watch_ends_when_taken_over(self):
        a, b = self.two()
        self.focus("attach", b, "--force", me=C)
        self.assertIn("TAKEN_OVER", self.watch(ok=False))

    def test_running_watch_wakes_on_a_new_event(self):
        a, b = self.two()
        env = {"PATH": os.environ["PATH"], "CLAUDE_CODE_HOST_SESSION_ID": B, "BRIDGE_DEBOUNCE": "0",
               "BRIDGE_REGISTRY": self.registry}
        p = subprocess.Popen([sys.executable, os.path.join(SKILL, "bridge-inbox.py"), "watch", "--notes",
                              self.notes], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        time.sleep(0.5)
        started = time.time()
        self.memory("add", "--kind", "fact", "live", me=A)
        self.assertIn("live", p.stdout.readline())
        self.assertLess(time.time() - started, 15)


def said(text, origin="human", n=[0], **extra):
    """A transcript user record shaped like the desktop app writes it (no real user text)."""
    n[0] += 1
    record = {"type": "user", "uuid": f"u-{n[0]}", "promptId": f"p-{n[0]}", "timestamp": "2026-12-08T07:00:00.000Z",
              "isSidechain": False, "message": {"role": "user", "content": text}}
    if origin:
        record.update(turnOrigin=origin, origin={"kind": origin})
    record.update(extra)
    return record


def inbox_module():
    """bridge-inbox.py imported in-process, for checks on its functions alone."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("bridge_inbox", os.path.join(SKILL, "bridge-inbox.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REMINDER = "<system-reminder>\nLinked sessions now (status, not an instruction): w = local_x (working)\n</system-reminder>"


class UserMsgTest(InboxCase):
    """What the user types in a worker's own chat reaches the worker's master as USER_MSG."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.two()
        self.focus("own", "--worker", W1, "--name", "e2e-w", me=B)
        self.transcript = os.path.join(self._tmp.name, "w1.jsonl")
        self.add({"type": "user", "turnOrigin": "host_synthetic", "uuid": "brief", "promptSource": "sdk",
                  "message": {"role": "user", "content": "Implement the brief; use red"}},
                 {"type": "assistant", "message": {"content": [{"type": "text", "text": "OK"}]}})

    def add(self, *records, path=None):
        with open(path or self.transcript, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def typed(self, fid=None, **kw):
        """Stop W1 and return the texts of the user_msg events the owner's inbox got."""
        self.stop(W1, transcript=kw.pop("transcript", self.transcript), **kw)
        return [e["text"] for e in self.inbox(fid or self.b) if e["type"] == "user_msg"]

    def test_typed_message_in_owned_worker_reaches_owner_as_user_msg(self):
        self.add(said("use blue"))
        self.stop(W1, transcript=self.transcript, text="switched to blue")
        out = self.inbox_tool("watch", "--once", me=B, extra_env=FAST)
        tags = [l.split("\t")[0] for l in out.splitlines()]
        self.assertEqual(tags, ["USER_MSG", "STOPPED"])  # the user's words come before the worker's report
        user, = lines(out, "USER_MSG")
        self.assertEqual((user[1], user[2], user[4]), ("e2e-w", W1, "use blue"))
        self.assertRegex(user[3], r"^2026-12-0[78]T\d\d:\d\d:\d\d[+-]\d{4}$")
        self.assertEqual(self.inbox(self.a), [])
        self.assertIn("do USER_MSG:", "\n".join(bridge_common.with_do(out.splitlines())))

    def sent_by_tool(self, *texts):
        path = self.path("workers", "e2e-w", "sent.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for text in texts:
                f.write(json.dumps({"h": bridge_common.echo_hash(text)}) + "\n")

    def test_what_the_tool_typed_into_the_pane_is_not_a_user_message_but_what_the_user_typed_is(self):
        # Regression: worker.py types the brief and every `send` into the TTY, so the transcript marks them human
        # and the master got its own words back as USER_MSG.
        self.sent_by_tool("the brief\nline two", "PONG-1")
        self.add(said("<pasted_content id=1>the brief\n   line two</pasted_content>"), said("PONG-1"),
                 said("use blue instead"), said("PONG-1 but the user typed more"))
        self.assertEqual(self.typed(), ["use blue instead", "PONG-1 but the user typed more"])

    T0 = datetime.datetime(2026, 12, 8, 7, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

    def ledger(self, *entries):
        """(text, seconds after 07:00:00Z, or None for an older ledger entry without a time)."""
        path = self.path("workers", "e2e-w", "sent.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for text, after in entries:
                entry = {"h": bridge_common.echo_hash(text)}
                if after is not None:
                    entry["t"] = self.T0 + after
                f.write(json.dumps(entry) + "\n")

    def entries(self):
        with open(self.path("workers", "e2e-w", "sent.jsonl")) as f:
            return [json.loads(l) for l in f]

    def test_the_masters_ok_is_dropped_once_and_a_later_ok_the_user_types_still_arrives(self):
        # Regression: the ledger was a set of hashes: after the master sent "ok", every later "ok" was dropped.
        self.ledger(("ok", 0))
        self.add(said("ok", timestamp="2026-12-08T07:00:04.000Z"))
        self.assertEqual(self.typed(), [])
        self.assertEqual(self.entries(), [])  # used up
        self.add(said("ok", timestamp="2026-12-08T07:30:00.000Z"))
        self.assertEqual(self.typed(), ["ok"])

    def test_one_ledger_entry_covers_one_message_even_when_two_arrive_together(self):
        self.ledger(("continue", 0))
        self.add(said("continue", timestamp="2026-12-08T07:00:02.000Z"),
                 said("continue", timestamp="2026-12-08T07:00:03.000Z"))
        self.assertEqual(self.typed(), ["continue"])

    def test_an_entry_only_covers_a_message_within_ten_minutes_of_it(self):
        sent = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
        path = self.path("workers", "e2e-w", "sent.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(json.dumps({"h": bridge_common.echo_hash("yes"), "t": sent.timestamp()}) + "\n")
        self.add(said("yes", timestamp=(sent + datetime.timedelta(minutes=20)).isoformat()))
        self.assertEqual(self.typed(), ["yes"])
        self.assertEqual(len(self.entries()), 1)  # still there: a late echo of it may come

    def test_an_older_entry_without_a_time_is_used_once_at_any_time(self):
        self.ledger(("PONG-9", None))
        self.add(said("PONG-9", timestamp="2027-01-01T00:00:00.000Z"), said("PONG-9", timestamp="2027-01-01T00:00:05.000Z"))
        self.assertEqual(self.typed(), ["PONG-9"])

    def test_the_ledger_forgets_old_entries_and_keeps_at_most_200(self):
        inbox = inbox_module()
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        os.makedirs(self.path("workers", "e2e-w"), exist_ok=True)
        with open(self.path("workers", "e2e-w", "sent.jsonl"), "w") as f:
            for i in range(300):
                f.write(json.dumps({"h": bridge_common.echo_hash(f"m{i}"), "t": now}) + "\n")
            f.write(json.dumps({"h": bridge_common.echo_hash("ancient"), "t": now - 2 * 86400}) + "\n")
        left = inbox.drop_echoes(self.notes, {"name": "e2e-w"}, [("k1", "", "m299")])
        self.assertEqual(left, [])
        kept = self.entries()
        self.assertEqual(len(kept), 200)
        self.assertNotIn(bridge_common.echo_hash("ancient"), [e["h"] for e in kept])
        self.assertNotIn(bridge_common.echo_hash("m299"), [e["h"] for e in kept])

    def test_without_a_ledger_every_human_message_counts(self):
        self.add(said("PONG-1"))
        self.assertEqual(self.typed(), ["PONG-1"])

    def test_a_ledger_of_another_worker_or_a_broken_one_filters_nothing(self):
        self.sent_by_tool("PONG-1")
        os.rename(self.path("workers", "e2e-w"), self.path("workers", "other"))
        self.add(said("PONG-1"))
        self.assertEqual(self.typed(), ["PONG-1"])
        os.makedirs(self.path("workers", "e2e-w"))
        self.write("not json\n{\n", "workers", "e2e-w", "sent.jsonl")
        self.add(said("again"))
        self.assertEqual(self.typed(), ["PONG-1", "again"])  # (the inbox keeps both stops' messages)

    def test_typed_message_resets_the_ask_sweeps_and_an_away_an_ask_caused(self):
        away = {"on": True, "since": "2026-12-08T00:00:00+00:00", "by_ask": True, "asks": {"i1": 3}}
        self.write(json.dumps(away), "focus", self.b, "state", "away-state.json")
        self.add(said("use blue"))
        self.stop(W1, transcript=self.transcript, text="switched to blue")
        self.inbox_tool("watch", "--once", me=B, extra_env=FAST)
        self.assertEqual(self.data("focus", self.b, "state", "away-state.json"), {"on": False, "asks": {}})

    def test_typed_message_keeps_an_away_a_refused_start_caused_but_resets_ask_sweeps(self):
        away = {"on": True, "since": "2026-12-08T00:00:00+00:00", "by_ask": False, "asks": {"i1": 1}}
        self.write(json.dumps(away), "focus", self.b, "state", "away-state.json")
        self.add(said("use blue"))
        self.stop(W1, transcript=self.transcript, text="switched to blue")
        self.inbox_tool("watch", "--once", me=B, extra_env=FAST)
        self.assertEqual(self.data("focus", self.b, "state", "away-state.json"), dict(away, asks={}))

    def test_no_typed_message_leaves_the_away_state_alone(self):
        away = {"on": True, "since": "2026-12-08T00:00:00+00:00", "by_ask": True, "asks": {"i1": 3}}
        self.write(json.dumps(away), "focus", self.b, "state", "away-state.json")
        self.stop(W1, transcript=self.transcript, text="done")
        self.inbox_tool("watch", "--once", me=B, extra_env=FAST)
        self.assertEqual(self.data("focus", self.b, "state", "away-state.json"), away)

    def test_brief_peer_task_and_side_events_are_not_user_messages(self):
        self.add(said("Another Claude session sent a message: <cross-session-message>go</cross-session-message>",
                      "peer", isMeta=True, promptSource="system"),
                 said("<task-notification>agent done</task-notification>", "task_notification"),
                 said("<side-sessions-event>w finished</side-sessions-event>", "auto_continuation"),
                 said("sdk prompt", "sdk"),
                 {"type": "system", "content": "<task-notification>x</task-notification>"},
                 said([{"type": "tool_result", "tool_use_id": "t", "content": "ok"}], None),
                 said("real"))
        self.assertEqual(self.typed(), ["real"])

    def test_compaction_summary_is_not_a_user_message(self):
        self.add(said("This session is being continued from a previous conversation. Summary: use blue",
                      isCompactSummary=True, isVisibleInTranscriptOnly=True),
                 said("after compact"))
        self.assertEqual(self.typed(), ["after compact"])

    def test_app_reminders_are_stripped_from_a_typed_message(self):
        self.add(said([{"type": "text", "text": REMINDER}, {"type": "text", "text": "use blue"}]),
                 said(REMINDER + "\nfix the header"),
                 said([{"type": "text", "text": REMINDER}]),  # an app note with nothing typed
                 said([{"type": "image", "source": {}}, {"type": "text", "text": "like this"}]),
                 said("<command-message>review</command-message>\n<command-name>/review</command-name>\n"
                      "<command-args>42</command-args>"))
        self.assertEqual(self.typed(), ["use blue", "fix the header", "[image] like this", "/review 42"])

    def test_question_card_answers_count(self):
        self.add(said([{"type": "tool_result", "tool_use_id": "t", "content": "The user answered ..."}], None,
                      toolUseResult={"questions": [{"question": "Which color?"}],
                                     "answers": {"Which color?": "Blue (Recommended)"}}))
        self.assertEqual(self.typed(), ['answered: "Which color?" = "Blue (Recommended)"'])

    def test_unowned_and_master_sessions_record_no_user_msg(self):
        self.add(said("use blue"))
        self.stop(USER, transcript=self.transcript)  # a session nobody owns: the duty focus sees UNOWNED only
        self.stop(B, transcript=self.transcript)  # a master
        self.stop(A, transcript=self.transcript)
        self.assertEqual([e["type"] for e in self.inbox(self.a)], ["unowned"])
        self.assertEqual(self.inbox(self.b), [])

    def test_each_message_once_across_stops_and_clear(self):
        self.add(said("one"))
        self.assertEqual(self.typed(), ["one"])
        self.assertEqual(self.typed(), ["one"])  # a second stop sends nothing again
        self.add(said("two"))
        self.assertEqual(self.typed(), ["one", "two"])
        moved = os.path.join(self._tmp.name, "after-clear.jsonl")  # /clear: a new transcript path
        with open(self.transcript) as src, open(moved, "w") as dst:
            dst.write(src.read())
        three = said("three")
        self.add(three, path=moved)
        self.assertEqual(self.typed(transcript=moved), ["one", "two", "three"])
        with open(moved, "w") as f:  # rewritten shorter: read again from the start, seen ones skipped
            f.write(json.dumps(three) + "\n")
        self.assertEqual(self.typed(transcript=moved), ["one", "two", "three"])

    def test_a_long_history_is_not_sent_again(self):
        self.add(*[said(f"old{i}") for i in range(60)])  # more than the cursor remembers by id
        self.typed()
        self.add(said("new"))
        before = len(self.inbox(self.b))
        self.stop(W1, transcript=self.transcript)
        self.assertEqual([e.get("text") for e in self.inbox(self.b)[before:] if e["type"] == "user_msg"], ["new"])

    def test_long_message_cut_and_many_messages_capped(self):
        self.add(said("x" * 10 + " " + "y" * 400))
        text, = self.typed()
        self.assertEqual((len(text), text[-1]), (300, "…"))
        self.add(*[said(f"m{i}") for i in range(8)])
        self.stop(W1, transcript=self.transcript)
        latest = [e["text"] for e in self.inbox(self.b) if e["type"] == "user_msg"][1:]
        self.assertEqual(latest, ["+3 earlier messages: read the worker's turn", "m3", "m4", "m5", "m6", "m7"])

    def test_headers_flags_and_urls_that_carry_a_secret_are_redacted_in_stopped_lines_too(self):
        text = ('ran curl -H "Authorization: Token s3cr3tTokenValue" and -H "Authorization: abc123zzz" '
                'https://x.test/cb?access_token=Zq81hello9&x=1 --token=hunter2hunter2 --password hunter3hunter3 '
                '-u admin:pa55w0rdvalue')
        self.stop(W1, text=text)
        out = self.inbox_tool("watch", "--once", me=B, extra_env=FAST)
        stopped, = lines(out, "STOPPED")
        for leak in ("s3cr3tTokenValue", "abc123zzz", "Zq81hello9", "hunter2hunter2", "hunter3hunter3", "pa55w0rdvalue"):
            self.assertNotIn(leak, stopped[4])
        self.assertIn("ran curl", stopped[4])

    def test_secret_like_text_is_redacted(self):
        secrets = ["ghp_" + "a1B2" * 9, "AKIA" + "ABCDEFGHIJ234567", "hunter2pass", "sk-ant-" + "Zx9" * 8,
                   "xoxb-1234567890-abcdef", "9f" * 20, "Qm9vZ2xlQXBpS2V5MTIzNDU2Nzg5MGFiY2RlZg",
                   "dbHunter7", "ghTok3n", "oaiK3y", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "s3same",
                   "colonPw9", "S3cretPw", "eyJhbGciOi.payload.sig"]
        typed = (f"push with {secrets[0]} and {secrets[1]}, password={secrets[2]}, key {secrets[3]} "
                 f"slack {secrets[4]} sha {secrets[5]} b64 {secrets[6]} "
                 f"env DB_PASSWORD={secrets[7]} GITHUB_TOKEN={secrets[8]} OPENAI_API_KEY={secrets[9]} "
                 f"AWS_SECRET_ACCESS_KEY={secrets[10]} my password is {secrets[11]} pass: {secrets[12]} "
                 f"auth bearer {secrets[14]} "
                 f"-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY----- ")
        whole = inbox_module().redact(typed)  # all of it: the 300-char cut must not be what hides a secret
        for secret in secrets + ["MIIEowIBAAKCAQEA"]:
            self.assertNotIn(secret, whole)
        self.add(said(typed))
        self.add(said(f"db postgres://admin:{secrets[13]}@db.local/app keep {W2} "
                      f"/Users/x/Library/Application Support/Claude/side-notes"))
        text, url = self.typed()
        with open(self.path("focus", self.b, "state", "inbox.jsonl")) as f:
            raw = f.read()
        for secret in secrets + ["MIIEowIBAAKCAQEA"]:
            self.assertNotIn(secret, raw)
        self.assertIn("password=[redacted]", text)
        self.assertIn("DB_PASSWORD=[redacted]", text)
        self.assertEqual(url, f"db postgres://admin:[redacted]@db.local/app keep {W2} "
                              f"/Users/x/Library/Application Support/Claude/side-notes")  # ids, paths stay

    def test_scan_error_keeps_the_stop_line(self):
        for transcript in (self._tmp.name, os.path.join(self._tmp.name, "missing.jsonl")):  # unreadable
            self.assertEqual(self.stop(W1, transcript=transcript, text="report"), "")
        garbage = os.path.join(self._tmp.name, "garbage.jsonl")
        with open(garbage, "wb") as f:
            f.write(b"\xff\xfe{not json\n[1, 2]\nnull\n\"text\"\n")
        self.assertEqual(self.stop(W1, transcript=garbage, text="report"), "")
        self.write("{broken", "focus", self.b, "state", "user-msg", W1 + ".json")  # corrupt cursor
        self.add(said("still arrives"))
        self.assertEqual(self.typed(), ["still arrives"])
        self.assertEqual([e["type"] for e in self.inbox(self.b)], ["stop", "stop", "stop", "user_msg", "stop"])

    def test_shell_output_is_never_forwarded(self):
        # `! cmd` in the app: one human record holding the command and what it printed.
        self.add(said("<bash-input>cat .env</bash-input><bash-stdout>DB_HOST=x\nAPI_TOKEN_LINE_NOT_REDACTABLE"
                      "</bash-stdout><bash-stderr>warning: printed</bash-stderr>"),
                 said("<local-command-stdout>local output text</local-command-stdout>"),
                 said("<bash-input>ls</bash-input><bash-stdout>half written"))
        self.assertEqual(self.typed(), ["! cat .env", "! ls"])
        with open(self.path("focus", self.b, "state", "inbox.jsonl")) as f:
            raw = f.read()
        for printed in ("DB_HOST", "API_TOKEN_LINE", "warning: printed", "local output", "half written"):
            self.assertNotIn(printed, raw)

    def test_a_huge_turn_is_streamed_and_its_message_kept(self):
        import tracemalloc
        inbox = inbox_module()
        _, cursor = inbox.typed_messages(self.transcript, {})
        tool_output = {"type": "assistant", "message": {"content": [{"type": "text", "text": "z" * 100_000}]}}
        self.add(said("typed before a big turn"), *[tool_output] * 300)  # ~30 MB after the cursor
        tracemalloc.start()
        try:
            found, _ = inbox.typed_messages(self.transcript, cursor)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual([text for _, _, text in found], ["typed before a big turn"])  # not cut off by a cap
        self.assertLess(peak, 5_000_000)  # never the whole delta in memory

    def test_a_moved_worker_does_not_resend(self):
        self.add(said("before the move"))
        self.assertEqual(self.typed(), ["before the move"])
        self.focus("move", "--worker", W1, "--to", self.a, me=B)
        self.add(said("after the move"))
        self.assertEqual(self.typed(fid=self.a), ["after the move"])

    def test_unknown_schema_records_nothing(self):
        self.add(said("typed, but no origin field", None),
                 said([{"type": "text", "text": "[Request interrupted by user]"}], None, rowSource="harness"),
                 said("new kind", "something_new"))
        self.assertEqual(self.typed(), [])

    def test_do_text_present_once(self):
        out = bridge_common.with_do(["USER_MSG\tw\ts\tt\tone", "USER_MSG\tw\ts\tt\ttwo", "STOPPED\tw"])
        self.assertEqual(len([l for l in out if l.startswith("do USER_MSG:")]), 1)


class QuietTest(InboxCase):
    def test_quiet_counts_per_focus(self):
        a, b = self.two()
        self.assertIn("QUIET 1/2", self.inbox_tool("quiet", "yes", me=A))
        self.assertIn("QUIET 1/2", self.inbox_tool("quiet", "yes", me=B))
        self.assertIn("BUSY", self.inbox_tool("quiet", "no", me=B))
        self.assertIn("STOP_WATCH", self.inbox_tool("quiet", "yes", me=A))


if __name__ == "__main__":
    unittest.main()
