#!/usr/bin/env python3
"""Stand-in for the tailscale CLI (BRIDGE_TAILSCALE): `ip -4`, `status --json`, `whois --json <ip>`.
Env: FAKE_TS_IP (default 100.64.0.7), FAKE_TS_DOWN=1 (no address), FAKE_TS_LOGIN, FAKE_TS_PEERS (JSON {ip: {login, node}}),
FAKE_TS_LOG (file: one line per whois call)."""
import json
import os
import sys

ip = os.environ.get("FAKE_TS_IP", "100.64.0.7")
login = os.environ.get("FAKE_TS_LOGIN", "me@example.com")
args = sys.argv[1:]
if args[:2] == ["ip", "-4"]:
    if os.environ.get("FAKE_TS_DOWN"):
        print("Tailscale is stopped.", file=sys.stderr)
        sys.exit(1)
    print(ip)
elif args[:2] == ["status", "--json"]:
    print(json.dumps({"Self": {"UserID": 7, "DNSName": "fake-mac.tail1.ts.net.", "TailscaleIPs": [ip]},
                      "User": {"7": {"LoginName": login}}}))
elif args[:2] == ["whois", "--json"]:
    if os.environ.get("FAKE_TS_LOG"):
        with open(os.environ["FAKE_TS_LOG"], "a") as f:
            f.write(args[2] + "\n")
    peers = json.loads(os.environ.get("FAKE_TS_PEERS", "{}"))
    peer = peers.get(args[2]) or ({"login": login, "node": "fake-mac"} if args[2] == ip else None)
    if not peer:
        print("no match", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"Node": {"ComputedName": peer["node"], "Name": peer["node"] + ".tail1.ts.net."},
                      "UserProfile": {"LoginName": peer["login"]}}))
else:
    sys.exit(2)
