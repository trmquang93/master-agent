"""A stand-in for `claude -p --input-format stream-json --output-format stream-json`: one result per user line.

Test hooks (in the user text): `die` exits at once, `ask` ends the turn with a question, `tool` also runs a tool, `slow` takes 4 s.
FAKE_CLAUDE_LOG (a file) receives one JSON line per start: argv, cwd and whether the master's ids leaked in.
"""
import json
import os
import sys
import time

sid = (sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else "fake-%d" % os.getpid())


def emit(event):
    event["session_id"] = sid
    print(json.dumps(event), flush=True)


if os.environ.get("FAKE_CLAUDE_LOG"):
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as log:
        log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                              "leak": [k for k in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_EXECPATH") if k in os.environ]}) + "\n")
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
