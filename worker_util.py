"""Shared by worker.py and its backends (worker_headless.py, worker_tmux.py, worker_native.py): output lines, the
worker's folder and meta.json, condensed event rendering, the ledger of messages the tool typed, the text rules every
message obeys (clean_text, guard_text), the one redaction every printed worker text goes through, and the two
transcript facts native needs (last_permission_mode, last_peer_age). Not a CLI."""
import datetime
import importlib.util
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402

NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")
LINES = []  # printed once at the end, with the `do <TAG>:` hints


def out(*fields):
    LINES.append("\t".join(str(f) for f in fields))


def account():
    """The master's Claude account: its CLAUDE_CONFIG_DIR ('' = the default, ~/.claude). A worker always runs under it."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or ""


def resume_account(meta):
    """The CLAUDE_CONFIG_DIR a resumed session must run under ('' = unset = ~/.claude): `claude --resume <id>` finds the
    session only in the dir that holds it. The account recorded at start, else the dir whose projects/ holds the
    transcript, else the master's."""
    if "account" in meta:
        return meta["account"] or ""
    path = common.find_transcript(meta.get("session_id"))
    if not path:
        return account()
    root = os.path.realpath(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    default = os.path.realpath(os.path.expanduser("~/.claude"))
    if root == os.path.realpath(account() or default):  # the master's own dir
        return account()
    return "" if root == default else root


def acct_label(meta):
    """`default` or the config dir's basename, for `status` (`?`: a worker started before the account was saved)."""
    if "account" not in meta:
        return "?"
    return os.path.basename(meta["account"].rstrip("/")) or "default" if meta["account"] else "default"


def one_line(text):
    return str(text).replace("\r", "").replace("\n", "\\n").replace("\t", " ")


_inbox = []


def redact(text):
    """The one redaction of worker text (screen, transcript, results): bridge-inbox.py's, which the USER_MSG
    and STOPPED lines use too."""
    if not _inbox:
        spec = importlib.util.spec_from_file_location(
            "bridge_inbox", os.path.join(os.path.dirname(os.path.realpath(__file__)), "bridge-inbox.py"))
        _inbox.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(_inbox[0])
    return _inbox[0].redact(str(text))


# -- what may be typed into a worker ------------------------------------------
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.", re.S)
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def clean_text(text):
    """Every message and brief goes through this before it is hashed and typed: tmux's paste rewrites an ESC or
    other control character as the literal `^[` / `^C`, so the pane would show (and the transcript hold) other
    text than the ledger hash. Colour codes and other escape sequences are removed, any other control
    character is dropped, CR and CRLF become a newline; newline and tab stay."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return CONTROL.sub("", ANSI.sub("", text))


def guard_text(text, raw=False, brief=False):
    """A text whose first non-blank character is `/` or `!` would run a slash command or a shell line when it
    is typed into a pane (one line or many: `/compact\\nmore`, a brief that starts with a path). A message is
    refused unless `raw`; a brief gets a harmless first line, `Brief:`, so the text itself stays whole."""
    if raw or text.lstrip()[:1] not in ("/", "!"):
        return text
    if brief:
        return "Brief:\n" + text
    raise common.BridgeError("a message starting with / or ! would run a slash command or a shell line in the pane; "
                             "--raw sends it as it is")


# -- state ------------------------------------------------------------------
def folder(notes, name):
    if not NAME.fullmatch(name or ""):
        raise common.BridgeError(f"not a worker name (use [a-z0-9][a-z0-9_.-]*): {name}")
    return os.path.join(notes, "workers", name)


def meta_path(d):
    return os.path.join(d, "meta.json")


def load_meta(d):
    meta = common.load_json(meta_path(d), None)
    if meta is None:
        raise common.BridgeError(f"no such worker: {os.path.basename(d)}")
    return meta


def update_meta(d, **fields):
    with common.locked(os.path.join(d, "meta.lock")):
        meta = common.load_json(meta_path(d), {})
        meta.update(fields)
        common.write_json(meta_path(d), meta)
        os.chmod(meta_path(d), 0o600)
        return meta


def record_sent(d, text):
    """Ledger of what the tool typed into the worker (hashes and the time only): the inbox hook must not return
    it as USER_MSG. One entry covers one message: the hook consumes it when it matches, within a few minutes
    of the time here (bridge-inbox.py drop_echoes)."""
    path = os.path.join(d, "sent.jsonl")
    common.append_line(path, {"h": common.echo_hash(text), "t": round(time.time(), 3)})
    os.chmod(path, 0o600)


# -- transcript facts ---------------------------------------------------------
TAIL_CHUNK = 256 * 1024


def last_record(path, needle, test, since=0):
    """The last transcript record (a dict) at byte offset `since` or later for which `test(record)` holds, or None.
    Read from the end in chunks, and only lines holding the bytes `needle` are parsed: a transcript can be
    hundreds of MB and the answer is usually in the last chunk."""
    try:
        with open(path, "rb") as f:
            end, carry = f.seek(0, 2), b""
            while end > since:
                start = max(since, end - TAIL_CHUNK)
                f.seek(start)
                rows = (f.read(end - start) + carry).split(b"\n")
                carry = rows.pop(0) if start > since else b""  # the first line of a chunk may be cut: it goes with the next
                for raw in reversed(rows):
                    if needle in raw:
                        try:
                            record = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(record, dict) and test(record):
                            return record
                end = start
    except OSError:
        return None
    return None


def last_permission_mode(path, since=0):
    """The session's current permission mode: the last `{"type":"permission-mode","permissionMode":M}` record
    at byte offset `since` or later (a shift+tab writes a new one), or None."""
    found = last_record(path, b'"permission-mode"', lambda r: r.get("type") == "permission-mode"
                        and isinstance(r.get("permissionMode"), str) and r["permissionMode"], since)
    return found["permissionMode"] if found else None


def last_peer_age(path):
    """Seconds since the last message another session sent into this transcript (`turnOrigin` or `origin.kind`
    `peer`), or None when there is none or it has no readable time."""
    def peer(record):
        origin = record.get("origin")
        return record.get("turnOrigin") == "peer" or (isinstance(origin, dict) and origin.get("kind") == "peer")
    found = last_record(path, b'"peer"', peer)
    try:
        stamp = datetime.datetime.fromisoformat(str(found["timestamp"]).replace("Z", "+00:00"))
        return max(0, int((common.now() - stamp).total_seconds()))
    except (TypeError, KeyError, ValueError):
        return None


# -- condensed events (stream-json events and transcript records have the same assistant shape) -----------
def result_text(event):
    text = event.get("result")
    if not text:
        text = event.get("subtype") or "no text"
        if event.get("errors"):
            text += ": " + "; ".join(str(e) for e in event["errors"])
    return text


CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]")  # all but \n and \t: a line of a report stays one line
REPORT_CHARS = 4000  # the longest final message `--full` prints


def report_out(name, is_error, text):
    """`wait --full`, `run`, `ask`: `RESULT name done|error`, then the worker's whole final message as `REPORT name <line>`
    lines: redacted whole, then cut at REPORT_CHARS (the cut never hides a secret) with a closing `[truncated]` line."""
    text = CONTROL.sub("", redact(text)).strip() or "no text"
    out("RESULT", name, "error" if is_error else "done")
    for line in text[:REPORT_CHARS].split("\n"):
        out("REPORT", name, line.replace("\t", " "))
    if len(text) > REPORT_CHARS:
        out("REPORT", name, "[truncated]")


def result_out(a, text, is_error=False):
    """What `wait` prints for a finished turn: the one RESULT line, or with `--full` (a.full) the RESULT and REPORT lines."""
    if getattr(a, "full", False):
        report_out(a.name, is_error, text)
    else:
        out("RESULT", a.name, "true" if is_error else "false", one_line(redact(text)))


def result_line(name, event):
    return ["RESULT", name, "true" if event.get("is_error") else "false", one_line(redact(result_text(event)))]


def summary(block):
    inp = block.get("input") or {}
    for key in ("command", "file_path", "path", "pattern", "url", "description", "prompt"):
        if isinstance(inp.get(key), str):
            return one_line(redact(inp[key]))[:160]  # redacted whole, then cut: the cut never hides a secret
    return one_line(redact(json.dumps(inp, ensure_ascii=False)))[:160]


def render(name, events):
    """Condensed lines for the events; returns the byte offset after the last result shown, or None."""
    last_result = None
    for off, event in events:
        kind = event.get("type")
        if kind == "assistant":
            content = (event.get("message") or {}).get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip():
                    text = redact(block["text"].strip())
                    out("TEXT", name, one_line(text[:1500]) + ("..." if len(text) > 1500 else ""))
                elif block.get("type") == "tool_use":
                    out("TOOL", name, block.get("name", "?"), summary(block))
        elif kind == "result":
            out(*result_line(name, event))
            last_result = off
    return last_result
