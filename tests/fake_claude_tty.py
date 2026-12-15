"""A stand-in for the interactive claude TUI, for the opt-in real-tmux test: bracketed paste on, a `❯ ` input box,
Enter submits, a second of `esc to interrupt` while it works, then the box again. Every submitted message is
appended as one JSON line to FAKE_TTY_LOG (so paste fidelity can be checked). `/exit` quits with status 0."""
import json
import os
import sys
import termios
import time
import tty

fd = sys.stdin.fileno()
termios.tcgetattr(fd)
tty.setraw(fd)
out = sys.stdout


def show(text):
    out.write(text.replace("\n", "\r\n"))
    out.flush()


show("\x1b[?2004hWelcome\n❯ ")
buf, pasting, pending = "", False, b""
while True:
    data = os.read(fd, 65536)
    if not data:
        break
    pending += data
    while pending:
        if pending.startswith(b"\x1b[200~"):
            pasting, pending = True, pending[6:]
        elif pending.startswith(b"\x1b[201~"):
            pasting, pending = False, pending[6:]
        elif b"\x1b[200~"[:len(pending)] == pending or b"\x1b[201~"[:len(pending)] == pending:
            break  # a marker split across reads
        else:
            char, pending = pending[:1], pending[1:]
            if char in (b"\r", b"\n") and not pasting:
                text = buf
                buf = ""
                with open(os.environ["FAKE_TTY_LOG"], "a") as log:
                    log.write(json.dumps({"text": text}) + "\n")
                if text.strip() == "/exit":
                    sys.exit(0)
                show("\x1b[2J\x1b[H✻ Working… (3s · esc to interrupt)\n")
                time.sleep(float(os.environ.get("FAKE_TTY_WORK_S", "1")))
                show("\x1b[2J\x1b[Hanswered %d lines\n❯ " % (text.count("\n") + 1))
            else:  # tmux sends a pasted newline as CR; the TUI shows it as a line break
                buf += "\n" if pasting and char == b"\r" else char.decode("utf-8", "replace")
