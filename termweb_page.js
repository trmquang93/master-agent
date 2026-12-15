"use strict";
// Renders the master's iTerm tab. Terminal output is untrusted: only textContent is ever used (no innerHTML, no links).
(function () {
  const $ = (id) => document.getElementById(id);
  const BOLD = 1, FAINT = 2, ITALIC = 4, UNDER = 8, INVERSE = 16, STRIKE = 32, HIDDEN = 64, WIDE = 128;
  const ANSI = ["#000000", "#cd3131", "#0dbc79", "#e5e510", "#2472c8", "#bc3fbc", "#11a8cd", "#e5e5e5",
    "#666666", "#f14c4c", "#23d18b", "#f5f543", "#3b8eea", "#d670d6", "#29b8db", "#ffffff"];
  const palette = (n) => {
    if (n < 16) return ANSI[n];
    if (n < 232) { const k = n - 16, v = [0, 95, 135, 175, 215, 255]; return `rgb(${v[Math.floor(k / 36)]},${v[Math.floor(k / 6) % 6]},${v[k % 6]})`; }
    const g = 8 + (n - 232) * 10; return `rgb(${g},${g},${g})`;
  };
  const color = (c) => (c === null || c === undefined ? null : c === "dfg" ? "var(--fg)" : c === "dbg" ? "var(--bg)" : typeof c === "number" ? palette(c) : c);

  const state = { ws: null, mode: "read-only", typing: false, panes: {}, tree: null, sel: null, ended: false, tries: 0, maxInput: 60000, reflow: false, reflowSent: null, reflowTimer: 0 };
  const FONT_MIN = 6, FONT_MAX = 32, USER_MIN = 4, USER_MAX = 40, CW = 0.602;  // CW: glyph width per px of font, only if it cannot be measured
  const LINE_EM = 1.25, REFLOW_COLS = [20, 400], REFLOW_ROWS = [5, 200], REFLOW_WAIT_MS = 300;  // LINE_EM is .row's height; the limits are the server's
  const FILL_TAIL = /[ \u00b7]*\u00b7{3,}$/;  // tmux fill at the end of a history line

  // Per pane preferences (text size, raw) survive reloads. localStorage may be missing or full: never fatal.
  const prefKey = (id) => "termweb.pane." + id;
  function loadPrefs(id) {
    try { const o = JSON.parse(localStorage.getItem(prefKey(id)) || "{}"); return { fs: typeof o.fs === "number" ? o.fs : null, raw: o.raw === true }; } catch (e) { return { fs: null, raw: false }; }
  }
  function savePrefs(p) {
    try {
      if (p.userFs === null && !p.raw) localStorage.removeItem(prefKey(p.id));
      else localStorage.setItem(prefKey(p.id), JSON.stringify({ fs: p.userFs, raw: p.raw }));
    } catch (e) { /* ignore */ }
  }
  // Columns worth showing: the whole grid, or without the tmux fill (the server computes the crop).
  const useful = (p) => (p.raw ? p.cols : Math.max(1, Math.min(p.crop || p.cols, p.cols)));

  // Name shown for a pane: its title, else "Pane N" (its place in the list), never blank.
  function paneLabel(p) {
    const name = (p.name || "").replace(/[\u0000-\u001f\s]+/g, " ").trim();
    if (name) return name;
    const i = Object.keys(state.panes).indexOf(p.id);
    return "Pane " + (i < 0 ? 1 : i + 1);
  }

  function setStatus(text) { $("status").textContent = text; }
  function showMessage(text) { const m = document.createElement("div"); m.id = "msg"; m.textContent = text; $("main").replaceChildren(m); }

  // ---- panes
  function makePane(id) {
    const el = document.createElement("div"); el.className = "pane";
    const head = document.createElement("div"); head.className = "phead";
    const title = document.createElement("span"), dims = document.createElement("span");
    head.append(title, dims);
    const body = document.createElement("div"); body.className = "pbody";
    const hist = document.createElement("div"); hist.className = "hist"; hist.hidden = true;
    const term = document.createElement("div"); term.className = "term";
    body.append(hist, term); el.append(head, body);
    el.addEventListener("pointerdown", () => select(id));
    const prefs = loadPrefs(id);
    const p = { id, el, title, dims, body, hist, term, rows: [], lines: [], seq: 0, cols: 80, crop: 80, nrows: 24, cursor: [0, 0], fs: 12, bodyW: 0, userFs: prefs.fs, raw: prefs.raw, name: "", busy: 0, unseen: false, histStart: null, histTotal: 0 };
    // The box can change width without a window resize (layout switch, scrollbar, fonts): refit when its width moved.
    if (window.ResizeObserver) new ResizeObserver(() => { if (body.clientWidth !== p.bodyW) fit(p); else if (p.id === state.sel) reflowSoon(); }).observe(body);
    return p;
  }

  function renderRow(p, i) {
    const div = p.rows[i];
    const runs = p.lines[i] || [];
    const limit = useful(p);
    const cur = p.cursor[1] === i && p.id === state.sel && p.cursor[0] < limit ? p.cursor[0] : -1;
    const parts = [];
    let cell = 0, placed = false;
    outer: for (const [text, fg, bg, flags] of runs) {
      const chars = Array.from(text);
      const wide = (flags & WIDE) !== 0;
      for (const ch of chars) {
        if (cell >= limit) break outer;
        const span = document.createElement("span");
        span.textContent = ((flags & HIDDEN) || ch < " ") ? " " : ch;  // NUL (a never-written cell) and other control characters are blanks
        let f = color(fg), b = color(bg);
        if (flags & INVERSE) { const t = f || "var(--fg)"; f = b || "var(--bg)"; b = t; }
        if (cell === cur) { span.className = "cur"; placed = true; } else {
          if (f) span.style.color = f;
          if (b) span.style.background = b;
        }
        if (flags & BOLD) span.style.fontWeight = "700";
        if (flags & FAINT) span.style.opacity = ".6";
        if (flags & ITALIC) span.style.fontStyle = "italic";
        if (flags & (UNDER | STRIKE)) span.style.textDecoration = [(flags & UNDER) ? "underline" : "", (flags & STRIKE) ? "line-through" : ""].join(" ").trim();
        if (wide) { span.classList.add("wide"); cell += 2; } else cell += 1;
        parts.push(span);
      }
    }
    if (cur >= 0 && !placed) {
      if (cur > cell) { const pad = document.createElement("span"); pad.textContent = " ".repeat(cur - cell); parts.push(pad); }
      const c = document.createElement("span"); c.className = "cur"; c.textContent = " "; parts.push(c);
    }
    div.replaceChildren(...parts);
  }

  function ensureRows(p, n) {
    while (p.rows.length < n) { const d = document.createElement("div"); d.className = "row"; p.rows.push(d); p.term.append(d); }
    while (p.rows.length > n) p.rows.pop().remove();
  }

  function paneHead(p) {
    p.title.textContent = paneLabel(p);
    const u = useful(p);
    p.dims.textContent = u < p.cols ? `${u} of ${p.cols}x${p.nrows}` : `${p.cols}x${p.nrows}`;
  }

  function renderAll(p) { for (let i = 0; i < p.rows.length; i++) renderRow(p, i); }

  // Font size (px) at which `cols` cells of `cellWidth` (glyph width per px of font) exactly fill `boxWidth`: rounded down to
  // 1/100 px so the grid never passes the edge, then kept between the floor (the box scrolls sideways) and the cap.
  function fitSize(boxWidth, cols, cellWidth, floor, cap) {
    const raw = boxWidth / (cols * cellWidth);
    return Math.max(floor, Math.min(cap, Math.floor(raw * 100) / 100));
  }

  // The grid (cols x rows) that fills a box of boxWidth x boxHeight px with text of `fs` px: whole cells only, so it ends
  // within one cell of the edge on both axes and never passes it. Kept inside the limits the server clamps to.
  function reflowSize(boxWidth, boxHeight, fs, cellWidth, lineEm, colLimits, rowLimits) {
    const cols = Math.floor(boxWidth / (fs * cellWidth) + 1e-9), rows = Math.floor(boxHeight / (fs * lineEm) + 1e-9);
    return { cols: Math.max(colLimits[0], Math.min(colLimits[1], cols)), rows: Math.max(rowLimits[0], Math.min(rowLimits[1], rows)) };
  }

  // Glyph width per px of font, measured once from real text in the terminal font (a hidden span of 100 characters at 100px).
  let cellW = 0;
  function cellWidth() {
    if (cellW > 0) return cellW;
    const s = document.createElement("span"); s.className = "term";
    s.style.cssText = "position:absolute;visibility:hidden;left:0;top:0;font-size:100px;white-space:pre";
    s.textContent = "0".repeat(100);
    document.body.append(s);
    const w = s.getBoundingClientRect().width; s.remove();
    if (w > 0) cellW = w / 10000;
    return cellW || CW;
  }

  function fit(p) {
    if (!p.el.isConnected) return;
    const cs = getComputedStyle(p.body);
    p.bodyW = p.body.clientWidth;
    const w = p.bodyW - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);  // the box content width
    // Fit (userFs null) fills the width; rows past the box height scroll. A hand-set size (A-/A+) stays as set.
    p.fs = p.userFs !== null ? p.userFs : fitSize(w, useful(p), cellWidth(), FONT_MIN, FONT_MAX);
    p.term.style.fontSize = p.fs + "px"; p.hist.style.fontSize = p.fs + "px";
    if (p.id === state.sel) { drawTools(); reflowSoon(); }
  }

  // ---- reflow: ask the server to resize the REAL pane to the box at this text size (opt-in, write mode only)
  function reflowSoon() {
    if (!state.reflow) return;
    clearTimeout(state.reflowTimer);
    state.reflowTimer = setTimeout(sendReflow, REFLOW_WAIT_MS);
  }
  function sendReflow() {
    const p = state.panes[state.sel];
    if (!state.reflow || !p || !p.el.isConnected) return;
    const cs = getComputedStyle(p.body), px = (v) => parseFloat(v) || 0;
    const w = p.body.clientWidth - px(cs.paddingLeft) - px(cs.paddingRight), h = p.body.clientHeight - px(cs.paddingTop) - px(cs.paddingBottom);
    const g = reflowSize(w, h, p.fs, cellWidth(), LINE_EM, REFLOW_COLS, REFLOW_ROWS);
    const last = state.reflowSent;
    if (last && last.p === p.id && last.cols === g.cols && last.rows === g.rows) return;
    state.reflowSent = { p: p.id, cols: g.cols, rows: g.rows };
    send({ t: "reflow", p: p.id, cols: g.cols, rows: g.rows });
  }
  function setReflow(on) {
    state.reflow = on; state.reflowSent = null; clearTimeout(state.reflowTimer);
    if (on) sendReflow(); else send({ t: "reflow", off: true });
    drawTools();
  }

  function applySnap(m) {
    const p = state.panes[m.p]; if (!p) return;
    p.cols = m.cols; p.crop = m.crop || m.cols; p.nrows = m.rows; p.cursor = m.cursor; p.lines = m.lines; p.seq = m.seq;
    ensureRows(p, m.lines.length);
    for (let i = 0; i < m.lines.length; i++) renderRow(p, i);
    paneHead(p); fit(p); touch(p);
  }

  function applyDiff(m) {
    const p = state.panes[m.p]; if (!p) return;
    if (m.seq !== p.seq + 1) { send({ t: "snap", p: m.p }); return; }
    const old = p.cursor[1];
    p.seq = m.seq; p.cursor = m.cursor;
    const touched = new Set([old, m.cursor[1]]);
    for (const k of Object.keys(m.set)) { const i = Number(k); if (i < p.lines.length) { p.lines[i] = m.set[k]; touched.add(i); } }
    if (m.crop && m.crop !== p.crop) { p.crop = m.crop; renderAll(p); paneHead(p); fit(p); } else
      for (const i of touched) if (i >= 0 && i < p.rows.length) renderRow(p, i);
    touch(p);
  }

  function touch(p) { p.busy = Date.now(); if (p.id !== state.sel) { p.unseen = true; drawSwitch(); } }

  // ---- layout
  function select(id) {
    if (!state.panes[id] || state.sel === id) return;
    const old = state.panes[state.sel];
    state.sel = id; state.panes[id].unseen = false;
    for (const p of Object.values(state.panes)) { p.el.classList.toggle("sel", p.id === id); for (let i = 0; i < p.rows.length; i++) if (p === old || p.id === id) renderRow(p, i); }
    drawLayout(); drawSwitch(); drawTarget(); drawTools();
  }

  function build(node) {
    if (node.p) return state.panes[node.p].el;
    const box = document.createElement("div"); box.className = "split";
    box.style.flexDirection = node.v ? "row" : "column";
    for (const kid of node.kids) {
      const child = build(kid);
      child.style.flex = `${Math.max(1, kid.w || 1)} 1 0`;
      box.append(child);
    }
    return box;
  }

  function drawLayout() {
    if (!state.tree) return;
    const main = $("main");
    if (window.innerWidth < 900) {
      for (const p of Object.values(state.panes)) p.el.style.flex = "1 1 0";
      main.replaceChildren(state.panes[state.sel].el);
    } else {
      main.replaceChildren(build(state.tree));
    }
    for (const p of Object.values(state.panes)) fit(p);
  }

  function drawSwitch() {
    const box = $("switch"); box.replaceChildren();
    for (const p of Object.values(state.panes)) {
      const b = document.createElement("button");
      b.textContent = paneLabel(p);
      if (p.id === state.sel) b.className = "sel";
      if (p.unseen) { const d = document.createElement("span"); d.className = "dot"; d.textContent = " ●"; b.append(d); }
      b.addEventListener("click", () => select(p.id));
      box.append(b);
    }
  }

  function onLayout(m) {
    for (const id of Object.keys(m.panes)) {
      if (!state.panes[id]) state.panes[id] = makePane(id);
      const info = m.panes[id], p = state.panes[id];
      p.name = info.name; p.cols = info.cols; p.nrows = info.rows; paneHead(p);
    }
    for (const id of Object.keys(state.panes)) if (!m.panes[id]) dropPane(id);
    for (const p of Object.values(state.panes)) paneHead(p);  // labels depend on the pane's place in the list
    state.tree = m.tree;
    if (!state.sel || !state.panes[state.sel]) {
      const first = Object.keys(m.panes)[0];
      state.sel = null; if (first) select(first);
    }
    drawLayout(); drawSwitch(); drawTarget(); drawTools();
  }

  function dropPane(id) {
    const p = state.panes[id]; if (!p) return;
    p.el.remove(); delete state.panes[id];
    if (state.sel === id) { state.sel = null; const first = Object.keys(state.panes)[0]; if (first) select(first); }
  }

  // ---- input (write mode only; the server refuses input anyway when it was started without --write)
  function send(obj) { if (state.ws && state.ws.readyState === 1) state.ws.send(JSON.stringify(obj)); }

  function canType() { return state.mode === "write" && state.typing && state.sel && state.panes[state.sel]; }

  // The server's limit counts UTF-8 bytes (a frame is capped in bytes), so cut by bytes, never inside a character.
  function clipBytes(text, max) {
    const enc = new TextEncoder();
    if (enc.encode(text).length <= max) return text;
    let out = "", n = 0;
    for (const ch of text) { n += enc.encode(ch).length; if (n > max) break; out += ch; }
    return out;
  }

  function typeText(text) { if (canType() && text) send({ t: "in", p: state.sel, d: clipBytes(text, state.maxInput) }); }
  function pressKey(name) { if (canType()) send({ t: "key", p: state.sel, k: name }); }

  function drawTarget() {
    const p = state.panes[state.sel];
    $("target").textContent = state.typing && p ? `typing goes to: ${paneLabel(p)}` : "typing is off";
  }

  function setTyping(on) {
    state.typing = on;
    $("enable").textContent = on ? "Typing ON (tap to stop)" : "Enable typing";
    $("enable").classList.toggle("on", on);
    $("input").classList.toggle("off", !on);
    for (const el of [$("text"), $("type"), $("send"), ...document.querySelectorAll("#keys button")]) el.disabled = !on;
    drawTarget();
  }

  function setupInput() {
    const keys = [["Esc", "esc"], ["Tab", "tab"], ["^C", "ctrl-c"], ["^D", "ctrl-d"], ["←", "left"], ["↑", "up"], ["↓", "down"], ["→", "right"], ["Enter", "enter"], ["Bksp", "backspace"]];
    for (const [label, name] of keys) {
      const b = document.createElement("button"); b.textContent = label;
      b.addEventListener("click", () => pressKey(name)); $("keys").append(b);
    }
    $("enable").addEventListener("click", () => setTyping(!state.typing));
    $("type").addEventListener("click", () => { typeText($("text").value); $("text").value = ""; });
    $("send").addEventListener("click", () => {
      const text = $("text").value; if (text) typeText(text);
      pressKey("enter"); $("text").value = "";
    });
    $("input").classList.add("show"); $("enable").hidden = false;
    setTyping(false);  // always off on page load: a stray touch cannot type
  }

  // ---- history
  function onHist(m) {
    const p = state.panes[m.p]; if (!p) return;
    p.histStart = m.start; p.histTotal = m.total;
    const old = p.hist.dataset.text ? p.hist.dataset.text + "\n" : "";
    p.hist.dataset.text = m.lines.join("\n") + (old ? "\n" + old.slice(0, -1) : "");
    drawHist(p); p.hist.hidden = false;
    p.body.scrollTop = 0;
  }

  function drawHist(p) {
    const text = p.hist.dataset.text || "";
    p.hist.textContent = p.raw ? text : text.split("\n").map((l) => l.replace(FILL_TAIL, "")).join("\n");
  }

  // ---- text size and raw (top bar buttons act on the selected pane)
  function drawTools() {
    const p = state.panes[state.sel];
    $("raw").classList.toggle("on", !!p && p.raw);
    $("raw").setAttribute("aria-pressed", p && p.raw ? "true" : "false");
    $("fsfit").classList.toggle("on", !!p && p.userFs === null);
    $("fsfit").textContent = p && p.userFs === null ? `Fit ${Math.round(p.fs * 10) / 10}px` : "Fit";
    $("fsfit").title = p ? `text ${Math.round(p.fs * 10) / 10}px; Fit fills the width` : "fit the text to the width";
    $("reflow").classList.toggle("on", state.reflow);
    $("reflow").setAttribute("aria-pressed", state.reflow ? "true" : "false");
    $("reflow").textContent = state.reflow ? "Reflow on" : "Reflow";
    $("reflow").disabled = state.mode !== "write";
  }
  function setSize(delta) {
    const p = state.panes[state.sel]; if (!p) return;
    const base = p.userFs === null ? p.fs : p.userFs;  // one px from the current size, also from a fractional Fit size
    p.userFs = Math.max(USER_MIN, Math.min(USER_MAX, Math.round((base + delta) * 100) / 100));
    savePrefs(p); fit(p); drawTools();
  }
  $("fsdown").addEventListener("click", () => setSize(-1));
  $("fsup").addEventListener("click", () => setSize(1));
  $("fsfit").addEventListener("click", () => { const p = state.panes[state.sel]; if (!p) return; p.userFs = null; savePrefs(p); fit(p); drawTools(); });
  $("reflow").addEventListener("click", () => { if (state.mode === "write") setReflow(!state.reflow); });
  $("raw").addEventListener("click", () => {
    const p = state.panes[state.sel]; if (!p) return;
    p.raw = !p.raw; savePrefs(p); renderAll(p); paneHead(p); fit(p); drawTools();
    if (p.hist.dataset.text) drawHist(p);
  });

  $("histbtn").addEventListener("click", () => {
    const p = state.panes[state.sel]; if (!p) return;
    if (p.histStart === 0) { p.hist.hidden = true; p.hist.dataset.text = ""; p.hist.textContent = ""; p.histStart = null; return; }
    send({ t: "hist", p: p.id, end: p.histStart });
  });

  // ---- connection
  function handle(m) {
    switch (m.t) {
      case "hello":
        state.mode = m.mode; state.maxInput = m.max_input || 60000; drawTools();
        $("mode").textContent = m.mode === "write" ? "WRITE" : "READ-ONLY";
        $("mode").className = "badge " + (m.mode === "write" ? "rw" : "ro");
        if (m.mode === "write" && $("input").className.indexOf("show") < 0) setupInput(); else if (m.mode === "write") setTyping(false);
        break;
      case "layout": onLayout(m); break;
      case "snap": applySnap(m); break;
      case "diff": applyDiff(m); break;
      case "gone": dropPane(m.p); drawSwitch(); break;
      case "hist": onHist(m); break;
      case "end": state.ended = true; setStatus("the tab was closed"); break;
      case "err": state.reflowSent = null; setStatus(m.m); break;  // a refused size is asked again on the next debounce
    }
  }

  function connect() {
    const ws = new WebSocket("ws://" + location.host + "/ws");
    state.ws = ws;
    ws.onopen = () => { state.tries = 0; setStatus("live"); };
    ws.onmessage = (e) => { try { handle(JSON.parse(e.data)); } catch (err) { setStatus("bad message"); } };
    ws.onclose = () => {
      if (state.ended) return;
      if (state.typing) setTyping(false);
      state.reflow = false; state.reflowSent = null; clearTimeout(state.reflowTimer); drawTools();  // the server put the pane back
      state.tries += 1;
      if (state.tries > 8) { showMessage("Cannot connect. The link may be used up or expired: ask the master for a new one."); setStatus("offline"); return; }
      setStatus("reconnecting");
      setTimeout(connect, Math.min(1000 * state.tries, 5000));
    };
  }

  async function start() {
    const code = new URLSearchParams(location.hash.slice(1)).get("c");
    if (code) {
      history.replaceState(null, "", location.pathname);  // the code leaves the address bar at once
      try {
        const r = await fetch("/auth", { headers: { "X-Termweb-Code": code }, credentials: "same-origin", cache: "no-store" });
        if (!r.ok) { showMessage("This link is used up or expired: ask the master for a new one."); setStatus("denied"); return; }
      } catch (e) { showMessage("Cannot reach the server."); return; }
    }
    connect();
  }

  window.addEventListener("resize", () => { drawLayout(); });
  if (window.visualViewport) {
    // The visual viewport also shrinks when the user pinch-zooms: only follow it (keyboard) at scale 1, or zoom would resize the layout.
    const zoomed = () => window.visualViewport.scale > 1.01;
    const vv = () => { if (zoomed()) return; document.documentElement.style.setProperty("--vh", window.visualViewport.height + "px"); setTimeout(drawLayout, 50); };
    window.visualViewport.addEventListener("resize", vv); window.visualViewport.addEventListener("scroll", () => { if (!zoomed()) window.scrollTo(0, 0); });
  }
  setInterval(() => { /* clear the activity dot of the selected pane */ const p = state.panes[state.sel]; if (p && p.unseen) { p.unseen = false; drawSwitch(); } }, 2000);
  start();
})();
