"""Shared by worker.py and its two backends (worker_headless.py, worker_tmux.py): output lines, the worker's
folder and meta.json, condensed event rendering, the ledger of messages the tool typed. Not a CLI."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402

NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")
LINES = []  # printed once at the end, with the `do <TAG>:` hints


def out(*fields):
    LINES.append("\t".join(str(f) for f in fields))


def one_line(text):
    return str(text).replace("\r", "").replace("\n", "\\n").replace("\t", " ")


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
    """Ledger of what the tool typed into the worker (hashes only): the inbox hook must not return it as USER_MSG."""
    path = os.path.join(d, "sent.jsonl")
    common.append_line(path, {"h": common.echo_hash(text)})
    os.chmod(path, 0o600)


# -- condensed events (stream-json events and transcript records have the same assistant shape) -----------
def result_text(event):
    text = event.get("result")
    if not text:
        text = event.get("subtype") or "no text"
        if event.get("errors"):
            text += ": " + "; ".join(str(e) for e in event["errors"])
    return text


def result_line(name, event):
    return ["RESULT", name, "true" if event.get("is_error") else "false", one_line(result_text(event))]


def summary(block):
    inp = block.get("input") or {}
    for key in ("command", "file_path", "path", "pattern", "url", "description", "prompt"):
        if isinstance(inp.get(key), str):
            return one_line(inp[key])[:160]
    return one_line(json.dumps(inp, ensure_ascii=False))[:160]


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
                    text = block["text"].strip()
                    out("TEXT", name, one_line(text[:1500]) + ("..." if len(text) > 1500 else ""))
                elif block.get("type") == "tool_use":
                    out("TOOL", name, block.get("name", "?"), summary(block))
        elif kind == "result":
            out(*result_line(name, event))
            last_result = off
    return last_result
