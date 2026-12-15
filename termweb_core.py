"""termweb core (stdlib only): the logic of the iTerm-to-web streamer, written against small adapters so the default test
suite needs neither iTerm, `iterm2` nor `websockets`.

Parts: tailnet address checks, one-time code and cookie auth, the HTTP/WebSocket gate (Host, Origin, cookie, peer),
screen diffing, layout, key map, paste sanitiser, the Hub that serves clients from an iTerm adapter, lifetime timers,
state and log files.

Security notes (see README "Web view of the master's tab"): nothing here ever writes a one-time code, a cookie or screen
text to a file or a log line; the code and cookie are held only as sha256 digests and compared with hmac.compare_digest.
"""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
import unicodedata

CODE_TTL_S = 600
MAX_COOKIES = 3
COOKIE_MAX_AGE_S = 12 * 3600
MAX_CLIENTS = 2
FAIL_LOCK_AFTER = 10
FAIL_LOCK_S = 60
FAIL_EXIT_AFTER = 50  # ... within FAIL_EXIT_WINDOW_S: old failures decay, so stale-cookie reloads cannot add up for hours
FAIL_EXIT_WINDOW_S = 60
INPUT_PER_S = 50
REFLOW_COLS = (20, 400)  # the grid a page may ask the real pane to take (clamped, never refused for size)
REFLOW_ROWS = (5, 200)
FRAME_MAX = 64 * 1024  # one websocket message, either way
PASTE_MAX = 60000  # UTF-8 bytes of one input frame's text (fits a 64 KB frame, whose limit counts bytes too)
HIST_CHUNK = 500
HIST_TOTAL = 5000
FPS_INTERVAL = 0.1
PEER_CACHE_S = 60
IDLE_S = 30 * 60
MAX_LIFE_S = 12 * 3600
LOST_S = 30
LOG_MAX = 200 * 1024
TAILNET = ipaddress.ip_network("100.64.0.0/10")

# cell flags in a run
BOLD, FAINT, ITALIC, UNDER, INVERSE, STRIKE, HIDDEN, WIDE = 1, 2, 4, 8, 16, 32, 64, 128


class TermwebError(Exception):
    pass


# ---------------------------------------------------------------- tailscale

def tailscale_cmd():
    """BRIDGE_TAILSCALE (tests) or the tailscale CLI of the PATH / the app bundle."""
    custom = os.environ.get("BRIDGE_TAILSCALE")
    if custom:
        return shlex.split(custom)
    for path in ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale",
                 "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if os.access(path, os.X_OK):
            return [path]
    return ["tailscale"]


def ts_json(*args, run=subprocess.run):
    try:
        r = run(tailscale_cmd() + list(args), capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise TermwebError(f"tailscale is not usable ({e.__class__.__name__}): start Tailscale first")
    if r.returncode != 0:
        raise TermwebError("tailscale failed: " + (r.stderr.strip() or r.stdout.strip() or str(r.returncode))[:200])
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise TermwebError("tailscale gave no JSON")


def tailnet_ip(run=subprocess.run):
    """This Mac's Tailscale IPv4, or TermwebError. Never a fallback to another address."""
    try:
        r = run(tailscale_cmd() + ["ip", "-4"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise TermwebError(f"no Tailscale IP: tailscale is not usable ({e.__class__.__name__}); start Tailscale")
    lines = r.stdout.split() if r.returncode == 0 else []
    if not lines:
        raise TermwebError("no Tailscale IPv4 address: Tailscale is down or not logged in; the web view never "
                           "falls back to another address")
    return check_bind(lines[0])


def check_bind(host):
    """The address is a Tailscale IPv4 (100.64.0.0/10), else TermwebError. 0.0.0.0, ::, loopback, LAN: refused."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        raise TermwebError(f"refusing to bind {host!r}: only this Mac's Tailscale IPv4 is allowed")
    if addr.version != 4 or addr not in TAILNET:
        raise TermwebError(f"refusing to bind {host}: only this Mac's Tailscale IPv4 (100.64.0.0/10) is allowed")
    return str(addr)


def self_identity(run=subprocess.run):
    """(login, dns name) of this node from `tailscale status --json`."""
    data = ts_json("status", "--json", run=run)
    me = data.get("Self") or {}
    user = (data.get("User") or {}).get(str(me.get("UserID")), {})
    login = user.get("LoginName", "")
    if not login:
        raise TermwebError("cannot read this node's Tailscale login")
    return login, (me.get("DNSName") or "").rstrip(".")


class PeerCheck:
    """A connection is allowed when its address is a tailnet address whose `tailscale whois` login is this node's
    own login (and, with allow_nodes, the node name is listed). Answers are cached for PEER_CACHE_S."""

    def __init__(self, own_login, allow_nodes=(), run=subprocess.run, clock=time.time):
        self.own, self.allow_nodes, self.run, self.clock = own_login, tuple(allow_nodes), run, clock
        self.cache = {}
        self.lock = threading.Lock()

    def allowed(self, ip):
        try:
            if ipaddress.ip_address(ip) not in TAILNET:
                return False
        except ValueError:
            return False
        now = self.clock()
        with self.lock:
            hit = self.cache.get(ip)
            if hit and now - hit[0] < PEER_CACHE_S:
                return hit[1]
        try:
            data = ts_json("whois", "--json", ip, run=self.run)
            login = (data.get("UserProfile") or {}).get("LoginName", "")
            node = data.get("Node") or {}
            names = {str(node.get("ComputedName", "")), str(node.get("Name", "")).split(".")[0]}
            ok = bool(login) and hmac.compare_digest(login.encode(), self.own.encode())
            if ok and self.allow_nodes:
                ok = any(n in names for n in self.allow_nodes)
        except TermwebError:
            ok = False
        with self.lock:
            self.cache[ip] = (now, ok)
        return ok


# ---------------------------------------------------------------- auth

def _digest(value):
    return hashlib.sha256(value.encode()).digest()


class Auth:
    """One-time codes and session cookies, kept only as sha256 digests."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.codes = []  # [(digest, expires)]
        self.cookies = []  # [(digest, expires)]
        self.fail_log = []  # times of the failures that still count toward the exit threshold
        self.fail_times = []
        self.locked_until = 0.0
        self.lock = threading.Lock()

    def mint_code(self):
        code = secrets.token_urlsafe(16)
        with self.lock:
            now = self.clock()
            self.codes = [c for c in self.codes if c[1] > now][-4:] + [(_digest(code), now + CODE_TTL_S)]
        return code

    def locked(self):
        return self.clock() < self.locked_until

    def _fail(self):
        now = self.clock()
        self._note(now)
        self.fail_times = [t for t in self.fail_times if now - t < FAIL_LOCK_S] + [now]
        if len(self.fail_times) >= FAIL_LOCK_AFTER:
            self.locked_until = now + FAIL_LOCK_S
            self.fail_times = []

    def redeem(self, code):
        """The code is valid and unspent: burn it and return a new cookie value. Else None (and a failure counted)."""
        with self.lock:
            now = self.clock()
            if self.locked():
                self._note(now)  # attempts during a lockout still count toward the exit threshold
                return None
            given = _digest(code or "")
            found = None
            for entry in self.codes:  # no early exit: constant work per attempt
                if hmac.compare_digest(entry[0], given) and entry[1] > now:
                    found = entry
            if found is None:
                self._fail()
                return None
            self.codes.remove(found)
            self.fail_log = []  # a good login: the earlier failures were typos or stale tabs
            cookie = secrets.token_urlsafe(32)
            self.cookies = (self.cookies + [(_digest(cookie), now + COOKIE_MAX_AGE_S)])[-MAX_COOKIES:]
            return cookie

    def cookie_ok(self, cookie):
        with self.lock:
            now = self.clock()
            given = _digest(cookie or "")
            ok = False
            for digest, expires in self.cookies:
                if hmac.compare_digest(digest, given) and expires > now:
                    ok = True
            if ok:
                self.fail_log = []  # (the lockout window in fail_times is left alone)
            else:
                self._fail()
            return ok

    def _note(self, now):
        self.fail_log = [t for t in self.fail_log if now - t < FAIL_EXIT_WINDOW_S] + [now]

    @property
    def fails(self):
        now = self.clock()
        return sum(1 for t in self.fail_log if now - t < FAIL_EXIT_WINDOW_S)

    @property
    def must_exit(self):
        return self.fails >= FAIL_EXIT_AFTER


class Bucket:
    """Token bucket: `rate` events per second, burst = rate."""

    def __init__(self, rate, clock=time.monotonic):
        self.rate, self.clock = rate, clock
        self.tokens, self.at = float(rate), clock()

    def take(self):
        now = self.clock()
        self.tokens = min(self.rate, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


# ---------------------------------------------------------------- the HTTP gate

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


def parse_cookie(header):
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == "tw":
            return value
    return ""


class Gate:
    """Decides every request before any page, cookie or websocket is given out. Pure: tests drive it directly."""

    def __init__(self, ip, port, auth, peers, pages, dns_name=""):
        self.hosts = {f"{ip}:{port}"}
        if dns_name:
            self.hosts.add(f"{dns_name}:{port}")
        self.origins = {f"http://{h}" for h in self.hosts}
        self.auth, self.peers, self.pages = auth, peers, pages
        self.denied = 0

    def respond(self, status, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        headers = dict(SECURITY_HEADERS)
        headers["Content-Type"] = ctype
        headers.update(extra or {})
        return {"kind": "http", "status": status, "headers": headers,
                "body": body if isinstance(body, bytes) else body.encode()}

    def deny(self, status=403):
        self.denied += 1
        return self.respond(status, "denied\n")

    def route(self, method, path, headers, peer):
        """headers: a dict with lower-case names. Returns {"kind":"ws"} or an http response dict."""
        if not self.peers.allowed(peer):
            return self.deny()
        if headers.get("host", "") not in self.hosts:  # DNS rebinding
            return self.deny()
        path = path.split("?", 1)[0]
        if method != "GET":
            return self.deny(405)
        if path == "/auth":
            if self.auth.locked():
                return self.deny(429)
            cookie = self.auth.redeem(headers.get("x-termweb-code", ""))
            if cookie is None:
                return self.deny()
            return self.respond(204, b"", extra={
                "Set-Cookie": f"tw={cookie}; HttpOnly; SameSite=Strict; Path=/; Max-Age={COOKIE_MAX_AGE_S}"})
        if path == "/ws":
            if headers.get("origin", "") not in self.origins:  # missing Origin is refused too
                return self.deny()
            if self.auth.locked() or not self.auth.cookie_ok(parse_cookie(headers.get("cookie", ""))):
                return self.deny(401)
            return {"kind": "ws"}
        if path in self.pages:
            body, ctype = self.pages[path]
            return self.respond(200, body, ctype)
        return self.respond(404, "not found\n")


# ---------------------------------------------------------------- screen runs and diffs

_WIDE_EAW = ("W", "F")


def is_wide(ch):
    return bool(ch) and (unicodedata.east_asian_width(ch[0]) in _WIDE_EAW or ord(ch[0]) >= 0x1F300 and ord(ch[0]) <= 0x1FAFF)


def cells_to_runs(cells):
    """cells: [(text, fg, bg, flags)] one per grid column; text '' marks the right half of a wide character.
    Returns runs [text, fg, bg, flags] with equal neighbours merged, wide characters in runs of their own (flag WIDE),
    and trailing blank default cells dropped."""
    runs = []
    for text, fg, bg, flags in cells:
        if text == "":
            continue
        if is_wide(text):
            flags |= WIDE
        if runs and runs[-1][1:] == [fg, bg, flags]:
            runs[-1][0] += text
        else:
            runs.append([text, fg, bg, flags])
    while runs and runs[-1][1] is None and runs[-1][2] is None and runs[-1][3] == 0 and not runs[-1][0].strip(" "):
        runs.pop()
    return runs


FILL = "\u00b7"  # tmux fills the part of a pane its window does not cover with this
FILL_MIN_RUN = 3
FILL_ROW_SHARE = 0.9
FILL_MIN_ROWS = 3


def useful_width(lines, cols):
    """The width in columns worth showing: `cols` unless the screen is tmux fill. A row has fill when its last cell
    (column cols-1) is the middle dot and that dot ends a run of at least FILL_MIN_RUN of them; when at least
    FILL_ROW_SHARE of the non-blank rows have it (and at least FILL_MIN_ROWS), the useful width is the last column
    holding anything other than spaces or such a trailing run, over all rows. A middle dot inside text, or a dot
    run that stops before the right edge, is content. lines: runs [text, fg, bg, flags] per row."""
    ends, fill_rows, rows = [], 0, 0
    for runs in lines:
        chars = []  # (char, first column)
        col = 0
        for text, _fg, _bg, flags in runs:
            for ch in text:
                chars.append((ch, col))
                col += 2 if flags & WIDE else 1
        while chars and chars[-1][0] == " ":
            chars.pop()
        if not chars:
            continue
        rows += 1
        end = len(chars)
        while end and chars[end - 1][0] == FILL:
            end -= 1
        run = len(chars) - end
        if run >= FILL_MIN_RUN and chars[-1][1] == cols - 1:
            fill_rows += 1
            while end and chars[end - 1][0] == " ":
                end -= 1
        else:
            end = len(chars)
        ends.append(chars[end - 1][1] + 1 if end else 0)
    if fill_rows < FILL_MIN_ROWS or fill_rows < FILL_ROW_SHARE * rows:
        return cols
    return max(1, min(cols, max(ends)))


def _hash(runs):
    return hashlib.sha1(json.dumps(runs, ensure_ascii=False).encode()).hexdigest()


class ScreenState:
    """What the clients know about one pane: per-row hashes and a sequence number."""

    def __init__(self):
        self.seq = 0
        self.cols = self.rows = 0
        self.cursor = [0, 0]
        self.lines = []
        self.hashes = []
        self.crop = 0
        self.sent = False

    def snap(self):
        return {"t": "snap", "p": None, "seq": self.seq, "cols": self.cols, "rows": self.rows,
                "cursor": self.cursor, "lines": self.lines, "crop": self.crop}

    def update(self, lines, cursor, cols, rows):
        """New screen: the message to broadcast (snap when the grid changed or nothing was sent yet, else diff of the
        changed rows), or None when nothing changed."""
        hashes = [_hash(r) for r in lines]
        crop = useful_width(lines, cols)
        if not self.sent or (cols, rows) != (self.cols, self.rows) or len(lines) != len(self.lines):
            self.cols, self.rows, self.cursor, self.lines, self.hashes, self.sent = cols, rows, list(cursor), lines, hashes, True
            self.crop = crop
            self.seq += 1
            return self.snap()
        changed = {i: lines[i] for i in range(len(lines)) if hashes[i] != self.hashes[i]}
        if not changed and list(cursor) == self.cursor and crop == self.crop:
            return None
        self.cursor, self.lines, self.hashes, self.crop = list(cursor), lines, hashes, crop
        self.seq += 1
        return {"t": "diff", "p": None, "seq": self.seq, "cursor": self.cursor, "set": {str(i): r for i, r in changed.items()},
                "rows": self.rows, "crop": self.crop}


# ---------------------------------------------------------------- layout, keys, paste

def clamp_grid(cols, rows):
    """(cols, rows) inside REFLOW_COLS x REFLOW_ROWS, or None when either is not a plain integer."""
    for v in (cols, rows):
        if isinstance(v, bool) or not isinstance(v, int):
            return None
    return (max(REFLOW_COLS[0], min(REFLOW_COLS[1], cols)), max(REFLOW_ROWS[0], min(REFLOW_ROWS[1], rows)))


def reflow_plan(root, originals, pid, cols, rows):
    """The size every pane of the tab should have while `pid` is reflowed: everybody at the size it had before the
    first resize (originals: {session id: (cols, rows)}), `pid` at (cols, rows), and the panes stacked above or below
    it in the same column at the same width (a column has one width). root: iterm2 Splitter/Session-like nodes with
    .session_id, or .children and .vertical (vertical = side by side)."""
    sizes = {sid: tuple(size) for sid, size in originals.items()}
    sizes[pid] = (cols, rows)

    def trail(node, path):
        if hasattr(node, "session_id"):
            return path if node.session_id == pid else None
        for kid in node.children:
            found = trail(kid, path + [(node, kid)])
            if found is not None:
                return found
        return None

    for splitter, via in trail(root, []) or []:
        if splitter.vertical:
            continue
        for kid in splitter.children:
            if kid is not via and hasattr(kid, "session_id") and kid.session_id in sizes:
                sizes[kid.session_id] = (cols, sizes[kid.session_id][1])
    return sizes


def pane_ids(tree):
    if "p" in tree:
        return [tree["p"]]
    return [p for kid in tree.get("kids", []) for p in pane_ids(kid)]


KEYS = {"enter": "\r", "esc": "\x1b", "tab": "\t", "shift-tab": "\x1b[Z", "backspace": "\x7f",
        "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
        "home": "\x1b[H", "end": "\x1b[F", "pgup": "\x1b[5~", "pgdn": "\x1b[6~", "delete": "\x1b[3~"}


def key_bytes(name):
    """The bytes a named key sends, or None (also for anything that is not a string). ctrl-a .. ctrl-z map to 0x01 .. 0x1a."""
    if not isinstance(name, str):
        return None
    if name in KEYS:
        return KEYS[name]
    found = re.fullmatch(r"ctrl-([a-z])", name or "")
    return chr(ord(found.group(1)) & 0x1F) if found else None


def sanitize_paste(text):
    """Typed or pasted text: control characters go, except newline and tab; ESC always; at most PASTE_MAX UTF-8 bytes."""
    out, size = [], 0
    for ch in text:
        if ch in "\n\t" or (unicodedata.category(ch) != "Cc" and ch not in "  "):
            size += len(ch.encode("utf-8", "surrogatepass"))
            if size > PASTE_MAX:
                break
            out.append(ch)
    return "".join(out)


# ---------------------------------------------------------------- the hub

class Client:
    """One connected page. The websocket glue drains `queue`; a full queue means a stuck client and it is dropped."""

    def __init__(self, cid):
        self.id = cid
        self.queue = asyncio.Queue(maxsize=400)
        self.bucket = Bucket(INPUT_PER_S)
        self.hist_total = {}
        self.reflowed = False  # this page asked for a resize and has not turned it off
        self.dead = False

    def put(self, message):
        if self.dead:
            return
        try:
            self.queue.put_nowait(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
        except asyncio.QueueFull:
            self.dead = True  # the websocket glue sees `dead` and closes the connection


class Hub:
    """Serves the clients of one tab from an adapter:
        async layout() -> {"tree": {...}, "panes": {id: {"name": str, "cols": int, "rows": int}}} or None (tab gone)
        async screen(pid) -> {"lines": [runs], "cursor": [x, y], "cols": n, "rows": n}
        async send(pid, text)
        async history(pid, end, count) -> (total, [str])
        async resize(pid, cols, rows)   (write only: the real pane takes this grid; the first call remembers the originals)
        async restore()                 (every pane back at the size it had before the first resize)
        async next_event() -> ("layout",) | ("screen", pid) | ("end",)
        watch(pid) / unwatch(pid)
    Input only ever goes through send() for a pane that is in the tab's current set, and only with write on; a resize
    is treated like typing (write only, rate limited) and is undone when its page turns it off or disconnects."""

    def __init__(self, api, write=False, interval=FPS_INTERVAL, log=None, tab_label=""):
        self.api, self.write, self.interval, self.log, self.tab = api, write, interval, log or (lambda *a, **k: None), tab_label
        self.clients = []
        self.panes = {}
        self.tree = {"v": True, "kids": []}
        self.screens = {}
        self.dirty = set()
        self.ended = False
        self.tasks = []
        self.next_id = 0

    async def start(self):
        await self.refresh_layout(first=True)
        self.tasks = [asyncio.ensure_future(self.pump()), asyncio.ensure_future(self.flusher())]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def shutdown(self):
        """The server is going away: nobody's resize outlives it."""
        for client in self.clients:
            client.reflowed = False
        await self.restore()

    def broadcast(self, message):
        for client in list(self.clients):
            client.put(message)

    def layout_message(self):
        return {"t": "layout", "tree": self.tree, "panes": self.panes}

    async def refresh_layout(self, first=False):
        info = await self.api.layout()
        if not info or not info["panes"]:
            self.end()
            return
        old = set(self.panes)
        same = (info["tree"], info["panes"]) == (self.tree, self.panes)
        self.tree, self.panes = info["tree"], info["panes"]
        for pid in old - set(self.panes):
            self.api.unwatch(pid)
            self.screens.pop(pid, None)
            self.dirty.discard(pid)
            self.broadcast({"t": "gone", "p": pid})
        for pid in set(self.panes) - old:
            self.api.watch(pid)
            self.screens[pid] = ScreenState()
            self.dirty.add(pid)
        for pid in set(self.panes) & old:  # a resized pane gets a fresh read
            self.dirty.add(pid)
        if not first and not same:
            self.broadcast(self.layout_message())

    def end(self):
        if not self.ended:
            self.ended = True
            self.broadcast({"t": "end"})

    async def pump(self):
        while not self.ended:
            event = await self.api.next_event()
            if event[0] == "layout":
                await self.refresh_layout()
            elif event[0] == "screen" and event[1] in self.panes:
                self.dirty.add(event[1])
            elif event[0] == "end":
                self.end()

    async def flusher(self):
        while not self.ended:
            await asyncio.sleep(self.interval)
            await self.flush()

    async def flush(self):
        for pid in sorted(self.dirty):
            self.dirty.discard(pid)
            state = self.screens.get(pid)
            if state is None:
                continue
            try:
                shot = await self.api.screen(pid)
            except Exception:  # the pane vanished between the event and the read; the layout event follows
                continue
            message = state.update(shot["lines"], shot["cursor"], shot["cols"], shot["rows"])
            if message:
                message["p"] = pid
                self.broadcast(message)

    # ---- clients

    def add_client(self):
        if len(self.clients) >= MAX_CLIENTS:
            return None
        self.next_id += 1
        client = Client(self.next_id)
        self.clients.append(client)
        client.put({"t": "hello", "mode": "write" if self.write else "read-only", "tab": self.tab,
                    "max_input": PASTE_MAX})
        client.put(self.layout_message())
        for pid, state in self.screens.items():
            if state.sent:
                snap = state.snap()
                snap["p"] = pid
                client.put(snap)
            else:
                self.dirty.add(pid)
        if self.ended:
            client.put({"t": "end"})
        return client

    def remove_client(self, client):
        client.dead = True
        if client in self.clients:
            self.clients.remove(client)

    async def on_message(self, client, raw):
        """One text frame from a page. Anything malformed or not allowed is answered with `err` and otherwise ignored."""
        try:
            msg = json.loads(raw)
            kind, pid = msg.get("t"), msg.get("p")
        except (ValueError, AttributeError):
            return client.put({"t": "err", "m": "bad message"})
        if kind == "reflow":
            return await self.reflow(client, msg)
        if kind in ("in", "key", "snap", "hist") and not (isinstance(pid, str) and pid in self.panes):
            return client.put({"t": "err", "m": "unknown pane", "p": pid if isinstance(pid, str) else None})
        if kind in ("in", "key"):
            if not self.write:  # the server decides; nothing the page sends changes this
                return client.put({"t": "err", "m": "read-only: this view was started without --write", "p": pid})
            if not client.bucket.take():
                return client.put({"t": "err", "m": "too fast", "p": pid})
            if kind == "in":
                data = msg.get("d")
                text = sanitize_paste(data) if isinstance(data, str) else ""
            else:
                text = key_bytes(msg.get("k"))
            if not text:
                return client.put({"t": "err", "m": "nothing to send", "p": pid})
            await self.api.send(pid, text)
            self.dirty.add(pid)
        elif kind == "snap":
            state = self.screens.get(pid)
            if state and state.sent:
                snap = state.snap()
                snap["p"] = pid
                client.put(snap)
            else:
                self.dirty.add(pid)
        elif kind == "hist":
            await self.history(client, pid, msg.get("end"))
        else:
            client.put({"t": "err", "m": "unknown message"})

    async def reflow(self, client, msg):
        """{"t":"reflow","p":pane,"cols":n,"rows":n} resizes the real pane (clamped); {"t":"reflow","off":true} undoes it."""
        if not self.write:  # a resize changes the terminal for everybody: as forbidden as typing
            return client.put({"t": "err", "m": "read-only: this view was started without --write"})
        if msg.get("off") is True:  # never rate limited: dropping it would leave the pane resized
            return await self.release(client)
        if not client.bucket.take():
            return client.put({"t": "err", "m": "too fast"})
        pid = msg.get("p")
        if not (isinstance(pid, str) and pid in self.panes):
            return client.put({"t": "err", "m": "unknown pane", "p": pid if isinstance(pid, str) else None})
        grid = clamp_grid(msg.get("cols"), msg.get("rows"))
        if grid is None:
            return client.put({"t": "err", "m": "bad size", "p": pid})
        client.reflowed = True
        try:
            await self.api.resize(pid, *grid)
        except Exception:
            return client.put({"t": "err", "m": "resize failed", "p": pid})
        self.dirty.add(pid)

    async def release(self, client):
        """This page's resize ends (off, disconnect): restore the originals unless another page still has one on."""
        if not client.reflowed:
            return
        client.reflowed = False
        if not any(c.reflowed for c in self.clients):
            await self.restore()

    async def restore(self):
        try:
            await self.api.restore()
        except Exception:
            self.log("restore failed")
        self.dirty.update(self.panes)

    async def history(self, client, pid, end):
        used = client.hist_total.get(pid, 0)
        if used >= HIST_TOTAL:
            return client.put({"t": "err", "m": "history limit reached", "p": pid})
        count = min(HIST_CHUNK, HIST_TOTAL - used)
        end = end if isinstance(end, int) and end >= 0 else None
        total, lines, start = await self.api.history(pid, end, count)
        client.hist_total[pid] = used + len(lines)
        client.put({"t": "hist", "p": pid, "start": start, "total": total, "lines": lines})


# ---------------------------------------------------------------- lifetime, state, log

class Lifetime:
    """When the server must exit: nobody connected for idle_s, max_s since start, or the iTerm connection lost > LOST_S."""

    def __init__(self, idle_s=IDLE_S, max_s=MAX_LIFE_S, clock=time.time):
        self.idle_s, self.max_s, self.clock = idle_s, max_s, clock
        self.started = clock()
        self.empty_since = self.started
        self.clients = 0
        self.lost_since = None

    def joined(self):
        self.clients += 1

    def left(self):
        self.clients = max(0, self.clients - 1)
        if not self.clients:
            self.empty_since = self.clock()

    def iterm(self, ok):
        self.lost_since = None if ok else (self.lost_since or self.clock())

    def idle_left(self):
        return None if self.clients else max(0, int(self.empty_since + self.idle_s - self.clock()))

    def expired(self):
        now = self.clock()
        if now - self.started >= self.max_s:
            return "max lifetime reached"
        if not self.clients and now - self.empty_since >= self.idle_s:
            return "idle: nobody connected"
        if self.lost_since is not None and now - self.lost_since >= LOST_S:
            return "iTerm connection lost"
        return None


def write_private(path, text):
    """Write a file readable by the owner only (0600), atomically."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_state(path, state):
    write_private(path, json.dumps(state, indent=1))


def read_state(path):
    """The state file as a dict, or None when it is missing or not JSON."""
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


class Log:
    """Event log, 0600, rotated at LOG_MAX. Only an event word, a peer IP address, a count and a fixed note: never a
    code, cookie, header, screen text or keystroke. Anything else is replaced, so a caller's mistake cannot leak."""

    EVENTS = ("start", "stop", "connect", "disconnect", "denied", "auth_ok")
    NOTES = ("", "write", "read-only", "stop requested", "idle: nobody connected", "max lifetime reached",
             "iTerm connection lost", "the tab was closed", "too many failed logins")
    IP = re.compile(r"[0-9.]{0,15}")

    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def __call__(self, event, peer="", n=None, note=""):
        event = event if event in self.EVENTS else "event"
        peer = peer if self.IP.fullmatch(peer or "") else "?"
        note = note if note in self.NOTES else "?"
        count = n if isinstance(n, int) else ""
        try:
            if os.path.getsize(self.path) > LOG_MAX:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self.clock()))}\t{event}\t{peer}\t{count}\t{note}\n")
