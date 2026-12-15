#!/usr/bin/env python3
"""Client for the opt-in real test (runs under the termweb venv python, which has `websockets`).
  real_termweb_client.py stream <url>                  auth with the one-time code, open the websocket, print every
                                                      message as one JSON line; frames to send come from stdin (JSON lines)
  real_termweb_client.py probe <url> <what>           one rejected attempt; prints {"result": ...}
    what: badcookie | badorigin | noorigin | badhost | reuse | nocode
Never prints the code or the cookie."""
import http.client
import json
import re
import sys
import threading
import urllib.parse

from websockets.sync.client import connect

mode, url = sys.argv[1], sys.argv[2]
what = sys.argv[3] if len(sys.argv) > 3 else ""
parts = urllib.parse.urlsplit(url)
host, port = parts.hostname, parts.port
code = urllib.parse.parse_qs(parts.fragment).get("c", [""])[0]
origin = f"http://{host}:{port}"


def auth(c, host_header=None):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"X-Termweb-Code": c} if c else {}
    if host_header:
        headers["Host"] = host_header
    conn.request("GET", "/auth", headers=headers)
    r = conn.getresponse()
    cookie = (r.getheader("Set-Cookie") or "").split(";")[0]
    r.read()
    return r.status, cookie


def ws(cookie, origin_header, host_header=None):
    headers = {"Cookie": cookie} if cookie else {}
    kw = {"origin": origin_header} if origin_header else {}
    if host_header:
        headers["Host"] = host_header
    return connect(f"ws://{host}:{port}/ws", additional_headers=headers, open_timeout=10, **kw)


def probe():
    if what == "reuse":
        s1, _ = auth(code)
        s2, _ = auth(code)
        return {"first": s1, "second": s2}
    if what == "nocode":
        return {"status": auth("")[0]}
    status, cookie = auth(code)
    assert status == 204, status
    try:
        if what == "badcookie":
            ws("tw=forged", origin)
        elif what == "badorigin":
            ws(cookie, "http://evil.example")
        elif what == "noorigin":
            ws(cookie, None)
        elif what == "badhost":
            ws(cookie, origin, "evil.example")
        return {"result": "CONNECTED"}
    except Exception as e:  # InvalidStatus carries the HTTP status
        return {"result": "refused", "status": getattr(getattr(e, "response", None), "status_code", None), "error": type(e).__name__}


def stream():
    status, cookie = auth(code)
    if status != 204:
        print(json.dumps({"t": "client_error", "auth": status}), flush=True)
        return
    sock = ws(cookie, origin)

    def reader():
        try:
            for raw in sock:
                print(raw if isinstance(raw, str) else json.dumps({"t": "binary"}), flush=True)
        except Exception as e:
            print(json.dumps({"t": "client_closed", "error": type(e).__name__}), flush=True)
    threading.Thread(target=reader, daemon=True).start()
    for line in sys.stdin:
        line = line.strip()
        if line == "quit":
            break
        if line:
            sock.send(line)
    sock.close()


if mode == "probe":
    print(json.dumps(probe()), flush=True)
else:
    stream()
