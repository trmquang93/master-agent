"""A fake iTerm API layer for termweb_core.Hub (no iTerm, no iterm2 package): panes with screen text, a recorded list
of what was sent, and queued events like the real monitors."""
import asyncio


class FakeIterm:
    def __init__(self, panes=("A", "B")):
        self.names = {p: f"pane-{p}" for p in panes}
        self.order = list(panes)
        self.screens = {p: [[[f"hello {p}", None, None, 0]]] for p in panes}
        self.sent = []
        self.resized, self.restored, self.originals = [], [], {}  # resize(pid, cols, rows) calls; restore() calls with what went back
        self.events = asyncio.Queue()
        self.watched = set()
        self.gone = False
        self.scrollback = [f"old line {i}" for i in range(1200)]

    # adapter interface
    async def layout(self):
        if self.gone or not self.order:
            return None
        kids = [{"p": p, "w": 10} for p in self.order]
        return {"tree": {"v": True, "kids": kids},
                "panes": {p: {"name": self.names[p], "cols": 80, "rows": 24} for p in self.order}}

    async def screen(self, pid):
        if pid not in self.screens:
            raise KeyError(pid)
        return {"lines": self.screens[pid], "cursor": [0, 0], "cols": 80, "rows": 24}

    async def send(self, pid, text):
        assert pid in self.order, "the hub sent input to a pane that is not in the tab"
        self.sent.append((pid, text))

    async def resize(self, pid, cols, rows):
        assert pid in self.order, "the hub resized a pane that is not in the tab"
        self.resized.append((pid, cols, rows))
        self.originals.setdefault(pid, (80, 24))

    async def restore(self):
        if self.originals:
            self.restored.append(dict(self.originals))
            self.originals = {}

    async def history(self, pid, end, count):
        total = len(self.scrollback)
        stop = total if end is None else min(end, total)
        start = max(0, stop - count)
        return total, self.scrollback[start:stop], start

    async def next_event(self):
        return await self.events.get()

    def watch(self, pid):
        self.watched.add(pid)

    def unwatch(self, pid):
        self.watched.discard(pid)

    # test controls
    def set_text(self, pid, *rows):
        self.screens[pid] = [[[r, None, None, 0]] for r in rows]
        self.events.put_nowait(("screen", pid))

    def add_pane(self, pid):
        self.names[pid] = f"pane-{pid}"
        self.order.append(pid)
        self.screens[pid] = [[[f"hello {pid}", None, None, 0]]]
        self.events.put_nowait(("layout",))

    def remove_pane(self, pid):
        self.order.remove(pid)
        self.screens.pop(pid, None)
        self.events.put_nowait(("layout",))

    def close_tab(self):
        self.gone = True
        self.order = []
        self.events.put_nowait(("layout",))
