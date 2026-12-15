#!/usr/bin/env python3
"""termweb server: streams ONE iTerm2 tab (the master's) to a web page. Started by `termweb.py start` under the
private venv python (`<venv>/bin/python -I termweb_server.py ...`), which holds `iterm2` and `websockets`.

It binds ONLY this Mac's Tailscale IPv4 (checked against `tailscale ip -4` here too: any other --bind is refused),
checks every request (peer `tailscale whois`, Host, Origin, one-time code -> cookie), never splits, closes or restarts a
pane, and sends input or resizes a pane only when started with --write (a resize is undone when the page turns it off,
disconnects, or the server stops; the original sizes are kept in the state file for `--restore`, which `termweb.py stop`
runs after a crash). The control socket (0600) mints one-time codes for `termweb.py`.
"""
import argparse
import asyncio
import http
import json
import logging
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True
import termweb_core as core  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))


class ItermApi:
    """The iTerm2 Python API behind the Hub's adapter interface (see core.Hub)."""

    def __init__(self, iterm2, connection, app, tab_id):
        self.iterm2, self.connection, self.app, self.tab_id = iterm2, connection, app, tab_id
        self.events = asyncio.Queue()
        self.watchers = {}
        self.monitors = []
        self.last_size = {}
        self.originals = {}  # {session id: (cols, rows)} before the first resize of this run, empty when nothing is resized
        self.persist = lambda tab_id, originals: None  # writes them to the state file, so a crashed server can be undone

    def alive(self):
        return all(not t.done() for t in self.monitors)

    async def start_monitors(self):
        async def loop(make, event):
            async with make(self.connection) as monitor:
                while True:
                    await monitor.async_get()
                    self.events.put_nowait(event)
        it = self.iterm2
        self.monitors = [asyncio.ensure_future(loop(m, ("layout",)))
                         for m in (it.NewSessionMonitor, it.SessionTerminationMonitor, it.LayoutChangeMonitor)]

    async def stop(self):
        for task in self.monitors + list(self.watchers.values()):
            task.cancel()
        await asyncio.gather(*self.monitors, *self.watchers.values(), return_exceptions=True)

    async def next_event(self):
        return await self.events.get()

    def tab(self):
        return self.app.get_tab_by_id(self.tab_id)

    def watch(self, pid):
        session = self.app.get_session_by_id(pid)
        if session is None or pid in self.watchers:
            return

        async def run():
            async with session.get_screen_streamer(want_contents=False) as streamer:
                while True:
                    await streamer.async_get()
                    self.events.put_nowait(("screen", pid))
        self.watchers[pid] = asyncio.ensure_future(run())

    def unwatch(self, pid):
        task = self.watchers.pop(pid, None)
        if task:
            task.cancel()

    @staticmethod
    def size(session):
        grid = session.grid_size
        return (int(grid.width), int(grid.height)) if grid else (80, 24)

    async def layout(self):
        try:
            await self.app.async_refresh()
        except Exception:
            pass
        tab = self.tab()
        if tab is None or not tab.all_sessions:
            return None
        panes = {}

        def extent(node):
            if hasattr(node, "session_id"):
                frame = node.frame
                size = frame.size if frame else None
                return (float(size.width), float(size.height)) if size and size.width else tuple(map(float, self.size(node)))
            widths, heights = zip(*(extent(k) for k in node.children)) if node.children else ((1,), (1,))
            return (sum(widths), max(heights)) if node.vertical else (max(widths), sum(heights))

        def walk(node, vertical):
            if hasattr(node, "session_id"):
                cols, rows = self.size(node)
                panes[node.session_id] = {"name": str(node.name or "")[:80], "cols": cols, "rows": rows}
                return {"p": node.session_id}
            kids = []
            for kid in node.children:
                item = walk(kid, node.vertical)
                width, height = extent(kid)
                item["w"] = round(width if node.vertical else height, 1)
                kids.append(item)
            return {"v": bool(node.vertical), "kids": kids}

        tree = walk(tab.root, True)
        if "p" in tree:
            tree = {"v": True, "kids": [dict(tree, w=1)]}
        return {"tree": tree, "panes": panes}

    def style_cells(self, line, cols):
        def color(c, fg):
            if c is None:
                return None
            if c.is_standard:
                return c.standard
            if c.is_rgb:
                return "#%02x%02x%02x" % (c.rgb.red, c.rgb.green, c.rgb.blue)
            if c.is_alternate and c.alternate == self.iterm2.screen.CellStyle.AlternateColor.REVERSED_DEFAULT:
                return "dbg" if fg else "dfg"
            return None

        cells = []
        for x in range(cols):
            try:
                text = line.string_at(x)
            except IndexError:
                break
            style = line.style_at(x)
            flags = 0
            fg = bg = None
            if style is not None:
                fg, bg = color(style.fg_color, True), color(style.bg_color, False)
                for attr, bit in (("bold", core.BOLD), ("faint", core.FAINT), ("italic", core.ITALIC),
                                  ("underline", core.UNDER), ("inverse", core.INVERSE),
                                  ("strikethrough", core.STRIKE), ("invisible", core.HIDDEN)):
                    if getattr(style, attr, False):
                        flags |= bit
            cells.append((text if text else "", fg, bg, flags))
        return cells

    async def screen(self, pid):
        session = self.app.get_session_by_id(pid)
        if session is None:
            raise KeyError(pid)
        cols, rows = self.size(session)
        contents = await session.async_get_screen_contents()
        lines = []
        for i in range(contents.number_of_lines):
            cells = self.style_cells(contents.line(i), cols)
            # "" is the right half of a wide character; any other empty cell is a blank
            cells = [(t if t or (j and core.is_wide(cells[j - 1][0])) else " ", fg, bg, fl)
                     for j, (t, fg, bg, fl) in enumerate(cells)]
            lines.append(core.cells_to_runs(cells))
        cursor = contents.cursor_coord
        return {"lines": lines, "cursor": [cursor.x, cursor.y], "cols": cols, "rows": rows}

    async def send(self, pid, text):
        session = self.app.get_session_by_id(pid)
        if session is not None:
            await session.async_send_text(text, suppress_broadcast=True)

    async def resize(self, pid, cols, rows):
        """The real pane `pid` takes cols x rows. Through the tab layout, not Session.async_set_grid_size: that one moves the
        window and lets a neighbour column soak up what it frees, so the sizes could not be restored exactly."""
        tab = self.tab()
        if tab is None or pid not in {s.session_id for s in tab.all_sessions}:
            return
        for s in tab.all_sessions:
            self.originals.setdefault(s.session_id, self.size(s))
        self.persist(self.tab_id, self.originals)
        await self.apply(tab, core.reflow_plan(tab.root, self.originals, pid, cols, rows))

    async def restore(self):
        if not self.originals:
            return
        originals, self.originals = self.originals, {}
        try:
            await apply_sizes(self.iterm2, self.app, self.tab_id, originals)
        finally:
            self.persist(self.tab_id, {})

    async def apply(self, tab, sizes):
        await set_layout(self.iterm2, tab, sizes)

    async def history(self, pid, end, count):
        session = self.app.get_session_by_id(pid)
        if session is None:
            return 0, [], 0
        async with self.iterm2.Transaction(self.connection):
            info = await session.async_get_line_info()
            total = info.scrollback_buffer_height
            stop = total if end is None else min(end, total)
            start = max(0, stop - count)
            lines = await session.async_get_contents(info.overflow + start, stop - start) if stop > start else []
        return total, [line.string for line in lines], start


async def set_layout(iterm2, tab, sizes):
    """Give each session of the tab its size ({session id: (cols, rows)}; sessions not listed keep theirs) in one layout
    change: iTerm moves the window and the dividers as needed."""
    for s in tab.all_sessions:
        if s.session_id in sizes:
            s.preferred_size = iterm2.Size(*sizes[s.session_id])
    await tab.async_update_layout()


async def apply_sizes(iterm2, app, tab_id, sizes):
    """Put the panes of a tab back at `sizes` ({session id: (cols, rows)}); panes that are gone are skipped."""
    try:
        await app.async_refresh()
    except Exception:
        pass
    tab = app.get_tab_by_id(tab_id)
    if tab is not None:
        await set_layout(iterm2, tab, {k: tuple(v) for k, v in sizes.items()})


def refuse(message):
    print(f"ERROR\t{message}", file=sys.stderr, flush=True)
    sys.exit(2)


def make_process_request(gate, log):
    """The websockets hook that runs before every handshake: the Gate (in gate["g"]) decides; None lets a websocket
    through, anything else is the HTTP answer."""
    async def process_request(conn, request):
        peer = (conn.remote_address or ("",))[0]
        try:
            hdr = {n: request.headers.get(n, "") for n in ("host", "origin", "cookie", "x-termweb-code")}
        except Exception:
            return conn.respond(http.HTTPStatus.BAD_REQUEST, "bad request\n")
        result = await asyncio.to_thread(gate["g"].route, request.method, request.path, hdr, peer)
        if result["kind"] == "ws":
            return None
        if result["status"] == 403 or result["status"] == 401:
            log("denied", peer)
        elif result["status"] == 204:
            log("auth_ok", peer)
        resp = conn.respond(http.HTTPStatus(result["status"]), result["body"].decode("utf-8", "replace"))
        for name, value in result["headers"].items():
            if name in resp.headers:
                del resp.headers[name]
            resp.headers[name] = value
        return resp
    return process_request


async def listen(serve, handler, process_request, bind):
    """Start the websocket server on exactly `bind` (port 0) and refuse to run if the sockets are bound anywhere else."""
    server = await serve(handler, bind, 0, process_request=process_request, max_size=core.FRAME_MAX,
                         compression="deflate", ping_interval=20, ping_timeout=20)
    bound = {s.getsockname()[0] for s in server.sockets}
    if bound != {bind}:
        server.close()
        refuse(f"termweb: bound {sorted(bound)} instead of {bind}: refusing to run")
    return server


async def serve_main(args):
    import iterm2
    import websockets
    logging.getLogger('websockets').setLevel(logging.CRITICAL)
    from websockets.asyncio.server import serve

    notes_state = os.path.join(args.notes, "state")
    log = core.Log(os.path.join(notes_state, "termweb.log"))
    state_path = os.path.join(notes_state, "termweb.json")
    own_login, dns = core.self_identity()
    auth = core.Auth()
    peers = core.PeerCheck(own_login, args.allow_node)
    session_id = args.session.rpartition(":")[2]
    connection = await iterm2.Connection.async_create()
    app = await iterm2.async_get_app(connection)
    session = app.get_session_by_id(session_id)
    tab = app.get_tab_for_session(session) if hasattr(app, "get_tab_for_session") and session else None
    if tab is None and session is not None:
        found = app.get_window_and_tab_for_session(session)
        tab = found[1] if found and found[1] else None
    if tab is None:
        refuse("termweb: that iTerm session was not found (ITERM_SESSION_ID stale, or the tab is closed)")
    saved = core.read_state(state_path)
    leftover = (saved or {}).get("reflow_orig") or {}
    if leftover.get("sizes"):  # a server that was killed while a pane was resized: put that pane back first
        await apply_sizes(iterm2, app, leftover.get("tab", ""), leftover["sizes"])
    api = ItermApi(iterm2, connection, app, tab.tab_id)
    await api.start_monitors()
    hub = core.Hub(api, write=args.write, log=log, tab_label=f"{len(tab.all_sessions)} panes")
    await hub.start()
    life = core.Lifetime(args.idle_min * 60, args.max_hours * 3600)
    pages = {"/": (open(os.path.join(HERE, "termweb_page.html"), "rb").read(), "text/html; charset=utf-8"),
             "/app.js": (open(os.path.join(HERE, "termweb_page.js"), "rb").read(), "text/javascript; charset=utf-8")}
    gate = {}
    process_request = make_process_request(gate, log)

    async def handler(ws):
        peer = (ws.remote_address or ("",))[0]
        client = hub.add_client()
        if client is None:
            await ws.close(1013, "busy")
            return
        life.joined()
        log("connect", peer, len(hub.clients))

        async def pump():
            while not client.dead:
                try:
                    text = await asyncio.wait_for(client.queue.get(), 1.0)
                except asyncio.TimeoutError:
                    continue
                await ws.send(text)
            await ws.close(1011, "too slow")
        sender = asyncio.ensure_future(pump())
        try:
            async for raw in ws:
                if isinstance(raw, str):
                    await hub.on_message(client, raw)
        except websockets.ConnectionClosed:
            pass
        finally:
            hub.remove_client(client)
            try:
                await hub.release(client)  # its resize ends with it
            except Exception:
                pass
            sender.cancel()
            life.left()
            log("disconnect", peer, len(hub.clients))

    server = await listen(serve, handler, process_request, args.bind)
    port = server.sockets[0].getsockname()[1]
    gate["g"] = core.Gate(args.bind, port, auth, peers, pages, dns)
    stopping = asyncio.Event()
    reason = ["stop"]

    async def control(reader, writer):
        try:
            req = json.loads((await asyncio.wait_for(reader.readline(), 5)).decode() or "{}")
            cmd = req.get("cmd")
            if cmd == "code":
                out = {"ok": True, "code": auth.mint_code(), "ttl": core.CODE_TTL_S}
            elif cmd == "status":
                out = {"ok": True, "pid": os.getpid(), "clients": life.clients, "idle_left": life.idle_left(),
                       "mode": "write" if args.write else "read-only", "port": port, "ip": args.bind,
                       "life_left": max(0, int(life.started + life.max_s - time.time()))}
            elif cmd == "stop":
                out = {"ok": True}
                reason[0] = "stop requested"
                stopping.set()
            else:
                out = {"ok": False}
            writer.write((json.dumps(out) + "\n").encode())
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    old = os.umask(0o177)
    try:
        if os.path.exists(args.ctl):
            os.unlink(args.ctl)
        ctl = await asyncio.start_unix_server(control, path=args.ctl)
    finally:
        os.umask(old)
    os.chmod(args.ctl, 0o600)
    state = {"pid": os.getpid(), "started": int(time.time()), "ip": args.bind, "port": port,
             "mode": "write" if args.write else "read-only", "session": session_id, "ctl": args.ctl, "ready": True}
    core.write_state(state_path, state)

    def persist(tab_id, originals):
        if originals:
            state["reflow_orig"] = {"tab": tab_id, "sizes": {k: list(v) for k, v in originals.items()}}
        else:
            state.pop("reflow_orig", None)
        core.write_state(state_path, state)
    api.persist = persist
    log("start", args.bind, note="write" if args.write else "read-only")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    ended_at = None
    while not stopping.is_set():
        try:
            await asyncio.wait_for(stopping.wait(), 2)
        except asyncio.TimeoutError:
            pass
        life.iterm(api.alive())
        why = life.expired()
        if auth.must_exit:
            why = "too many failed logins"
        if hub.ended:
            ended_at = ended_at or time.time()
            if time.time() - ended_at > 3:
                why = "the tab was closed"
        if why:
            reason[0] = why
            break
    log("stop", note=reason[0])
    server.close()
    ctl.close()
    try:
        await hub.shutdown()  # every resized pane goes back before the state file goes
    except Exception:
        pass
    await api.stop()
    await hub.stop()
    for path in (args.ctl, state_path):
        try:
            os.unlink(path)
        except OSError:
            pass


async def restore_main(notes):
    """`--restore`: a server that died while a pane was resized left its original sizes in the state file; put the panes
    back and forget them. Prints RESTORED or NOTHING_TO_RESTORE."""
    import iterm2
    state_path = os.path.join(notes, "state", "termweb.json")
    state = core.read_state(state_path) or {}
    saved = state.get("reflow_orig") or {}
    if not saved.get("sizes"):
        print("NOTHING_TO_RESTORE", flush=True)
        return
    connection = await iterm2.Connection.async_create()
    app = await iterm2.async_get_app(connection)
    await apply_sizes(iterm2, app, saved.get("tab", ""), saved["sizes"])
    state.pop("reflow_orig", None)
    core.write_state(state_path, state)
    print(f"RESTORED\t{len(saved['sizes'])} panes", flush=True)


def main(argv):
    p = argparse.ArgumentParser(description="termweb server (started by termweb.py)")
    p.add_argument("--notes", required=True)
    p.add_argument("--restore", action="store_true", help="put back the panes a killed server left resized, then exit")
    for name in ("--bind", "--session", "--ctl"):
        p.add_argument(name)
    p.add_argument("--write", action="store_true")
    p.add_argument("--idle-min", type=float, default=30)
    p.add_argument("--max-hours", type=float, default=12)
    p.add_argument("--allow-node", action="append", default=[])
    args = p.parse_args(argv)
    if args.restore:
        asyncio.run(restore_main(args.notes))
        return
    if not (args.bind and args.session and args.ctl):
        p.error("--bind, --session and --ctl are required")
    try:
        core.check_bind(args.bind)
        if args.bind != core.tailnet_ip():  # also: the address must be THIS Mac's own Tailscale address
            raise core.TermwebError(f"refusing to bind {args.bind}: it is not this Mac's Tailscale IPv4")
    except core.TermwebError as e:
        refuse(str(e))
    try:
        asyncio.run(serve_main(args))
    except core.TermwebError as e:
        refuse(str(e))


if __name__ == "__main__":
    main(sys.argv[1:])
