# master-agent

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Run many Claude Code sessions from one chat.** `master-agent` turns a session into a *master (bridge)*: you talk to it, it plans, starts and steers worker sessions, follows their PRs through review and CI, and reports back. It never does the work itself.

```mermaid
flowchart LR
    You([You]) --> M[Master session]
    M -->|plan first| P[Planning session]
    M -->|confirmed plan| W1[Worker: feature A]
    M -->|confirmed plan| W2[Worker: feature B]
    W1 --> PR1[PR]
    W2 --> PR2[PR]
    PR1 & PR2 -->|review, CI, conflicts| M
    M -->|short status| You
```

## Why

- **Plan before build:** every new task starts with a planning session; implementation starts only after you confirm.
- **Nothing gets missed:** a 10-minute sweep and a Stop-hook inbox, both run by one background script that stays silent until something changes, catch bot reviews, red CI, conflicts and finished workers.
- **Several masters, one memory:** each conversation holds its own focus; decisions and rules are shared through one notes folder.
- **Safe by default:** no commits, pushes or merges unless you ask; secrets are never read or forwarded; a PR opens only after the change was verified by running it.

## Requirements

| Needs | Why |
| --- | --- |
| Claude desktop app (Code tab) | Uses its session tools: `mcp__ccd_session__*`, `mcp__ccd_session_mgmt__*`, `mcp__ccd_pr__*`. It does not work in the plain CLI |
| `python3` (3.9+) | The helper scripts (stdlib only) |
| `gh` CLI, signed in | PR, review and CI status in the sweep |
| A git repository | The notes folder lives in `<repo>/.claude/session-bridge-notes/` |

## Install

```bash
git clone https://github.com/trmquang93/master-agent ~/.claude/skills/master-agent
```

The path matters: `SKILL.md` and the Stop hook call the scripts as `~/.claude/skills/master-agent/<script>`.

### Stop hook (what it does, and why it is global)

The inbox needs a Stop hook so a worker's turn end wakes the right master. Add to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "Stop": [
      { "hooks": [ { "type": "command", "command": "python3 -I ~/.claude/skills/master-agent/bridge-inbox.py hook" } ] }
    ]
  }
}
```

The hook runs after **every** Claude Code session on the machine. It reads the session's id and working directory, appends one line to a local inbox file when the session belongs to a registered master, and always exits 0. It makes no network calls. It writes `~/.claude/session-bridge/bridges.json` (the registry) and files under `<repo>/.claude/session-bridge-notes/`. Remove the hook to turn the inbox off; the sweep still works.

## Use

Say "act as the master agent" (or run `/master-agent`) in a session. The session joins a focus, reads the notes, arms the watch, and from then on starts planning sessions for new tasks and relays between you and its workers.

Project-specific rules (PR flow, plan format, review bot, CD command) go in `<repo>/.claude/session-bridge-notes/notes.md` and `config.json`, not in the skill.

## Away mode

Optional and opt-in. The app refuses to start a session on a turn you did not write. Away mode never works around that: a refused start waits for you, and only if you enabled Away mode does the master start a background subagent for it instead. Leave it off if you do not want unattended work.

## Tests

```bash
python3 -I -m unittest discover -s tests
```

## License

MIT, see `LICENSE`.
