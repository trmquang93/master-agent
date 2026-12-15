"""A stand-in for `claude -p --input-format stream-json --output-format stream-json`: one result per user line.
`claude agents --json` prints the JSON list in the file FAKE_AGENTS (exit 1 when it is unset or missing: claude
failing; FAKE_AGENTS_SLEEP seconds late). A row may carry `"pane": "%0"` instead of sessionId and name: they are filled from that pane's claude
command in FAKE_TMUX_STATE (--session-id or --resume, and --name), as a real session registers what it was started with.

Test hooks (in the user text): `die` exits at once, `ask` ends the turn with a question, `tool` also runs a tool, `slow` takes 4 s.
FAKE_CLAUDE_LOG (a file) receives one JSON line per start: argv, cwd and the CLAUDE*/BRIDGE_* variables that leaked in.
"""
import json
import os
import shlex
import sys
import time

ALLOWED = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
           "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_OAUTH_TOKEN", "BRIDGE_REGISTRY",
           "BRIDGE_SETTINGS")  # what a worker's environment may keep


def agents():
    time.sleep(float(os.environ.get("FAKE_AGENTS_SLEEP", "0")))  # a slow `claude agents`
    try:
        with open(os.environ["FAKE_AGENTS"]) as f:
            rows = json.load(f)
    except (KeyError, OSError, ValueError):
        sys.exit(1)
    try:
        with open(os.environ["FAKE_TMUX_STATE"]) as f:
            state = json.load(f)
    except (KeyError, OSError, ValueError):
        state = {}
    for row in rows:
        wanted = row.pop("pane", None)
        pane = next((p for p in state.get("panes", []) if p["id"] == wanted), None)
        if pane:
            argv = shlex.split(pane["command"])
            for flag, key in (("--session-id", "sessionId"), ("--resume", "sessionId"), ("--name", "name")):
                if flag in argv:
                    row[key] = argv[argv.index(flag) + 1]
    print(json.dumps(rows))
    sys.exit(0)


if sys.argv[1:3] == ["agents", "--json"]:
    agents()
sid = (sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else "fake-%d" % os.getpid())


def emit(event):
    event["session_id"] = sid
    print(json.dumps(event), flush=True)


if os.environ.get("FAKE_CLAUDE_LOG"):
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
        log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                              "leak": [k for k in os.environ if k.startswith(("CLAUDE", "BRIDGE_")) and k not in ALLOWED]}) + "\n")
emit({"type": "system", "subtype": "hook_started"})
turn = 0
for line in sys.stdin:
    try:
        text = json.loads(line)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        continue
    turn += 1
    if turn == 1:
        emit({"type": "system", "subtype": "init", "cwd": os.getcwd()})
    if "die" in text:
        sys.exit(3)
    blocks = [{"type": "text", "text": "working on turn %d" % turn}]
    if "tool" in text:
        blocks.append({"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}})
    emit({"type": "assistant", "message": {"role": "assistant", "content": blocks}})
    emit({"type": "system", "subtype": "hook_response"})
    if "slow" in text:
        time.sleep(4)
    answer = "turn %d line1\nline2: %s" % (turn, text)
    emit({"type": "result", "subtype": "success", "is_error": False,
          "result": answer + ("\nShall I continue?" if "ask" in text else "")})
