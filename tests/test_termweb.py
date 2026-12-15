"""termweb: the web view of the master's iTerm tab. Default suite: no iTerm, no iterm2/websockets package, no network.
Core logic (auth, gate, diffs, keys, hub) runs against tests/fake_iterm.py and tests/fake_tailscale.py; the CLI runs
against tests/fake_termweb_server.py. The real thing is tests/test_real_termweb.py (opt-in)."""
import asyncio
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from helpers import A, SKILL, ProjectCase

import termweb_core as core  # noqa: E402
from fake_iterm import FakeIterm  # noqa: E402

sys.path.insert(0, os.path.join(SKILL, "tests"))
FAKE_TS = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(SKILL, 'tests', 'fake_tailscale.py'))}"


def ts_env(**env):
    """BRIDGE_TAILSCALE value: the fake tailscale with the given FAKE_TS_* variables baked in."""
    sets = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    return f"env {sets} {FAKE_TS}" if sets else FAKE_TS


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def run(coro):
    return asyncio.run(coro)


def drain(client):
    out = []
    while not client.queue.empty():
        out.append(json.loads(client.queue.get_nowait()))
    return out


class BindTest(unittest.TestCase):
    def test_only_a_tailscale_ipv4_is_accepted(self):
        for bad in ("0.0.0.0", "::", "::1", "127.0.0.1", "192.168.1.5", "10.0.0.1", "8.8.8.8", "localhost", "",
                    "100.63.255.255", "100.128.0.0", "fd7a:115c:a1e0::1"):
            with self.subTest(bad=bad):
                with self.assertRaises(core.TermwebError):
                    core.check_bind(bad)
        for good in ("100.64.0.1", "100.93.218.72", "100.127.255.254"):
            self.assertEqual(core.check_bind(good), good)

    def test_no_tailscale_ip_is_an_error_never_a_fallback(self):
        os.environ["BRIDGE_TAILSCALE"] = ts_env(FAKE_TS_DOWN="1")
        self.addCleanup(os.environ.pop, "BRIDGE_TAILSCALE")
        with self.assertRaisesRegex(core.TermwebError, "no Tailscale IPv4"):
            core.tailnet_ip()
        os.environ["BRIDGE_TAILSCALE"] = ts_env(FAKE_TS_IP="100.64.0.9")
        self.assertEqual(core.tailnet_ip(), "100.64.0.9")
        os.environ["BRIDGE_TAILSCALE"] = ts_env(FAKE_TS_IP="192.168.0.4")  # a tailscale that reports a LAN address
        with self.assertRaises(core.TermwebError):
            core.tailnet_ip()

    def test_the_server_refuses_every_other_bind_before_importing_anything(self):
        for bind in ("0.0.0.0", "127.0.0.1", "::", "192.168.1.5", "100.64.0.9"):  # the last is a tailnet IP, not this Mac's
            with self.subTest(bind=bind), tempfile.TemporaryDirectory() as tmp:
                r = subprocess.run([sys.executable, "-I", os.path.join(SKILL, "termweb_server.py"), "--notes", tmp,
                                    "--bind", bind, "--session", "x", "--ctl", os.path.join(tmp, "c.sock")],
                                   capture_output=True, text=True, timeout=20,
                                   env={"PATH": os.environ["PATH"], "BRIDGE_TAILSCALE": ts_env(FAKE_TS_IP="100.64.0.7")})
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertRegex(r.stderr, r"ERROR\trefusing to bind")
                self.assertEqual(os.listdir(tmp), [])


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.auth = core.Auth(self.clock)

    def test_a_code_works_once(self):
        code = self.auth.mint_code()
        cookie = self.auth.redeem(code)
        self.assertTrue(cookie)
        self.assertTrue(self.auth.cookie_ok(cookie))
        self.assertIsNone(self.auth.redeem(code))

    def test_a_code_expires_after_ten_minutes(self):
        code = self.auth.mint_code()
        self.clock.t += core.CODE_TTL_S + 1
        self.assertIsNone(self.auth.redeem(code))

    def test_wrong_inputs_never_work(self):
        self.auth.mint_code()
        for bad in ("", None, "x" * 22, "a"):
            self.assertIsNone(self.auth.redeem(bad))
            self.assertFalse(self.auth.cookie_ok(bad))

    def test_ten_failures_lock_for_a_minute_even_for_the_right_code(self):
        code = self.auth.mint_code()
        for _ in range(core.FAIL_LOCK_AFTER):
            self.auth.redeem("wrong")
        self.assertIsNone(self.auth.redeem(code))
        self.assertTrue(self.auth.locked())
        self.clock.t += core.FAIL_LOCK_S + 1
        self.assertTrue(self.auth.redeem(code))

    def test_fifty_failures_ask_the_server_to_exit(self):
        for _ in range(core.FAIL_EXIT_AFTER):
            self.auth.redeem("wrong")
        self.assertTrue(self.auth.must_exit)

    def test_failures_older_than_a_minute_do_not_count_toward_the_exit(self):
        for _ in range(core.FAIL_EXIT_AFTER - 1):
            self.auth.cookie_ok("stale")
        self.clock.t += core.FAIL_EXIT_WINDOW_S + 1
        for _ in range(core.FAIL_EXIT_AFTER - 1):  # another 49 a minute later: 98 over the life, never 50 in a window
            self.auth.cookie_ok("stale")
        self.assertFalse(self.auth.must_exit)
        self.auth.cookie_ok("stale")  # the 50th inside one window
        self.assertTrue(self.auth.must_exit)
        self.clock.t += core.FAIL_EXIT_WINDOW_S + 1
        self.assertFalse(self.auth.must_exit)

    def test_a_good_login_or_cookie_clears_the_exit_count(self):
        cookie = self.auth.redeem(self.auth.mint_code())
        for _ in range(core.FAIL_EXIT_AFTER - 1):
            self.auth.cookie_ok("stale")
        self.assertEqual(self.auth.fails, core.FAIL_EXIT_AFTER - 1)
        self.assertTrue(self.auth.cookie_ok(cookie))
        self.assertEqual(self.auth.fails, 0)
        self.auth.cookie_ok("stale")  # one more is the 1st, not the 50th
        self.assertFalse(self.auth.must_exit)

    def test_a_good_code_clears_the_exit_count_too(self):
        for _ in range(core.FAIL_LOCK_AFTER - 1):
            self.auth.redeem("wrong")
        self.assertEqual(self.auth.fails, core.FAIL_LOCK_AFTER - 1)
        self.assertTrue(self.auth.redeem(self.auth.mint_code()))
        self.assertEqual(self.auth.fails, 0)

    def test_the_lockout_is_unchanged_inside_the_window_and_a_good_cookie_does_not_lift_it(self):
        cookie = self.auth.redeem(self.auth.mint_code())
        for _ in range(core.FAIL_LOCK_AFTER - 1):
            self.assertIsNone(self.auth.redeem("wrong"))
        self.assertFalse(self.auth.locked())
        self.assertTrue(self.auth.cookie_ok(cookie))  # a success does not reset the lockout count
        self.assertIsNone(self.auth.redeem("wrong"))
        self.assertTrue(self.auth.locked())
        self.clock.t += core.FAIL_LOCK_S + 1
        self.assertFalse(self.auth.locked())

    def test_three_cookies_at_most_and_they_expire(self):
        cookies = [self.auth.redeem(self.auth.mint_code()) for _ in range(4)]
        self.assertFalse(self.auth.cookie_ok(cookies[0]))
        self.assertTrue(all(self.auth.cookie_ok(c) for c in cookies[1:]))
        self.clock.t += core.COOKIE_MAX_AGE_S + 1
        self.assertFalse(self.auth.cookie_ok(cookies[3]))

    def test_secrets_are_held_as_digests_only(self):
        code = self.auth.mint_code()
        cookie = self.auth.redeem(code)
        dump = repr(vars(self.auth))
        self.assertNotIn(code, dump)
        self.assertNotIn(cookie, dump)


class GateTest(unittest.TestCase):
    IP, PORT = "100.64.0.7", 4000

    def setUp(self):
        self.auth = core.Auth()
        self.peers = type("P", (), {"allowed": lambda s, ip: ip != "100.64.0.99"})()
        self.gate = core.Gate(self.IP, self.PORT, self.auth, self.peers, {"/": (b"<html>", "text/html")}, "fake-mac.tail1.ts.net")
        self.host = f"{self.IP}:{self.PORT}"

    def headers(self, **extra):
        h = {"host": self.host}
        h.update(extra)
        return h

    def route(self, path, method="GET", peer="100.64.0.5", **hdr):
        return self.gate.route(method, path, self.headers(**hdr), peer)

    def cookie(self):
        r = self.route("/auth", **{"x-termweb-code": self.auth.mint_code()})
        self.assertEqual(r["status"], 204)
        return re.match(r"tw=([^;]+);", r["headers"]["Set-Cookie"]).group(1)

    def ws(self, cookie, origin=None, host=None, peer="100.64.0.5"):
        h = {"cookie": f"tw={cookie}"}
        if origin is not False:
            h["origin"] = f"http://{self.host}" if origin is None else origin
        if host:
            h["host"] = host
        return self.gate.route("GET", "/ws", {"host": self.host, **h}, peer)

    def test_the_page_is_served_with_hardening_headers(self):
        r = self.route("/")
        self.assertEqual((r["status"], r["body"]), (200, b"<html>"))
        self.assertIn("default-src 'self'", r["headers"]["Content-Security-Policy"])
        self.assertEqual(r["headers"]["Cache-Control"], "no-store")
        self.assertEqual(r["headers"]["X-Frame-Options"], "DENY")
        self.assertEqual(r["headers"]["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.route("/nothing")["status"], 404)

    def test_the_cookie_is_httponly_samesite_strict(self):
        r = self.route("/auth", **{"x-termweb-code": self.auth.mint_code()})
        self.assertRegex(r["headers"]["Set-Cookie"], r"HttpOnly; SameSite=Strict; Path=/")

    def test_a_used_or_wrong_code_is_refused(self):
        code = self.auth.mint_code()
        self.assertEqual(self.route("/auth", **{"x-termweb-code": code})["status"], 204)
        self.assertEqual(self.route("/auth", **{"x-termweb-code": code})["status"], 403)
        self.assertEqual(self.route("/auth", **{"x-termweb-code": "nope"})["status"], 403)
        self.assertEqual(self.route("/auth")["status"], 403)
        self.assertEqual(self.route("/auth?x-termweb-code=" + self.auth.mint_code())["status"], 403)  # a query is no code

    def test_a_good_cookie_origin_and_host_reach_the_websocket(self):
        self.assertEqual(self.ws(self.cookie())["kind"], "ws")

    def test_no_or_bad_cookie_is_refused(self):
        self.assertEqual(self.ws("forged")["status"], 401)
        self.assertEqual(self.route("/ws", origin=f"http://{self.host}")["status"], 401)

    def test_origin_must_be_ours_and_present(self):
        cookie = self.cookie()
        for origin in (False, "", "http://evil.example", f"http://{self.IP}:{self.PORT + 1}", f"https://{self.host}",
                       f"http://{self.host}.evil.example", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.ws(cookie, origin=origin)["status"], 403)
        self.assertEqual(self.ws(cookie, origin=f"http://fake-mac.tail1.ts.net:{self.PORT}", host=f"fake-mac.tail1.ts.net:{self.PORT}")["kind"], "ws")

    def test_host_header_must_be_ours_dns_rebinding(self):
        cookie = self.cookie()
        for host in ("evil.example:4000", f"{self.IP}", "127.0.0.1:4000", ""):
            with self.subTest(host=host):
                self.assertEqual(self.gate.route("GET", "/", {"host": host}, "100.64.0.5")["status"], 403)
                self.assertEqual(self.ws(cookie, host=host or "x")["status"], 403)

    def test_a_peer_that_is_not_ours_gets_nothing(self):
        self.assertEqual(self.gate.route("GET", "/", self.headers(), "100.64.0.99")["status"], 403)
        self.assertEqual(self.gate.route("GET", "/auth", self.headers(**{"x-termweb-code": self.auth.mint_code()}), "100.64.0.99")["status"], 403)

    def test_other_methods_are_refused(self):
        for method in ("POST", "OPTIONS", "PUT"):
            self.assertEqual(self.route("/", method=method)["status"], 405)


class PeerCheckTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.calls = []

    def peers(self, answers, **kw):
        def fake(cmd, **_):
            ip = cmd[-1]
            self.calls.append(ip)
            if ip not in answers:
                return subprocess.CompletedProcess(cmd, 1, "", "no match")
            login, node = answers[ip]
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"Node": {"ComputedName": node, "Name": node + ".x."}, "UserProfile": {"LoginName": login}}), "")
        return core.PeerCheck("me@x", run=fake, clock=self.clock, **kw)

    def test_only_the_same_login_inside_the_tailnet(self):
        peers = self.peers({"100.64.0.2": ("me@x", "iphone-15"), "100.64.0.3": ("other@x", "dev1")})
        self.assertTrue(peers.allowed("100.64.0.2"))
        self.assertFalse(peers.allowed("100.64.0.3"))
        self.assertFalse(peers.allowed("100.64.0.4"))  # whois finds nothing
        self.assertFalse(peers.allowed("127.0.0.1"))
        self.assertFalse(peers.allowed("not an ip"))

    def test_allow_node_narrows_further_and_answers_are_cached_for_a_minute(self):
        peers = self.peers({"100.64.0.2": ("me@x", "iphone-15"), "100.64.0.5": ("me@x", "ipad")}, allow_nodes=["iphone-15"])
        self.assertTrue(peers.allowed("100.64.0.2"))
        self.assertFalse(peers.allowed("100.64.0.5"))
        peers.allowed("100.64.0.2")
        self.assertEqual(self.calls.count("100.64.0.2"), 1)
        self.clock.t += core.PEER_CACHE_S + 1
        peers.allowed("100.64.0.2")
        self.assertEqual(self.calls.count("100.64.0.2"), 2)


class ScreenTest(unittest.TestCase):
    def row(self, text):
        return [[text, None, None, 0]]

    def test_first_update_is_a_snap_then_only_changed_rows(self):
        s = core.ScreenState()
        m = s.update([self.row("a"), self.row("b"), self.row("c")], [0, 0], 80, 3)
        self.assertEqual((m["t"], m["seq"]), ("snap", 1))
        self.assertIsNone(s.update([self.row("a"), self.row("b"), self.row("c")], [0, 0], 80, 3))
        m = s.update([self.row("a"), self.row("B"), self.row("c")], [0, 0], 80, 3)
        self.assertEqual((m["t"], m["seq"], list(m["set"])), ("diff", 2, ["1"]))
        m = s.update([self.row("a"), self.row("B"), self.row("c")], [1, 2], 80, 3)  # only the cursor moved
        self.assertEqual((m["t"], m["set"], m["cursor"]), ("diff", {}, [1, 2]))

    def test_a_grid_change_is_a_new_snap(self):
        s = core.ScreenState()
        s.update([self.row("a")], [0, 0], 80, 1)
        self.assertEqual(s.update([self.row("a")], [0, 0], 100, 1)["t"], "snap")

    def test_runs_merge_trim_and_split_wide_characters(self):
        cells = [("h", 1, None, 0), ("i", 1, None, 0), (" ", None, None, 0), ("x", None, 4, core.BOLD), (" ", None, None, 0), (" ", None, None, 0)]
        self.assertEqual(core.cells_to_runs(cells), [["hi", 1, None, 0], [" ", None, None, 0], ["x", None, 4, 1]])
        cjk = [("a", None, None, 0), ("漢", None, None, 0), ("", None, None, 0), ("b", None, None, 0)]
        self.assertEqual(core.cells_to_runs(cjk), [["a", None, None, 0], ["漢", None, None, core.WIDE], ["b", None, None, 0]])
        emoji = [("\U0001F600", None, None, 0), ("", None, None, 0)]
        self.assertEqual(core.cells_to_runs(emoji)[0][3], core.WIDE)


class UsefulWidthTest(unittest.TestCase):
    """The crop heuristic: tmux fills what its window does not cover with U+00B7 up to the right edge of the iTerm pane."""
    COLS, WINDOW = 374, 79

    def row(self, text):
        return [[text, None, None, 0]]

    def tmux_screen(self, texts, rows=94):
        """texts: content of the first rows inside the 79-column window; every row then ends with `|` and fill to the edge."""
        lines = []
        for i in range(rows):
            body = texts[i] if i < len(texts) else ""
            lines.append(self.row(body.ljust(self.WINDOW - 1)[: self.WINDOW - 1] + "\u2502" + "\u00b7" * (self.COLS - self.WINDOW)))
        return lines

    def test_a_79_column_tmux_window_in_a_374_column_pane_is_cropped_after_the_border(self):
        lines = self.tmux_screen(["claude code", "x" * 78])
        self.assertEqual(core.useful_width(lines, self.COLS), self.WINDOW)

    def test_blank_rows_below_the_window_do_not_hide_the_fill(self):
        lines = self.tmux_screen(["hi"], rows=68) + [[] for _ in range(26)]
        self.assertEqual(core.useful_width(lines, self.COLS), self.WINDOW)

    def test_fill_with_a_wide_character_and_styled_runs_counts_cells(self):
        lines = self.tmux_screen(["a"] * 5)
        lines[0] = [["\u6f22", None, None, core.WIDE], [" " * 76, None, None, 0], ["\u2502", 1, None, 0], ["\u00b7" * 295, 8, None, core.FAINT]]
        self.assertEqual(core.useful_width(lines, self.COLS), self.WINDOW)

    def test_a_middle_dot_inside_text_is_content_not_fill(self):
        lines = [self.row("one \u00b7 two \u00b7 three"), self.row("a \u00b7\u00b7\u00b7\u00b7 b"), self.row("tail \u00b7\u00b7\u00b7\u00b7"), self.row("x")]
        self.assertEqual(core.useful_width(lines, 80), 80)

    def test_a_dot_run_that_stops_before_the_right_edge_is_content(self):
        lines = [self.row("row \u00b7\u00b7\u00b7\u00b7\u00b7\u00b7") for _ in range(10)]
        self.assertEqual(core.useful_width(lines, 80), 80)

    def test_an_empty_screen_keeps_the_full_width(self):
        self.assertEqual(core.useful_width([], 120), 120)
        self.assertEqual(core.useful_width([[] for _ in range(30)], 120), 120)
        self.assertEqual(core.useful_width([self.row("   ") for _ in range(30)], 120), 120)

    def test_fill_on_fewer_than_90_percent_of_the_rows_is_not_cropped(self):
        lines = self.tmux_screen(["a"] * 100, rows=100)
        for i in range(11):  # 89% of the rows have the fill
            lines[i] = self.row("plain text row")
        self.assertEqual(core.useful_width(lines, self.COLS), self.COLS)
        lines[0] = self.tmux_screen(["a"])[0]  # 90%: cropped
        self.assertEqual(core.useful_width(lines, self.COLS), max(self.WINDOW, len("plain text row")))

    def test_two_fill_rows_are_not_enough(self):
        self.assertEqual(core.useful_width(self.tmux_screen(["a"], rows=2), self.COLS), self.COLS)

    def test_a_fill_row_with_text_wider_than_the_window_keeps_that_text(self):
        lines = self.tmux_screen(["a"] * 5)
        lines[3] = self.row("y" * 100 + "\u00b7" * (self.COLS - 100))
        self.assertEqual(core.useful_width(lines, self.COLS), 100)

    def test_the_server_sends_the_crop_in_snaps_and_diffs(self):
        s = core.ScreenState()
        lines = self.tmux_screen(["a"])
        self.assertEqual(s.update(lines, [0, 0], self.COLS, 94)["crop"], self.WINDOW)
        lines = [list(r) for r in lines]
        lines[0] = self.row("b".ljust(self.WINDOW - 1) + "\u2502" + "\u00b7" * (self.COLS - self.WINDOW))
        m = s.update(lines, [0, 0], self.COLS, 94)
        self.assertEqual((m["t"], m["crop"]), ("diff", self.WINDOW))
        plain = [self.row("x")] * 5
        s2 = core.ScreenState()
        self.assertEqual(s2.update(plain, [0, 0], 80, 5)["crop"], 80)

    def test_a_crop_change_alone_is_a_diff(self):
        s = core.ScreenState()
        a = self.tmux_screen(["a"])
        s.update(a, [0, 0], self.COLS, 94)
        self.assertIsNone(s.update(a, [0, 0], self.COLS, 94))
        wide = [list(r) for r in a]
        wide[0] = self.row("z" * 150 + "\u00b7" * (self.COLS - 150))
        m = s.update(wide, [0, 0], self.COLS, 94)
        self.assertEqual((m["t"], m["crop"]), ("diff", 150))


class PageTest(unittest.TestCase):
    """The page must stay pinch-zoomable and carry the size and raw controls."""

    def read(self, name):
        with open(os.path.join(SKILL, name), encoding="utf-8") as fh:
            return fh.read()

    def test_the_page_does_not_block_pinch_zoom(self):
        html = self.read("termweb_page.html")
        meta = re.search(r'<meta name="viewport" content="([^"]*)"', html).group(1)
        self.assertNotIn("user-scalable=no", meta.replace(" ", ""))
        self.assertNotIn("maximum-scale", meta)
        self.assertNotRegex(html, r"touch-action:\s*(none|manipulation)")

    def test_typed_text_is_clipped_by_utf8_bytes_like_the_server(self):
        js = self.read("termweb_page.js")
        self.assertRegex(js, r"d: clipBytes\(text, state\.maxInput\)")
        self.assertIn("TextEncoder", js)
        self.assertNotIn("text.slice(0, state.maxInput)", js)

    def test_the_pane_box_scrolls_inside_itself_and_the_page_never_widens(self):
        html = self.read("termweb_page.html")
        body = re.search(r"\.pbody \{([^}]*)\}", html).group(1)
        self.assertIn("overflow-x:auto", body.replace(" ", ""))
        self.assertIn("-webkit-overflow-scrolling:touch", body.replace(" ", ""))
        self.assertRegex(re.search(r"\.pane \{([^}]*)\}", html).group(1), r"overflow:\s*hidden")
        self.assertRegex(re.search(r"html, body \{([^}]*)\}", html).group(1), r"overflow:\s*hidden")
        self.assertNotIn("100vw", html)
        self.assertRegex(self.read("termweb_page.js"), r"FONT_MIN = 6,")

    @unittest.skipUnless(shutil.which("node"), "node is needed to run the page's label function")
    def test_a_pane_without_a_name_gets_a_pane_n_label(self):
        js = self.read("termweb_page.js")
        fn = re.search(r"function paneLabel\(p\) \{.*?\n  \}\n", js, re.S).group(0)
        script = "const state = {panes: {a: {id: 'a', name: 'work'}, b: {id: 'b', name: ''}, c: {id: 'c', name: ' \\t '}}};\n" + fn + \
                 "console.log(JSON.stringify(['a', 'b', 'c'].map((k) => paneLabel(state.panes[k]))));"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(out.stdout), ["work", "Pane 2", "Pane 3"], out.stderr)
        self.assertIn("paneLabel(p)", js.split("function drawSwitch")[1].split("function onLayout")[0])

    @unittest.skipUnless(shutil.which("node"), "node is needed to run the page's fit function")
    def test_fit_size_makes_the_useful_columns_fill_the_box_width(self):
        js = self.read("termweb_page.js")
        fn = re.search(r"function fitSize\(.*?\n  \}\n", js, re.S).group(0)
        consts = re.search(r"const FONT_MIN = (\d+), FONT_MAX = (\d+),", js)
        floor, cap = int(consts.group(1)), int(consts.group(2))
        cw = 0.602
        cases = {  # name: (box content width px, useful columns) -> expected size
            "phone, a pane that was cropped to 60 columns": (380, 60, 10.52),
            "phone, 116 columns: the floor, the box scrolls sideways": (380, 116, floor),
            "phone, 40 columns: bigger than the old 14px cap": (380, 40, 15.78),
            "tablet, 100 columns": (600, 100, 9.96),
            "wide desktop, 37 columns: the cap": (1200, 37, cap),
            "tiny pane, 10 columns: the cap, not absurd": (380, 10, cap),
        }
        script = fn + "const cases = " + json.dumps(list(cases.values())) + ";" + \
                 f"console.log(JSON.stringify(cases.map(([w, c]) => fitSize(w, c, {cw}, {floor}, {cap}))));"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(out.stdout), [v[2] for v in cases.values()], out.stderr)
        self.assertGreater(cap, 14)  # the old cap left the text small and the right of the box empty
        for (w, c, size), name in zip(cases.values(), cases):
            if floor < size < cap:
                self.assertLessEqual(size * c * cw, w, name)  # never past the edge
                self.assertLess(w - size * c * cw, 1, name)  # and within a pixel of it

    def test_fit_is_the_default_and_the_cell_width_is_measured_not_guessed(self):
        js = self.read("termweb_page.js")
        fit = js.split("function fit(p)")[1].split("function applySnap")[0]
        self.assertIn("fitSize(w, useful(p), cellWidth(), FONT_MIN, FONT_MAX)", fit)
        self.assertIn("p.userFs !== null ? p.userFs", fit)
        self.assertNotIn("FONT_MAX = 14", js)
        self.assertRegex(js, r'"0"\.repeat\(100\)')  # the glyph width comes from a rendered span
        self.assertIn("getBoundingClientRect().width", js.split("function cellWidth")[1].split("function fit(p)")[0])
        self.assertRegex(js, r"fs: 12, bodyW: 0, userFs: prefs\.fs")  # no stored size means Fit
        self.assertIn("ResizeObserver", js)

    @unittest.skipUnless(shutil.which("node"), "node is needed to run the page's reflow function")
    def test_reflow_size_is_whole_cells_that_fill_the_box_inside_the_server_limits(self):
        js = self.read("termweb_page.js")
        fn = re.search(r"function reflowSize\(.*?\n  \}\n", js, re.S).group(0)
        cw, line = 0.602, 1.25
        consts = re.search(r"REFLOW_COLS = (\[[^\]]*\]), REFLOW_ROWS = (\[[^\]]*\])", js)
        cols_lim, rows_lim = json.loads(consts.group(1)), json.loads(consts.group(2))
        self.assertEqual((cols_lim, rows_lim), ([core.REFLOW_COLS[0], core.REFLOW_COLS[1]], [core.REFLOW_ROWS[0], core.REFLOW_ROWS[1]]))
        self.assertEqual(line, float(re.search(r"LINE_EM = ([\d.]+)", js).group(1)))
        cases = {  # name: (box width, box height, font px) -> expected (cols, rows)
            "phone 390x700 at 8px": (374, 560, 8, (77, 56)),
            "phone, bigger text gives fewer columns": (374, 560, 12, (51, 37)),
            "desktop at 12px": (1200, 800, 12, (166, 53)),
            "a box that is a hair short of a whole cell": (4.816 * 50 - 0.01, 10 * 20 - 0.01, 8, (49, 19)),
            "a box that is exactly 50 cells": (4.816 * 50, 10 * 20, 8, (50, 20)),
            "tiny box: the lower limits": (60, 30, 12, (20, 5)),
            "huge box at a tiny font: the upper limits": (9000, 9000, 4, (400, 200)),
        }
        script = fn + "const cases = " + json.dumps([c[:3] for c in cases.values()]) + ";" + \
                 f"console.log(JSON.stringify(cases.map(([w, h, f]) => reflowSize(w, h, f, {cw}, {line}, {json.dumps(cols_lim)}, {json.dumps(rows_lim)}))));"
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        got = json.loads(out.stdout)
        self.assertEqual([(g["cols"], g["rows"]) for g in got], [c[3] for c in cases.values()], out.stderr)
        for (w, h, f, _), g, name in zip(cases.values(), got, cases):
            if cols_lim[0] < g["cols"] < cols_lim[1] and rows_lim[0] < g["rows"] < rows_lim[1]:
                self.assertLessEqual(g["cols"] * f * cw, w + 1e-6, name)  # never past the edge
                self.assertLess(w - g["cols"] * f * cw, f * cw + 1e-6, name)  # within one cell of it
                self.assertLessEqual(g["rows"] * f * line, h + 1e-6, name)
                self.assertLess(h - g["rows"] * f * line, f * line + 1e-6, name)

    def test_reflow_is_off_by_default_opt_in_and_goes_off_with_the_connection(self):
        html, js = self.read("termweb_page.html"), self.read("termweb_page.js")
        button = re.search(r'<button id="reflow"([^>]*)>([^<]*)</button>', html)
        self.assertEqual(button.group(2), "Reflow")
        self.assertIn("disabled", button.group(1))  # until the server says it is in write mode
        self.assertRegex(js, r"reflow: false, reflowSent: null")  # nothing is asked of the server on load
        self.assertIn('state.reflow ? "Reflow on" : "Reflow"', js)  # the label shows the state
        self.assertIn('$("reflow").disabled = state.mode !== "write"', js)
        self.assertIn('send({ t: "reflow", off: true })', js)  # turning it off tells the server to restore
        close = js.split("ws.onclose")[1].split("setStatus(\"reconnecting\")")[0]
        self.assertIn("state.reflow = false", close)  # a new connection never starts with a resized pane
        self.assertIn("setReflow(!state.reflow)", js)
        self.assertEqual(len(re.findall(r'send\(\{ t: "reflow", p:', js)), 1)  # the only place a size is sent, behind state.reflow
        self.assertIn("if (!state.reflow", js.split("function sendReflow")[1].split("function setReflow")[0])

    def test_a_refused_size_is_not_remembered_as_sent(self):
        js = self.read("termweb_page.js")
        err = js.split('case "err":')[1].split("break;")[0]
        self.assertIn("state.reflowSent = null", err)  # the next debounce sends that grid again

    def test_reflow_waits_300_ms_and_follows_box_text_size_and_pane_changes(self):
        js = self.read("termweb_page.js")
        self.assertRegex(js, r"REFLOW_WAIT_MS = 300")
        self.assertIn("setTimeout(sendReflow, REFLOW_WAIT_MS)", js)
        fit = js.split("function fit(p)")[1].split("function reflowSoon")[0]
        self.assertIn("reflowSoon()", fit)  # fit runs on every size, A-/A+, layout and window change of the selected pane
        self.assertIn("else if (p.id === state.sel) reflowSoon()", js)  # the box got taller or shorter
        self.assertIn("last.p === p.id && last.cols === g.cols && last.rows === g.rows", js)  # no repeat of the same grid, a new pane always sends

    def test_the_bar_has_size_fit_and_raw_buttons(self):
        html = self.read("termweb_page.html")
        for ident in ("fsdown", "fsup", "fsfit", "raw"):
            self.assertIn(f'id="{ident}"', html)


class KeysTest(unittest.TestCase):
    def test_key_map(self):
        self.assertEqual(core.key_bytes("enter"), "\r")
        self.assertEqual(core.key_bytes("ctrl-c"), "\x03")
        self.assertEqual(core.key_bytes("ctrl-d"), "\x04")
        self.assertEqual(core.key_bytes("esc"), "\x1b")
        self.assertEqual(core.key_bytes("up"), "\x1b[A")
        self.assertEqual(core.key_bytes("shift-tab"), "\x1b[Z")
        for bad in ("ctrl-1", "ctrl-C", "f13", "", None, "ctrl-ab", ["enter"], 5, {"a": 1}, True):
            self.assertIsNone(core.key_bytes(bad))

    def test_paste_sanitiser(self):
        self.assertEqual(core.sanitize_paste("a\x1b[31mb\x00c\x03d\r\ne\tf\x7f"), "a[31mbcd\nef".replace("ef", "e\tf"))
        self.assertEqual(len(core.sanitize_paste("x" * 100000)), core.PASTE_MAX)
        self.assertEqual(core.sanitize_paste("line1\nline2\nline3"), "line1\nline2\nline3")

    def test_the_paste_limit_counts_bytes_like_the_frame_limit(self):
        for text, width in (("ễ", 3), ("日", 3), ("😀", 4), ("é", 2)):
            with self.subTest(char=text):
                cut = core.sanitize_paste(text * 30000)
                self.assertLessEqual(len(cut.encode()), core.PASTE_MAX)
                self.assertGreater(len(cut.encode()), core.PASTE_MAX - width)  # as much as fits, whole characters only
                self.assertEqual(len(cut), core.PASTE_MAX // width)
        short = "ễ" * 1000
        self.assertEqual(core.sanitize_paste(short), short)


class ServerGlueTest(unittest.TestCase):
    """termweb_server.py without iterm2 or websockets: the request hook and the bind check, driven by fakes."""
    IP, PORT = "100.64.0.7", 4000

    @classmethod
    def setUpClass(cls):
        import termweb_server
        cls.server = termweb_server

    def setUp(self):
        self.logged = []
        self.auth = core.Auth()
        peers = type("P", (), {"allowed": lambda s, ip: ip != "100.64.0.99"})()
        gate = core.Gate(self.IP, self.PORT, self.auth, peers, {"/": (b"<html>", "text/html")}, "fake-mac.tail1.ts.net")
        self.hook = self.server.make_process_request({"g": gate}, lambda *a, **k: self.logged.append(a))
        self.host = f"{self.IP}:{self.PORT}"

    def call(self, path, peer="100.64.0.5", method="GET", **hdr):
        class Resp:
            def __init__(self, status, body):
                self.status, self.body, self.headers = int(status), body, {}

        class Conn:
            remote_address = (peer, 5555)
            respond = staticmethod(lambda status, body: Resp(status, body))

        request = type("R", (), {"method": method, "path": path, "headers": {"host": self.host, **hdr}})()
        return asyncio.run(self.hook(Conn(), request))

    def test_a_websocket_is_let_through_only_with_a_good_cookie_origin_host_and_peer(self):
        cookie = self.auth.redeem(self.auth.mint_code())
        good = {"cookie": f"tw={cookie}", "origin": f"http://{self.host}"}
        self.assertIsNone(self.call("/ws", **good))
        self.assertEqual(self.call("/ws", origin=good["origin"]).status, 401)  # no cookie
        self.assertEqual(self.call("/ws", cookie="tw=wrong", origin=good["origin"]).status, 401)
        self.assertEqual(self.call("/ws", cookie=good["cookie"]).status, 403)  # no Origin
        self.assertEqual(self.call("/ws", peer="100.64.0.99", **good).status, 403)  # a peer that is not ours
        self.assertEqual(self.call("/ws", method="POST", **good).status, 405)
        self.assertTrue(any(entry[0] == "denied" for entry in self.logged))

    def test_pages_and_the_login_go_through_the_gate_with_its_headers(self):
        page = self.call("/")
        self.assertEqual(page.status, 200)
        self.assertEqual(page.body, "<html>")
        self.assertIn("Content-Security-Policy", page.headers)
        self.assertEqual(self.call("/auth", **{"x-termweb-code": "wrong"}).status, 403)
        ok = self.call("/auth", **{"x-termweb-code": self.auth.mint_code()})
        self.assertEqual(ok.status, 204)
        self.assertIn("HttpOnly", ok.headers["Set-Cookie"])
        self.assertTrue(any(entry[0] == "auth_ok" for entry in self.logged))
        self.assertEqual(self.call("/nope").status, 404)

    def test_a_request_whose_headers_cannot_be_read_is_a_400(self):
        class Bad:
            method, path = "GET", "/ws"
            headers = property(lambda s: 1 / 0)

        class Conn:
            remote_address = ("100.64.0.5", 1)
            respond = staticmethod(lambda status, body: int(status))

        self.assertEqual(asyncio.run(self.hook(Conn(), Bad())), 400)

    # ---- the bind check

    class FakeServer:
        def __init__(self, hosts):
            self.sockets = [type("S", (), {"getsockname": lambda s, h=h: (h, 4000)})() for h in hosts]
            self.closed = False

        def close(self):
            self.closed = True

    def listen(self, bind, reports=None):
        """Run listen() with a fake websockets.serve; `reports` is the host the fake socket claims (default: the one asked)."""
        calls, made = [], []

        async def serve(handler, host, port, **kw):
            calls.append((host, port, kw))
            made.append(self.FakeServer([reports or host]))
            return made[0]

        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                result = asyncio.run(self.server.listen(serve, None, self.hook, bind))
        except SystemExit as e:
            return calls, made, e.code, err.getvalue()
        return calls, made, result, err.getvalue()

    def test_the_listener_asks_for_exactly_the_given_tailscale_address_and_our_hook(self):
        calls, made, result, _ = self.listen(self.IP)
        self.assertIs(result, made[0])
        self.assertFalse(made[0].closed)
        self.assertEqual([c[:2] for c in calls], [(self.IP, 0)])
        self.assertIs(calls[0][2]["process_request"], self.hook)
        self.assertEqual(calls[0][2]["max_size"], core.FRAME_MAX)

    def test_a_listener_bound_anywhere_else_is_closed_and_refused(self):
        for actual in ("0.0.0.0", "127.0.0.1", "::", "192.168.1.5"):
            with self.subTest(bound=actual):
                calls, made, code, err = self.listen(self.IP, reports=actual)
                self.assertEqual(code, 2)
                self.assertTrue(made[0].closed)
                self.assertIn("refusing to run", err)

    def test_a_listener_that_got_an_extra_socket_is_refused_too(self):
        async def serve(handler, host, port, **kw):
            self.extra = self.FakeServer([host, "0.0.0.0"])
            return self.extra

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            asyncio.run(self.server.listen(serve, None, self.hook, self.IP))
        self.assertTrue(self.extra.closed)


class Node:
    """A Splitter / Session stand-in for reflow_plan and ItermApi."""

    def __init__(self, sid=None, children=(), vertical=True, size=(80, 24)):
        if sid:
            self.session_id = sid
            self.grid_size = type("G", (), {"width": size[0], "height": size[1]})()
            self.preferred_size = type("G", (), {"width": size[0], "height": size[1]})()  # iterm2: defaults to the grid size
        self.children, self.vertical = list(children), vertical


class ReflowPlanTest(unittest.TestCase):
    def tree(self):
        self.left, self.top, self.bottom = Node("L"), Node("T"), Node("B")
        self.right = Node(children=[self.top, self.bottom], vertical=False)  # stacked
        return Node(children=[self.left, self.right], vertical=True)  # side by side

    def test_the_resized_pane_gets_the_grid_and_the_rest_keep_their_original_size(self):
        plan = core.reflow_plan(self.tree(), {"L": (39, 21), "T": (39, 10), "B": (39, 10)}, "T", 100, 30)
        self.assertEqual(plan, {"L": (39, 21), "T": (100, 30), "B": (100, 10)})  # B shares T's column, so its width

    def test_a_pane_beside_the_resized_one_keeps_its_width_and_height(self):
        plan = core.reflow_plan(self.tree(), {"L": (39, 21), "T": (39, 10), "B": (39, 10)}, "L", 60, 30)
        self.assertEqual(plan, {"L": (60, 30), "T": (39, 10), "B": (39, 10)})  # a neighbouring column is its own width

    def test_the_originals_are_not_changed_and_a_single_pane_works(self):
        originals = {"L": (39, 21)}
        self.assertEqual(core.reflow_plan(Node("L"), originals, "L", 120, 50), {"L": (120, 50)})
        self.assertEqual(originals, {"L": (39, 21)})


class ItermApiResizeTest(unittest.TestCase):
    """ItermApi.resize / restore against a fake iterm2 module: the originals are taken before the first resize only,
    saved to the state, and put back exactly."""

    @classmethod
    def setUpClass(cls):
        import termweb_server
        cls.server = termweb_server

    def setUp(self):
        self.layouts = []
        outer = self

        class Size:
            def __init__(self, width, height):
                self.width, self.height = width, height

        class Tab:
            tab_id = "tab1"

            def __init__(self):
                self.left, self.top, self.bottom = Node("L", size=(39, 21)), Node("T", size=(39, 10)), Node("B", size=(39, 10))
                self.root = Node(children=[self.left, Node(children=[self.top, self.bottom], vertical=False)])
                self.all_sessions = [self.left, self.top, self.bottom]

            async def async_update_layout(self):
                outer.layouts.append({s.session_id: (s.preferred_size.width, s.preferred_size.height) for s in self.all_sessions})

        class App:
            async def async_refresh(self):
                pass

        self.tab = Tab()
        self.app = App()
        self.app.get_tab_by_id = lambda tid: self.tab if tid == "tab1" else None
        self.iterm2 = type("M", (), {"Size": Size})()
        self.api = self.server.ItermApi(self.iterm2, None, self.app, "tab1")
        self.saved = []
        self.api.persist = lambda tab_id, originals: self.saved.append((tab_id, dict(originals)))

    def test_the_first_resize_remembers_every_pane_and_a_second_does_not_overwrite_them(self):
        run(self.api.resize("T", 100, 30))
        self.assertEqual(self.saved[-1], ("tab1", {"L": (39, 21), "T": (39, 10), "B": (39, 10)}))
        self.assertEqual(self.layouts[-1], {"L": (39, 21), "T": (100, 30), "B": (100, 10)})
        for s in self.tab.all_sessions:  # iTerm now reports the resized grid
            s.grid_size = type("G", (), {"width": 100, "height": 30})()
        run(self.api.resize("L", 60, 25))  # the user switched pane: the first pane goes back, in the same layout change
        self.assertEqual(self.layouts[-1], {"L": (60, 25), "T": (39, 10), "B": (39, 10)})
        self.assertEqual(self.saved[-1][1], {"L": (39, 21), "T": (39, 10), "B": (39, 10)})

    def test_restore_puts_every_pane_back_once_and_forgets_the_sizes(self):
        run(self.api.resize("T", 100, 30))
        run(self.api.restore())
        self.assertEqual(self.layouts[-1], {"L": (39, 21), "T": (39, 10), "B": (39, 10)})
        self.assertEqual(self.saved[-1], ("tab1", {}))  # the state file no longer holds sizes
        count = len(self.layouts)
        run(self.api.restore())
        self.assertEqual(len(self.layouts), count)  # nothing resized: nothing to do

    def test_a_pane_that_is_not_in_the_tab_is_never_resized(self):
        run(self.api.resize("FOREIGN", 100, 30))
        self.assertEqual((self.layouts, self.saved), ([], []))

    def test_apply_sizes_skips_panes_that_are_gone_and_a_tab_that_is_gone(self):
        run(self.server.apply_sizes(self.iterm2, self.app, "tab1", {"L": [39, 21], "GONE": [10, 10]}))
        self.assertEqual(self.layouts[-1]["L"], (39, 21))
        self.assertNotIn("GONE", self.layouts[-1])
        run(self.server.apply_sizes(self.iterm2, self.app, "nope", {"L": [1, 1]}))
        self.assertEqual(len(self.layouts), 1)


class LifetimeTest(unittest.TestCase):
    def test_idle_max_and_lost(self):
        clock = Clock()
        life = core.Lifetime(clock=clock)
        self.assertIsNone(life.expired())
        clock.t += core.IDLE_S + 1
        self.assertEqual(life.expired(), "idle: nobody connected")
        life.joined()
        self.assertIsNone(life.expired())  # a connected client keeps it alive
        self.assertIsNone(life.idle_left())
        life.left()
        self.assertEqual(life.idle_left(), core.IDLE_S)
        clock.t += core.MAX_LIFE_S
        self.assertEqual(life.expired(), "max lifetime reached")
        life = core.Lifetime(clock=clock)
        life.joined()
        life.iterm(False)
        clock.t += core.LOST_S + 1
        self.assertEqual(life.expired(), "iTerm connection lost")


class FilesTest(ProjectCase):
    def test_state_and_log_are_private_and_hold_no_secret(self):
        auth = core.Auth()
        code = auth.mint_code()
        cookie = auth.redeem(code)
        state_dir = self.path("state")
        log = core.Log(os.path.join(state_dir, "termweb.log"))
        core.write_state(os.path.join(state_dir, "termweb.json"), {"pid": 1, "ip": "100.64.0.7", "port": 1, "mode": "read-only"})
        log("start", "100.64.0.7", note="read-only")
        log("connect", "100.64.0.5", 1)
        log("denied", code)  # a caller's mistake: not an IP, so it is replaced
        log("auth_ok", "100.64.0.5", cookie)  # not an int
        log("whatever " + cookie, "100.64.0.5", note=code)
        for name in os.listdir(state_dir):
            path = os.path.join(state_dir, name)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, name)
            text = open(path).read()
            self.assertNotIn(code, text)
            self.assertNotIn(cookie, text)

    def path(self, *p):
        return os.path.join(self.notes, *p)


class HubTest(unittest.TestCase):
    def serve(self, body, write=False, panes=("A", "B")):
        async def main():
            api = FakeIterm(panes)
            hub = core.Hub(api, write=write, interval=0.01, tab_label="t")
            await hub.start()
            try:
                await body(api, hub)
            finally:
                await hub.stop()
        run(main())

    async def settle(self, n=6):
        for _ in range(n):
            await asyncio.sleep(0.02)

    def test_a_new_client_gets_mode_layout_and_a_snap_per_pane(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            kinds = [(m["t"], m.get("p")) for m in drain(client)]
            self.assertEqual(kinds[0], ("hello", None))
            self.assertEqual(kinds[1], ("layout", None))
            self.assertEqual(sorted(k for k in kinds[2:]), [("snap", "A"), ("snap", "B")])
        self.serve(body)

    def test_a_screen_change_goes_out_as_a_diff_of_that_row(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            api.set_text("A", "hello A", "second line")
            await self.settle()
            drain(client)
            api.set_text("A", "hello A", "changed")
            await self.settle()
            diff = [m for m in drain(client) if m["t"] == "diff"]
            self.assertEqual(len(diff), 1)
            self.assertEqual((diff[0]["p"], list(diff[0]["set"])), ("A", ["1"]))
        self.serve(body)

    def test_read_only_server_refuses_all_input_whatever_the_page_sends(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            self.assertEqual(drain(client)[0]["mode"], "read-only")
            for frame in ({"t": "in", "p": "A", "d": "rm -rf x\r"}, {"t": "key", "p": "A", "k": "enter"},
                          {"t": "key", "p": "A", "k": "ctrl-c"}, {"t": "in", "p": "A", "d": "x", "write": True}):
                await hub.on_message(client, json.dumps(frame))
            errs = [m for m in drain(client) if m["t"] == "err"]
            self.assertEqual(len(errs), 4)
            self.assertTrue(all("read-only" in m["m"] for m in errs))
            self.assertEqual(api.sent, [])
        self.serve(body, write=False)

    # ---- reflow

    def test_read_only_server_refuses_reflow_like_typing(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for frame in ({"t": "reflow", "p": "A", "cols": 120, "rows": 40}, {"t": "reflow", "off": True}):
                await hub.on_message(client, json.dumps(frame))
            errs = drain(client)
            self.assertEqual([m["t"] for m in errs], ["err", "err"])
            self.assertTrue(all("read-only: this view was started without --write" == m["m"] for m in errs))
            self.assertEqual((api.resized, api.restored), ([], []))
            self.assertFalse(client.reflowed)
        self.serve(body, write=False)

    def test_reflow_sizes_are_clamped_and_bad_ones_refused(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for cols, rows in ((5, 1), (9999, 100000), (120, 40), (20, 5), (400, 200)):
                await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": cols, "rows": rows}))
                client.bucket.tokens = 50
            self.assertEqual(api.resized, [("A", 20, 5), ("A", 400, 200), ("A", 120, 40), ("A", 20, 5), ("A", 400, 200)])
            self.assertEqual(drain(client), [])
            api.resized.clear()
            for frame in ({"t": "reflow", "p": "A", "cols": "80", "rows": 24}, {"t": "reflow", "p": "A", "cols": 80},
                          {"t": "reflow", "p": "A", "cols": True, "rows": 24}, {"t": "reflow", "p": "A", "cols": 80.5, "rows": 24},
                          {"t": "reflow", "p": "FOREIGN", "cols": 80, "rows": 24}, {"t": "reflow", "cols": 80, "rows": 24},
                          {"t": "reflow", "p": "A", "off": 1}):
                await hub.on_message(client, json.dumps(frame))
            self.assertEqual(api.resized, [])
            self.assertEqual([m["m"] for m in drain(client)], ["bad size", "bad size", "bad size", "bad size", "unknown pane", "unknown pane", "bad size"])
        self.serve(body, write=True)

    def test_reflow_is_rate_limited_like_input(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for i in range(core.INPUT_PER_S + 10):
                await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": 100 + i % 5, "rows": 30}))
            self.assertLessEqual(len(api.resized), core.INPUT_PER_S + 1)
            self.assertTrue(any(m["m"] == "too fast" for m in drain(client)))
        self.serve(body, write=True)

    def test_reflow_off_is_never_rate_limited_but_a_size_still_is(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": 120, "rows": 40}))
            client.bucket.tokens = 0  # an empty bucket
            await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": 100, "rows": 30}))
            self.assertEqual([m["m"] for m in drain(client)], ["too fast"])
            await hub.on_message(client, json.dumps({"t": "reflow", "off": True}))
            self.assertEqual(drain(client), [])  # no error: the page shows Reflow off and the pane really is put back
            self.assertFalse(client.reflowed)
            self.assertEqual(api.restored, [{"A": (80, 24)}])
        self.serve(body, write=True)

    def test_turning_reflow_off_restores_the_original_sizes(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": 120, "rows": 40}))
            self.assertTrue(client.reflowed)
            self.assertEqual(api.restored, [])
            await hub.on_message(client, json.dumps({"t": "reflow", "off": True}))
            self.assertFalse(client.reflowed)
            self.assertEqual(api.restored, [{"A": (80, 24)}])
            await hub.on_message(client, json.dumps({"t": "reflow", "off": True}))  # off again: nothing to undo
            self.assertEqual(len(api.restored), 1)
        self.serve(body, write=True)

    def test_a_disconnect_restores_but_only_when_no_other_page_still_has_reflow_on(self):
        async def body(api, hub):
            await self.settle()
            first, second = hub.add_client(), hub.add_client()
            await hub.on_message(first, json.dumps({"t": "reflow", "p": "A", "cols": 120, "rows": 40}))
            await hub.on_message(second, json.dumps({"t": "reflow", "p": "B", "cols": 100, "rows": 30}))
            hub.remove_client(second)
            await hub.release(second)
            self.assertEqual(api.restored, [])  # the first page's resize is still wanted
            hub.remove_client(first)
            await hub.release(first)
            self.assertEqual(len(api.restored), 1)
            third = hub.add_client()
            hub.remove_client(third)
            await hub.release(third)  # a page that never reflowed restores nothing
            self.assertEqual(len(api.restored), 1)
        self.serve(body, write=True)

    def test_a_server_stop_restores_whatever_is_still_resized(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            await hub.on_message(client, json.dumps({"t": "reflow", "p": "A", "cols": 120, "rows": 40}))
            await hub.shutdown()
            self.assertEqual(api.restored, [{"A": (80, 24)}])
        self.serve(body, write=True)

    def test_write_server_delivers_text_and_keys_to_the_named_pane_only(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            self.assertEqual(drain(client)[0]["mode"], "write")
            await hub.on_message(client, json.dumps({"t": "in", "p": "B", "d": "echo hi"}))
            await hub.on_message(client, json.dumps({"t": "key", "p": "B", "k": "enter"}))
            await hub.on_message(client, json.dumps({"t": "key", "p": "B", "k": "ctrl-c"}))
            await hub.on_message(client, json.dumps({"t": "key", "p": "B", "k": "ctrl-d"}))
            await hub.on_message(client, json.dumps({"t": "key", "p": "B", "k": "up"}))
            self.assertEqual(api.sent, [("B", "echo hi"), ("B", "\r"), ("B", "\x03"), ("B", "\x04"), ("B", "\x1b[A")])
        self.serve(body, write=True)

    def test_a_multiline_paste_is_one_send_with_control_codes_removed(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            await hub.on_message(client, json.dumps({"t": "in", "p": "A", "d": "one\ntwo\x1b[2J\nthree"}))
            self.assertEqual(api.sent, [("A", "one\ntwo[2J\nthree")])
        self.serve(body, write=True)

    def test_unknown_foreign_or_malformed_input_is_refused_even_in_write_mode(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for raw in ('{"t":"in","p":"FOREIGN","d":"x"}', '{"t":"in","d":"x"}', '{"t":"in","p":["A"],"d":"x"}', "not json",
                        "[1]", '{"t":"in","p":"A","d":5}', '{"t":"key","p":"A","k":"ctrl-1"}', '{"t":"nope","p":"A"}'):
                await hub.on_message(client, raw)
            self.assertEqual(api.sent, [])
            self.assertTrue(all(m["t"] == "err" for m in drain(client)))
        self.serve(body, write=True)

    def test_input_is_rate_limited(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for _ in range(core.INPUT_PER_S + 30):
                await hub.on_message(client, json.dumps({"t": "key", "p": "A", "k": "down"}))
            self.assertLessEqual(len(api.sent), core.INPUT_PER_S + 3)
            self.assertGreaterEqual(len(api.sent), core.INPUT_PER_S - 1)
            self.assertTrue(any(m.get("m") == "too fast" for m in drain(client)))
        self.serve(body, write=True)

    def test_a_frame_is_capped_at_64_kb(self):
        self.assertLessEqual(core.PASTE_MAX, core.FRAME_MAX)
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            await hub.on_message(client, json.dumps({"t": "in", "p": "A", "d": "y" * 100000}))
            self.assertEqual(len(api.sent[0][1]), core.PASTE_MAX)
        self.serve(body, write=True)

    def test_a_wide_character_paste_is_cut_by_bytes_and_fits_one_frame(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            frame = json.dumps({"t": "in", "p": "A", "d": "ễ" * 30000}, ensure_ascii=False)  # 30k chars = 90 KB
            await hub.on_message(client, frame)
            sent = api.sent[0][1]
            self.assertLessEqual(len(sent.encode()), core.PASTE_MAX)
            self.assertLessEqual(len(json.dumps({"t": "in", "p": "A", "d": sent}, ensure_ascii=False).encode()), core.FRAME_MAX)
        self.serve(body, write=True)

    def test_a_key_frame_whose_name_is_not_a_string_gets_the_normal_error(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            for k in (["enter"], 5, {"a": 1}, None, True):
                await hub.on_message(client, json.dumps({"t": "key", "p": "A", "k": k}))
            errors = [m for m in drain(client) if m.get("t") == "err"]
            self.assertEqual([m["m"] for m in errors], ["nothing to send"] * 5)
            self.assertEqual(api.sent, [])
            await hub.on_message(client, json.dumps({"t": "key", "p": "A", "k": "enter"}))  # still works afterwards
            self.assertEqual(api.sent[-1][1], "\r")
        self.serve(body, write=True)

    def test_a_new_pane_a_closed_pane_and_a_closed_tab(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            api.add_pane("C")
            await self.settle()
            got = drain(client)
            self.assertIn("C", [m for m in got if m["t"] == "layout"][0]["panes"])
            self.assertIn("C", api.watched)
            self.assertTrue(any(m["t"] == "snap" and m["p"] == "C" for m in got))
            api.remove_pane("B")
            await self.settle()
            got = drain(client)
            self.assertIn({"t": "gone", "p": "B"}, got)
            self.assertNotIn("B", api.watched)
            await hub.on_message(client, json.dumps({"t": "in", "p": "B", "d": "x"}))  # closed pane: refused
            self.assertEqual(drain(client)[0]["t"], "err")
            api.close_tab()
            await self.settle()
            self.assertIn({"t": "end"}, drain(client))
            self.assertTrue(hub.ended)
        self.serve(body, write=True)

    def test_at_most_two_clients(self):
        async def body(api, hub):
            self.assertTrue(hub.add_client() and hub.add_client())
            self.assertIsNone(hub.add_client())
        self.serve(body)

    def test_history_comes_in_chunks_with_a_total_cap(self):
        async def body(api, hub):
            await self.settle()
            client = hub.add_client()
            drain(client)
            await hub.on_message(client, json.dumps({"t": "hist", "p": "A"}))
            first = drain(client)[0]
            self.assertEqual((first["start"], len(first["lines"]), first["total"]), (700, core.HIST_CHUNK, 1200))
            await hub.on_message(client, json.dumps({"t": "hist", "p": "A", "end": 700}))
            self.assertEqual(drain(client)[0]["start"], 200)
            for _ in range(12):
                await hub.on_message(client, json.dumps({"t": "hist", "p": "A"}))
            self.assertTrue(any(m["t"] == "err" for m in drain(client)))
        self.serve(body)

    def test_nothing_the_server_does_changes_the_tab(self):
        for name in ("termweb_core.py", "termweb_server.py"):
            text = open(os.path.join(SKILL, name)).read()
            for api in ("async_split_pane", "async_close", "async_restart", "async_activate", "async_set_variable",
                        "async_create_tab", "async_create_window"):
                self.assertNotIn(api, text, f"{name} must stay read/type only")
        self.assertIn("suppress_broadcast=True", open(os.path.join(SKILL, "termweb_server.py")).read())


class CliTest(ProjectCase):
    def setUp(self):
        super().setUp()
        self.git_init()
        self.create("web", me=A)
        self.venv = os.path.join(self._tmp.name, "venv")
        os.makedirs(os.path.join(self.venv, "bin"))
        py = os.path.join(self.venv, "bin", "python")
        with open(py, "w") as f:  # `import iterm2, websockets` passes; anything else runs the real python
            f.write(f'#!/bin/sh\ncase "$*" in *"import iterm2"*) exit 0;; esac\nexec {shlex.quote(sys.executable)} "$@"\n')
        os.chmod(py, 0o755)
        self.addCleanup(self.stop)

    def termweb(self, *args, ts=None, venv=True, server=True, iterm="w0t0p0:AAAA-1111", extra=None):
        env = {"BRIDGE_TAILSCALE": ts or ts_env(FAKE_TS_IP="100.64.0.7")}
        if venv:
            env["BRIDGE_TERMWEB_VENV"] = self.venv
        if server:
            env["BRIDGE_TERMWEB_SERVER"] = os.path.join(SKILL, "tests", "fake_termweb_server.py")
        if iterm:
            env["ITERM_SESSION_ID"] = iterm
        env.update(extra or {})
        return self.run_script("termweb.py", list(args) + ["--notes", self.notes], extra_env=env, timeout=40)

    def stop(self):
        self.termweb("stop")

    def test_start_prints_a_read_only_url_and_status_stop_work(self):
        r = self.termweb("start")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = next(l for l in r.stdout.splitlines() if l.startswith("TERMWEB_STARTED"))
        tag, mode, url, valid, tab = line.split("\t")
        self.assertEqual(mode, "read-only")
        self.assertRegex(url, r"^http://100\.64\.0\.7:4321/#c=[A-Za-z0-9_-]{20,}$")
        self.assertEqual(tab, "AAAA-1111")  # the uuid after "w0t0p0:"
        self.assertIn("do TERMWEB_STARTED:", r.stdout)
        status = self.termweb("status").stdout
        self.assertRegex(status, r"TERMWEB_STATUS\trunning\tread-only\t0 clients")
        again = self.termweb("start")  # one per project
        self.assertEqual(again.returncode, 2)
        self.assertIn("already runs", again.stdout)
        url2 = self.termweb("url").stdout
        self.assertRegex(url2, r"TERMWEB_URL\thttp://100\.64\.0\.7:4321/#c=")
        self.assertNotEqual(url2.split("#c=")[1].split("\t")[0], url.split("#c=")[1])
        self.assertIn("TERMWEB_STOPPED", self.termweb("stop").stdout)
        self.assertIn("TERMWEB_STATUS\tstopped", self.termweb("status").stdout)
        state_dir = os.path.join(self.notes, "state")
        self.assertFalse(os.path.exists(os.path.join(state_dir, "termweb.json")))

    def test_write_must_be_asked_for_at_every_start(self):
        r = self.termweb("start", "--write")
        self.assertIn("TERMWEB_STARTED\tWRITE (typing on)", r.stdout)
        self.assertRegex(self.termweb("status").stdout, r"running\twrite")
        self.termweb("stop")
        self.assertIn("TERMWEB_STARTED\tread-only", self.termweb("start").stdout)

    def test_no_secret_is_left_in_the_state_dir(self):
        r = self.termweb("start")
        code = r.stdout.split("#c=")[1].split("\t")[0]
        state_dir = os.path.join(self.notes, "state")
        for name in os.listdir(state_dir):
            path = os.path.join(state_dir, name)
            if os.path.isfile(path):
                self.assertNotIn(code, open(path, errors="replace").read(), name)

    def test_start_refuses_without_tailscale_ip_venv_or_iterm_session(self):
        r = self.termweb("start", ts=ts_env(FAKE_TS_DOWN="1"))
        self.assertEqual(r.returncode, 2)
        self.assertRegex(r.stdout, r"ERROR\tno Tailscale IPv4")
        r = self.termweb("start", venv=False, extra={"BRIDGE_TERMWEB_VENV": os.path.join(self._tmp.name, "nope")})
        self.assertRegex(r.stdout, r"ERROR\ttermweb is not set up: run `termweb.py setup`")
        r = self.termweb("start", iterm="")
        self.assertRegex(r.stdout, r"ERROR\tno iTerm session")

    def test_a_refusal_of_the_server_is_relayed(self):
        failing = os.path.join(self._tmp.name, "failing_server.py")
        with open(failing, "w") as f:
            f.write("import sys\nprint('ERROR\\tthat iTerm session was not found', file=sys.stderr)\nsys.exit(2)\n")
        r = self.termweb("start", extra={"BRIDGE_TERMWEB_SERVER": failing})
        self.assertEqual(r.returncode, 2)
        self.assertIn("ERROR\tthat iTerm session was not found", r.stdout)
        self.assertIn("TERMWEB_STATUS\tstopped", self.termweb("status").stdout)

    def test_stop_and_status_when_nothing_runs(self):
        self.assertIn("TERMWEB_STOPPED\tnot running", self.termweb("stop").stdout)
        self.assertIn("TERMWEB_STATUS\tstopped", self.termweb("status").stdout)
        self.assertEqual(self.termweb("url").returncode, 2)

    def crash_with_resized_pane(self):
        """Start the fake server, put a saved original size in its state file like a resized pane would, kill it hard."""
        self.assertIn("TERMWEB_STARTED", self.termweb("start", "--write").stdout)
        path = os.path.join(self.notes, "state", "termweb.json")
        state = core.read_state(path)
        state["reflow_orig"] = {"tab": "t1", "sizes": {"S1": [80, 24]}}
        core.write_state(path, state)
        os.kill(state["pid"], 9)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return path

    def test_stop_puts_back_a_pane_a_killed_server_left_resized(self):
        path = self.crash_with_resized_pane()
        self.assertIn("TERMWEB_STOPPED", self.termweb("stop").stdout)
        with open(os.path.join(self.notes, "state", "fake-restored.json")) as f:  # --restore ran and got the saved sizes
            self.assertEqual(json.load(f), {"tab": "t1", "sizes": {"S1": [80, 24]}})
        self.assertFalse(os.path.exists(path))

    def restored_file(self):
        return os.path.join(self.notes, "state", "fake-restored.json")

    def test_status_after_a_crash_puts_the_pane_back_before_it_forgets_the_state(self):
        path = self.crash_with_resized_pane()
        self.assertIn("TERMWEB_STATUS\tstopped", self.termweb("status").stdout)
        with open(self.restored_file()) as f:
            self.assertEqual(json.load(f), {"tab": "t1", "sizes": {"S1": [80, 24]}})
        self.assertFalse(os.path.exists(path))
        self.assertIn("TERMWEB_STOPPED\tnot running", self.termweb("stop").stdout)  # nothing left, nothing lost

    def test_start_after_a_crash_puts_the_pane_back(self):
        self.crash_with_resized_pane()
        self.assertIn("TERMWEB_STARTED", self.termweb("start").stdout)
        with open(self.restored_file()) as f:
            self.assertEqual(json.load(f), {"tab": "t1", "sizes": {"S1": [80, 24]}})

    def test_a_normal_stop_has_nothing_to_restore(self):
        self.termweb("start", "--write")
        self.termweb("stop")
        self.assertFalse(os.path.exists(os.path.join(self.notes, "state", "fake-restored.json")))

    def test_there_is_no_way_to_choose_the_bind_address(self):
        r = self.termweb("start", "--bind", "0.0.0.0")
        self.assertEqual(r.returncode, 2)
        self.assertRegex(r.stderr, r"unrecognized arguments")


if __name__ == "__main__":
    unittest.main()
