# master-agent

> **This skill is superseded.** The same idea now lives in **[Master Agent](https://github.com/trmquang93/master-agent-app)**, a standalone terminal app that hosts the master and worker Claude Code sessions in one window. This repository is the earlier skill version and is no longer maintained.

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
- **Nothing gets missed:** a 10-minute sweep, a 1-minute PR check and a Stop-hook inbox, all run by one background script that stays silent until something changes, catch bot reviews, red CI, conflicts, merges and finished workers.
- **Several masters, one memory:** each conversation holds its own focus; decisions and rules are shared through one notes folder.
- **Safe by default:** no commits, pushes or merges unless you ask; secrets are never read or forwarded; a PR opens only after the change was verified by running it.

## Requirements

| Needs | Why |
| --- | --- |
| Claude desktop app (Code tab), or the plain CLI | The app gives session tools (`mcp__ccd_session__*`, `mcp__ccd_session_mgmt__*`, `mcp__ccd_pr__*`). In the CLI the master is `cli_<session id>` (new on every restart: `start` asks which focus to continue; attach with the user's word, `--force` inside the heartbeat window) and a worker is a real `claude` from `worker.py`, started in its project's folder (so that project's `CLAUDE.md` loads): `start`, `send`, `wait` (run with `run_in_background`: its exit wakes the master with the worker's `RESULT`; a foreground wait blocks the master's input for up to its timeout, and the user's typed messages queue behind it. The transcript is found under `CLAUDE_CONFIG_DIR`, then `~/.claude`, then any `~/.claude*`; with none for 30 s (`BRIDGE_TMUX_NOFILE_S`), an idle screen held for two polls gives a `RESULT` marked `[from the screen, no transcript found]`), `read`, `status`, `resume`, `stop` (also takes the worker out of its focus; `--keep` leaves it; an ended worker idle for 7 days is retired by `sweep.py`, `focus.py join` and `focus.py prune`), `viewer` (see Visible workers). One focus owns each worker: another master's `send`, `stop`, `resume` or `attach` is refused unless `--any-focus`. `--backend native` is the tmux worker plus a stable name and a checked address, so follow-ups go by `SendMessage` (see [Native workers](#native-workers-sendmessage)); `--backend headless` keeps the old invisible pipe (`read --follow`, and `attach`, which hands an idle worker's session to you as a `claude --resume` command; `start --resume` takes it back). Permissions: `bypassPermissions` by default (`--permission-mode` overrides); `BRIDGE_CLAUDE` picks another claude binary. State: `<notes>/workers/<name>/`. The tool only starts a session at the `--cwd` it is given and carries messages: no worktrees, claims, plan checks or git. Background `Agent`s stay for short read-only jobs (no cwd, so no project `CLAUDE.md`) |
| `tmux` (`brew install tmux`), optional iTerm | The default worker backend: each worker is an interactive `claude` in a pane of a dedicated tmux server (`-L bridge`). Without tmux `start` falls back to headless with a `NOTICE` line (`BRIDGE_BACKEND` set to anything but `tmux`/`headless` is an ERROR, never a silent fallback). The server ignores your `~/.tmux.conf` (`-f /dev/null`). iTerm only displays the panes (by default as a split of the master's own tab, see Visible workers) |
| `python3` (3.9+) | The helper scripts (stdlib only) |
| `gh` CLI, signed in | PR, review and CI status in the sweep (GitHub repos) |
| `glab` signed in, or a GitLab token | Merge requests of GitLab repos, see [GitLab and other repos](#gitlab-and-other-repos) |
| A git repository | The notes folder lives in `<repo>/.claude/session-bridge-notes/` |

## Install

```bash
git clone https://github.com/trmquang93/master-agent ~/.claude/skills/master-agent
```

The path matters: `SKILL.md` and the Stop hook call the scripts as `~/.claude/skills/master-agent/<script>`.

### Hooks

```bash
python3 -I ~/.claude/skills/master-agent/bridge.py hooks install
```

Plus the inbox Stop hook, so a worker's turn end reaches its master (add once to `~/.claude/settings.json`):

```json
{ "hooks": { "Stop": [ { "hooks": [ { "type": "command", "command": "python3 -I ~/.claude/skills/master-agent/bridge-inbox.py hook" } ] } ] } }
```

`hooks install` adds separate, tagged entries to `~/.claude/settings.json` (a backup goes to `~/.claude/session-bridge/settings-backup-*.json` first; your other hooks are untouched). It refuses a `--skill-dir` without `bridge-hook.py` (default: the folder `bridge.py` was run from), and each hook command exits 0 when the script is gone, so a moved or unmounted skill folder never blocks a session. `hooks uninstall` removes only ours: byte for byte the pre-install file when nothing else changed it since, else only our entries and the containers install created. A write aborts when the file changed while it ran.

| Event | Does (master sessions only) |
| --- | --- |
| SessionStart (startup, resume, clear, compact) | heartbeat; focus, workers, open items and next steps as context |
| UserPromptSubmit | one-line memory reminder; warns when the watch is off with work open |
| PreToolUse start_session | worktree start needs `Plan: <path>` of a plan approved with `plan.py` and unchanged since (sha256), or `Plan: <link> rev <N>` of a Claude Docs plan approved at that rev (`plan.py approve <sid> --rev <N>`; any other URL is denied), or `Plan: none (<reason>)`; a shared-checkout start that looks like planning (`PLANNING ONLY`, a `Plan:` title, a `-plan` name) needs a `Plan output:` line (no value: the worker chooses where to write; a path also works) or `Plan output: none (<reason>)`; overlap with another claim needs a worktree |
| PreToolUse archive_session/delete_session | denies archiving or deleting a planning session of this focus while its plan is `open` or `revising`: approve it (`plan.py approve <sid>`) or drop it with the user's reason (`plan.py drop <sid> --reason …`). `stop_session` and the sidebar are not gated |
| PreToolUse SendMessage | denies a send to a live session `claude agents --json` lists that is not one of this focus's native workers (a user's own session, another focus's worker, by name in any case or by a `uds:` path in any spelling; another registered master and anything the list does not hold pass; the list call times out after 3 s and then lets the send through), and to a native worker while the master's and the worker's permission modes would hold the message (see [Native workers](#native-workers-sendmessage)). Needs a re-run of `hooks install` after an update (`doctor` shows `hooks` as stale until then); `claude agents` failing lets the send through. The master's own subagents pass |
| PreToolUse Edit/Write/NotebookEdit/Bash | denies project edits, git writes (commit, push, merge, rebase, `reset --hard`, ...) and build/test commands run as a command, also behind `timeout`, `bash -c`, a full path or git's global options (not words inside a heredoc, quote or comment; `guard_bash` in `config.json` replaces the build list, an invalid one falls back to the default and `doctor` flags it). Best effort: a redirect, `tee` or `sed -i` into a project file is not caught. The master's own subagents (`agent_id` in the hook input) pass |
| PostToolUse start/list/get/archive_session | owns started workers (a brief with a `Plan output:` line marks a planning session: `PLAN_OPEN`; no path yet shows `<not reported>`), caches the session list, prunes archived workers, records branch/worktree/PR, prints `READ` lines |
| PostToolUse SendMessage/send_message | a message to a planning session (the user's answers) sets its plan to `revising`: `plan.py approve` waits until the plan file is newer, or for a Docs link a `--rev` newer than the one seen at attach (`--as-is "<why>"` when the answers did not change it) |
| Stop (`asyncRewake`) | background waiter: drains the inbox, runs the PR check (`sweep.py --fast`) every minute (`BRIDGE_PR_POLL_EVERY`, 0 = off) and the sweep every 10 min (`BRIDGE_SWEEP_EVERY`, 0 = off), wakes the idle master with what to act on. It is a background process, not a gate: the PR check's one `gh pr list` per GitHub repo (8 s cap) is its only network use besides the sweep's |

**Isolation.** The hooks run for every session, but act only for a session listed in `~/.claude/session-bridge/masters.json` that still holds its focus (`bridge.py start` adds it, `bridge.py stop` removes it). Every other session: exit 0, no output, no file read beyond that index (~25 ms). Off switches: `BRIDGE_HOOKS=off`, or the file `~/.claude/session-bridge/hooks-off`. Guards deny by default; `BRIDGE_GUARDS=warn` or the file `~/.claude/session-bridge/guards-warn` turns them into warnings.

The inbox Stop hook (`bridge-inbox.py hook`) runs after **every** session, appends one line to a local inbox file when the session belongs to a registered master, and always exits 0. No hook makes network calls.

For a worker a focus owns, the same hook also forwards what **you typed in that worker's own chat** (and question cards you answered there), so the master sees it as `USER_MSG <worker> <session> <time> <text>` before the worker's `STOPPED` line. It reads only transcript records the app marks `turnOrigin: human` since the last stop: briefs, master and peer messages, notifications, compaction summaries, interrupts and the output of `!` shell commands are left out (only `! <command>` is forwarded), and app reminders are stripped. Each message is cut to 300 characters, at most 5 per stop, with best-effort redaction of secret-looking text (keys, tokens, `password=…`, long hex or base64 runs). Sessions no focus owns, duty-focus strays and masters record nothing.

## Use

Say "act as the master agent" (or run `/master-agent`) in a session. It runs `bridge.py start`, reads the notes, and from then on starts planning sessions for new tasks and relays between you and its workers. `bridge.py stop` ends it; `bridge.py doctor` checks every moving part.

**A job in one call, like an `Agent`.** `worker.py run --name <n> --cwd <repo> --brief -` (brief on stdin; the other options of `start`) run with the Bash tool and `run_in_background`: it starts the worker, waits for the end of its turn, prints `RESULT <n> done|error` and the worker's whole final message as `REPORT <n> <line>` lines (secrets redacted, about 4000 characters, then `[truncated]`; the full text is `read --history`), and stops the pane, so the harness wakes the master with the answer and nothing is left running. `--keep` leaves the pane for you to watch or steer. A worker that needs you (folder-trust dialog, held message, permission prompt) returns its `NEEDS_USER` line at once, and `TIMEOUT` (`--timeout S`, default 3600) after that time, with the pane kept (`wait --full` collects it later); a `run` cut by SIGTERM or SIGINT stops the worker it started (`--keep`: leaves it) and prints `INTERRUPTED <n>`; `run` over a name that is running is refused, and over a stopped name it replaces that worker's old folder (its session can no longer be resumed). `run` stops the pane after the first turn, so a worker whose report is a question needs `run --keep`, then `ask`. `worker.py ask --name <n> --message <text|->` is the follow-up: `send` (same refusals, native types into the pane) plus the same wait and report, and it never stops the pane. `wait --full` prints the same `RESULT`/`REPORT` form for a worker started with `start`; `start`, `send` and `wait` remain for finer control. All three backends work (native follows tmux; its `mode-mismatch` lines do not stop `run`, which types into the pane). The Stop hook may still add a `STOPPED` line for the same turn.

Project-specific rules (PR flow, plan format, review bot, CD command) go in `<repo>/.claude/session-bridge-notes/notes.md` and `config.json`, not in the skill.

Example project rule, a done-check for projects whose workers run in their own worktrees with claims (in a shared checkout it adds nothing):

| Rule | Check |
| --- | --- |
| Scope check when a worker reports done | `git -C <worktree> diff --name-only <base>...HEAD` and `git -C <worktree> status --short`. A changed file outside the worker's claimed paths (`focus.py claim` keeps them in `<N>/focus/<id>/focus.json` under `claims`, each `{name, worker, paths}`), or an uncommitted stray file: ask the session why before relaying the result or asking for a PR |

### Visible workers (tmux)

**Master inside tmux (recommended: `tmux new -s master -c <project>`, then `claude`).** When the master runs in a pane of your own tmux (`$TMUX` and `$TMUX_PANE` name a pane of a live server, the pane's tty is the master's own terminal, tmux >= 3.3), the workers are panes of THAT server: no `bridge` server, no iTerm split, nothing global set on your tmux (`remain-on-exit` and the `pane-died` hook are pane options; your `~/.tmux.conf` applies to the worker panes). The first worker is `split-window -h -l 50%` to the right of the master pane, the next ones join it there (`-d`: the master keeps focus; a zoomed window stays zoomed). **Every worker is shown at once, all worker panes the same size**: the workers form a grid right of the master, shaped so the panes look balanced (about 2.5 columns per row: a terminal cell is about twice as tall as wide) while each keeps at least 58 columns and 8 rows (down to 40 columns when fewer columns would leave under 8 rows: right of a 200-column master, 6 workers make 2 columns of 3; a 193x104 area: 1 or 2 workers stacked, 4 in 2x2, 5 and 6 in 2 columns of 3, 9 in 3x3), and one `select-layout` with a layout string evens the whole grid after EVERY change: a worker started or resumed, `worker.py stop`, `viewer` (join-back after `--detach`). A worker count that does not fill the grid (5 in 2x3) leaves empty cells in the last column: a read-only **status board** pane (`board.py`, refreshed every 5 s: each worker's state busy/idle/dialog/ended, time since its transcript moved, its PRs from `focus.json`, the number of open items; plain text, no item text) takes them, so the worker panes stay equal. It is dropped when the workers fill the grid or are gone (also by `viewer --detach`) and comes back when needed or when you close it (`BRIDGE_TMUX_BOARD=0`: no board, the last column's workers are taller instead). The master pane keeps its width, iTerm and a phone (Termius) attach to the same window. `start`, `resume`, `stop` and `viewer` print `VIEW <n> workers <columns>x<rows>` (then `board` when the status board is shown). A border you dragged (or a zoom) is kept, `VIEW <n> workers manual layout`: the grid stays as you left it through every add and remove until you run `worker.py viewer --rebalance`, which evens it once; from then on every change evens it again. Detected when the panes are the same as at our last layout but their sizes differ and are no longer even (the mark is `@bridge_grid`, a pane option on the master pane); a pane you closed by hand is no drag. Workers that already sit in a window of their own (an older version's overflow window) are pulled into the grid on the next worker or `worker.py viewer`, and the empty window goes. Only a window narrower than 120 columns (`BRIDGE_TMUX_MIN_COLS`: a phone) or `--viewer plain|none` gives a worker a tmux window of its own (`new-window -d`, one per worker: `C-b n`). `--viewer cc` needs the `bridge` server: a NOTICE, then it acts as `split`. `worker.py viewer --detach` hides the grid (every worker pane is broken out into its own window, `@bridge_hidden`; the workers keep running and the master is full width: use it before attaching from a phone, or zoom with `C-b z`); `worker.py viewer` joins them back and evens the grid (`VIEWER_OPENED ... joined=N`; `VIEWER_ATTACHED` when the grid is there; a narrow screen keeps them apart, with a NOTICE). Each worker's `meta.json` has `server` (the socket path) and `master_pane`, so `send`, `read`, `status`, `stop`, `resume` and the pane-died hook (`_died --server <path>`) reach the right server from any shell, and workers started before (on `bridge`, no `server`) keep working. `$TMUX` set but unusable (stale `TMUX_PANE`, dead server, old tmux): a NOTICE with the reason, then the legacy mode below. `BRIDGE_TMUX_MASTER=0` turns master mode off. A pane command also unsets every scrubbed variable your server's environment holds (a pane gets the server's environment), and `TMUX` and `TMUX_PANE` (a worker never takes itself for a master). If the master later runs outside tmux, `worker.py viewer` prints a NOTICE naming the workers that live in your tmux (it shows only the `bridge` server). Known limits: a `claude` that exits within milliseconds of the split takes its pane along before the pane options are set: `start` prints `STARTED`, then a NOTICE (no pane-died `STOPPED`), `status` shows `gone`, `resume` works; a phone that becomes the latest client crushes a two-column window to its width (`viewer --detach`).

**Master not in tmux (legacy).** `worker.py start` puts each worker in a pane of the dedicated tmux server `bridge` (one session per focus). The first start splits the iTerm pane the master runs in to the right, in the same tab, and runs a plain `tmux attach` there (only when the master really is in that pane: `TERM_PROGRAM=iTerm.app`, not inside tmux, and `ITERM_SESSION_ID` names an iTerm session on the master's own terminal; a stale id from another terminal, VS Code or an old tmux is refused): the tab is two columns, the master on the left (full height, it keeps the keyboard) and all workers in ONE tmux window on the right, the same grid rule as above: every worker visible, all worker panes the same size (balanced panes, a status board in the empty cells, all of them re-evened after each start, resume and stop; a border you dragged stays until `worker.py viewer --rebalance`). A dead pane keeps its cell and its last screen until `stop` or `resume`. Workers an older version put in a second window are pulled in by the next start or `worker.py viewer`; the viewer then follows the workers if the window it showed went. Adding a worker never changes the window or the pane you are looking at. Other modes: `--viewer cc` is the old new iTerm window with native splits (`tmux -CC attach`), `--viewer plain` a new window with a normal attach, `--viewer none` no window. Not in iTerm (or a stale id), the pane not found or iTerm not running: a `NOTICE` line and the `cc` window instead, never a failed start. Only the client the tool opened is the viewer: your phone's Termius or your own `tmux attach` neither stops the split nor is detached by `--detach`. A split whose `tmux attach` failed prints a `NOTICE` with the reason and the command to run (never a second window). iTerm only displays: workers run and report with no window open, and you can type in any pane (what you type reaches the master as `USER_MSG`).

| You want | Do |
| --- | --- |
| Hide the right column | `worker.py viewer --detach` (legacy: tmux `C-b d` does the same). Closing the right pane with the mouse also only detaches the client: the workers live in the tmux server and survive. In `--viewer cc` mode **never close the window or its tabs**: iTerm then kills the tmux window and the claude panes in it (the session survives: `worker.py resume --name <n>`) |
| See the workers again | `worker.py viewer` (reopens the right pane when it was closed or detached; with one already open it does nothing: `VIEWER_ATTACHED`). iTerm asks once to let your terminal control it (Automation); refused: `VIEWER_FAILED` prints the command to run by hand, the workers keep running |
| First time in a folder | claude asks to trust it. The tool never answers: `NEEDS_USER <n> trust <hint>` (the dialog is unnumbered, the cursor starts on `No, exit`: nothing is typed, the pane stays alive), the brief waits in tmux's memory; pick Yes in the pane, then `worker.py send --name <n> --buffered` |
| A pane ended | tmux's `pane-died` hook (on the `bridge` server only, or a pane-level hook in your own tmux: no change to your settings) tells the master `STOPPED ... [pane ended, exit status S]`; `status` shows `dead` (screen kept) or `gone` (killed from outside); `resume` continues the same session and owner |
| Empty `bash` windows in the session | iTerm's `-CC` attach (`cc` mode) may add them; harmless (workers are never placed in them). Detach may also leave one blank iTerm window: close it |
| Send while it works | refused (`ERROR busy`): a message typed into a working pane joins that turn and gives one mixed answer. `--queue` overrides |

**Account rule.** A new worker runs under the same Claude account as its master. A tmux pane inherits the *server's* environment, and a server can outlive its starter (or be yours) holding another account's `CLAUDE_CONFIG_DIR`, so every worker pane command sets it explicitly to the master's value (`env CLAUDE_CONFIG_DIR=<dir>`), or removes it (`env -u CLAUDE_CONFIG_DIR`) when the master has none (default `~/.claude`). Plain `env`: no minimum tmux version. `resume` is the exception: `claude --resume` finds a session only in the config dir that holds it, so the pane runs under the account recorded for the worker, else the dir of its transcript (`acct=?` workers), else the master's, with a NOTICE when that is not the master's. `start`, `run` and `resume` also print a NOTICE when the server's value differs; `status` ends each row with `acct=default` or `acct=<config dir name>` (`?`: a worker started before this was recorded). Headless workers get the same value in their environment.

Messages the tool types are kept as hashes and a time in `workers/<name>/sent.jsonl`, so the master's own brief and `send` are not echoed back as `USER_MSG`: each entry covers one message, within 10 minutes (a later identical `ok` you type still arrives); the file is capped at 200 entries. Text is cleaned first (escape sequences and control characters removed: tmux would paste an ESC as `^[`). A message whose first non-blank character is `/` or `!` is refused unless `--raw` (a brief gets a `Brief:` first line instead). `send --force` types into a pane the tool takes for a dialog or busy by mistake. `worker.py` redacts secrets in every worker text it prints (screen, history, tool lines, results). The worker gets your environment minus every `CLAUDE*` and `BRIDGE_*` variable except `CLAUDE_CONFIG_DIR`, the provider/login ones (`CLAUDE_CODE_USE_BEDROCK|VERTEX|FOUNDRY`, `CLAUDE_CODE_SKIP_*_AUTH`, `CLAUDE_CODE_OAUTH_TOKEN`) and `BRIDGE_REGISTRY|SETTINGS`. Known gap: a message you type while the worker is busy is injected mid-turn and produces no `USER_MSG`. Env overrides: `BRIDGE_TMUX` (tmux command), `BRIDGE_TMUX_SOCKET` (default `bridge`), `BRIDGE_TMUX_MASTER=0` (never use the master's own tmux), `BRIDGE_TMUX_MIN_COLS` (default 120), `BRIDGE_OSASCRIPT`, `BRIDGE_BACKEND` (`tmux`|`headless`|`native`), `BRIDGE_NATIVE_ROW_S`.

### Web view of the master's tab (`termweb.py`)

Watch the master's iTerm tab (master and worker panes) from a phone on the same Tailscale network, and optionally type into it.

| Step | Command |
| --- | --- |
| Once (needs network) | `termweb.py setup`: private venv `~/.claude/session-bridge/termweb-venv` with `iterm2` (it brings `websockets`); iTerm needs Settings > General > Magic > Enable Python API |
| Start | `termweb.py start` (read-only) or `termweb.py start --write` (typing on). Prints `TERMWEB_STARTED ... http://<tailscale ip>:<port>/#c=<code>`: open it on the phone within 10 minutes; the first open burns the code (a new one: `termweb.py url`) |
| Look | `termweb.py status`, stop with `termweb.py stop`. It also stops after 30 minutes with nobody connected (`--idle-min`), 12 hours at most (`--max-hours`), or when the tab closes |

The page shows a READ-ONLY or WRITE badge. In write mode an "Enable typing" button (off on every page load) turns on a text field with Type (text only) and Send (text, then Enter; a multi-line paste is one send), and a key bar: Esc, Tab, Ctrl-C, Ctrl-D, arrows, Enter, Backspace. Input goes only to the pane selected in the page (its name is shown above the field). Phones show one pane at a time with a switcher (a dot marks activity); wide screens show the real split layout. History button: the pane's scrollback, 500 lines at a time. Text size: the page fills the box width with the pane's useful columns (the font size is measured from the real glyph width, 6 to 32 px, shown as `Fit 10.1px`; a pane that needs less than 6 px scrolls sideways) and pinch-zoom works; `A−`/`A+` set the size by hand (1 px a step, remembered per pane in the browser), `Fit` returns to fill. tmux fill (a window narrower than the iTerm pane leaves `·` to the right edge) is cropped: the server decides (`termweb_core.useful_width`: a run of 3+ `·` reaching the right edge on 90% of the non-blank rows, at least 3) and the header shows `60 of 186x36`; `Raw` shows the whole grid.

Reflow (write mode only, off on every page load): the `Reflow` button (label `Reflow on` when active) asks the server to resize the REAL iTerm pane selected in the page to the grid that fills the page's box at the current text size (whole cells: columns = box width / glyph width, rows = box height / line height; 20..400 x 5..200), so a smaller font (`A−`) shows more columns and rows instead of leaving empty space, like a terminal that follows its window. It changes what the Mac shows: iTerm moves the window and the dividers (a pane stacked in the same column takes the same width; the window can grow up to the screen). The server remembers every pane's original size before the first resize and puts them all back exactly (the window too) when you turn Reflow off, the page disconnects, the server stops (idle, `termweb.py stop`, SIGTERM) or, after a crash or kill -9, on the next `termweb.py stop` or `start` (the sizes wait in `state/termweb.json`, no secret). Choosing another pane in the page moves the resize to it and restores the first. Without `--write` the server refuses a resize like it refuses typing.

Security: the server binds ONLY this Mac's Tailscale IPv4 (it refuses 0.0.0.0, localhost, a LAN address and any other, and refuses to start without a Tailscale address); every connection must be a peer of the same Tailscale login (`tailscale whois`; `--allow-node <name>` narrows it); the one-time code travels in the URL fragment (never sent to the server or logged), is swapped for an HttpOnly SameSite=Strict cookie and compared in constant time; WebSocket and page requests need the cookie, an exact `Origin` and `Host`; 10 failed logins lock for a minute. Without `--write` the SERVER refuses every input and resize frame, whatever the page sends; with it, input is rate limited (50 frames/s) and one frame is at most 64 KB. The code and cookie are never written to a file or log (state: `<N>/state/termweb.json`, `termweb.log`, mode 0600, no secret in them). The page uses plain HTTP over the tailnet (WireGuard encrypts it; Safari shows "Not secure"); HTTPS via `tailscale serve` is not used. **Not promised: redaction.** Whatever the panes show (a `cat .env`, a pasted token) is sent to the page as is. A Tailscale ACL limiting this Mac's ports to the phone is the real fence; only you can add it. Typing from the phone and at the Mac into the same pane interleave.

It reads and types into iTerm sessions only: it never splits, closes or restarts a pane (`async_split_pane`, `async_close`, `async_restart` are absent, a test checks), and input is sent with broadcast suppressed. A master inside tmux is one iTerm session in the tab (the tmux client): the page shows it as one pane and typing reaches tmux's active pane. Scope is the master's own tab (the one holding `ITERM_SESSION_ID`, or `--session <uuid>`); a window's other tabs are not offered. Opt-in real test: `BRIDGE_REAL_ITERM_WEB=1` (its own throwaway iTerm window, this Mac's Tailscale address).

### Native workers (SendMessage)

`worker.py start --backend native` (or `BRIDGE_BACKEND=native`) starts the same tmux pane, `cli_<session id>` registration and Stop-hook results as the default, with `claude --name bw-<name>-<4 hex>`. The master then follows up with the `SendMessage` tool instead of typing into the pane: `worker.py target --name <n>` finds the session's row in `claude agents --json` (checked by session id, not by name) and prints `TARGET name=… to=uds:/tmp/cc-socks/<pid>.sock session=<id> agent=idle|busy|waiting class=<master>/<worker> last_peer=<s>s`; the master sends to exactly that `to=` and waits while `agent=busy`. Results still come as `STOPPED` and `wait`. No settings file and no `--setting-sources` are passed (your user settings and hooks stay in force), and nothing changes in `~/.claude/settings.json` or `~/.claude.json` (a new folder's trust dialog is still `NEEDS_USER`, answered by you in the pane). `worker.py send --pane` types into the pane as before and works in every mode.

**Every permission mode works.** A worker's default mode is the master's current one (read from the master's transcript; `--permission-mode` overrides). Claude Code delivers a peer message only between sessions of the same class, `bypass` (bypassPermissions) or `prompting` (every other mode); across classes the receiver holds it behind a dialog that expires after 5 minutes. Checked against the real CLI (2.1.347, a bypass sender into each mode): `plan`, `acceptEdits`, `default`, `manual` (written as `default` in transcripts), `dontAsk` and `auto` are all `prompting` and held the message (`CLASSES` in `worker_native.py` is the one place to correct it), and a hold is caught whatever the table says. Modes are read from each session's transcript, so a shift+tab on either side is seen on the next `target`, `status`, sweep or send. When a message would be held or blocked the worker still starts, `target` withholds `to=` and prints `NEEDS_USER` with the fix; nothing waits silently:

| Case | Line (found by `start`, `target`, `status`, the sweep, the guard) | One-step fix |
| --- | --- | --- |
| Master and worker in different classes | `NEEDS_USER <n> mode-mismatch master=<mode>/<class> worker=<mode>/<class> session=<name>` | `worker.py resume --name <n> --permission-mode <master mode>` (same session; the mode is compared with the one the worker has now, from its transcript; an idle running pane restarts, a busy one or one with a dialog is refused, and so is one with a typed draft or background work unless `--force`; the message says what would be lost), or shift+tab the master; meanwhile `send --pane` |
| A mode that cannot be read (no transcript, no record, unknown value) | `NEEDS_USER <n> mode-unknown which=master\|worker reason=<…> session=<name>` | `send --pane`, or for the worker `resume --permission-mode <m>` |
| A held message waits in the worker's pane | `NEEDS_USER <n> held session=<name> since=<s>s` | answer Deliver or Deny in the pane (`worker.py viewer`) within 5 minutes (the dialog is titled `Held message from another session`, its cursor starts on `Deny`, and `send --pane` into it is refused: Enter would pick Deny); a repo setting `crossSessionInbound: "hold"` makes every message wait this way |
| The worker waits on its own permission prompt | `NEEDS_USER <n> permission session=<name>` (`to=` is still printed) | answer it in the pane |
| A message was dropped (held 5 minutes, or denied) | the master's delivery notice; `status` shows `last_peer=<s>s` | run `target` again, tell the user, `send --pane` on their word |

`status` adds `NATIVE <n> agent=… class=… held=yes|no last_peer=…`; the sweep adds `NEEDS_USER <n> held|permission` once per change (one `claude agents --json` call, only for a focus with a native worker). A native worker's `target` is an ERROR (exit 2) for an unknown or stopped worker, one of another focus, a dead, gone or dialog pane, no row for the session (the session is not running) or two rows. `BRIDGE_NATIVE_ROW_S` (default 30) is how long `start` waits for the row.

### GitLab and other repos

The sweep watches the PRs of the notes repo and of every repo the focus's workers work in (found from each worker's worktree and remembered in the worker's record, so a removed worktree still places it; `focus.py own --worker <sid> --repo <abs path>` for a worker without one). A folder with no git, no remote, or a remote that is not on a known host is skipped without a word (a GitHub Enterprise or other host the sweep does not recognize stays skipped: only GitHub hosts known to `gh` and GitLab hosts, below, are read). A worker whose worktree is gone and sits in no git repo is never guessed to be the notes repo's: one `NEEDS_USER` line asks for `focus.py own --worker <sid> --repo <abs path>`. Lines of another repo end their first detail line with `repo=<folder>`; the CD (`cd_host`) and its alerts stay with the notes repo.

**PR check between sweeps.** Every `BRIDGE_PR_POLL_EVERY` seconds (default 60, 0 = off) the waiter (or `bridge-inbox.py watch`) runs `sweep.py --fast`: one `gh pr list --state all --limit 30` per GitHub repo (8 s cap, `BRIDGE_PR_CALL_S`; no ssh, no `git fetch`, no CD status, no GitLab) and prints `ROUTE` (bot "Not ready" or "Undecided"), `CONFLICT`, `CI_RED` (a failed check on the current head, once per head) and `MERGED` in the sweep's own format, from the same functions and state, so the 10-minute sweep never repeats a line and still does the rest (`DEPLOYED`, `ARCHIVE_READY`, CD, items). It is silent before the first full sweep and on any gh failure; the third failing poll in a row prints one `CD_ALERT fast-poll` line. The poll clock is a file (`state/last-pr-poll`), so a new waiter at every turn end does not restart it.

**Who owns a PR.** By PR number, branch or worktree in a worker's record; else the live CLI worker (tmux or native) whose pane runs in the PR's worktree (`#{pane_current_path}`: a CLI worker makes its worktree after it starts), which is then written to its record. A CLI worker with a name prints as `worker=<name>` (what `worker.py send --name` takes), any other as `worker=<id>`, `-` for nobody.

A repo whose `origin` host contains `gitlab`, or is listed in `gitlab_hosts` (self-hosted), is read as GitLab merge requests (same tags: `ROUTE`, `CONFLICT`, `MERGED`, ...; detail lines carry `provider=gitlab`; no review bot is read there; `ci=` shows the head pipeline only when glab or the API returns one). Set up one of:

1. `glab auth login --hostname <host>` (glab is used when installed; it holds its own login), or
2. export a token with `read_api` scope in the env var named by `gitlab_token_env` (default `GITLAB_TOKEN`) where the sweep runs. The token is sent only to `gitlab.com` and to hosts listed in `gitlab_hosts`, never to a host that merely contains "gitlab", and is never printed or stored.

```json
{ "gitlab_hosts": ["git.example.com"], "gitlab_token_env": "GITLAB_TOKEN" }
```

Limits of the REST fallback: it reads `<https|http>://<host>[:<port>]/api/v4` (an ssh or `git@host:` remote uses https on the default port), up to 5 pages of 100 open merge requests, and a GitLab served under a sub-path (`https://host/gitlab/...`) is not supported: use glab there.

Without a login or token (or with a "gitlab" host not in `gitlab_hosts`), the sweep prints one `NEEDS_USER` line per repo per day and keeps a `WAIT` line (shown with `--verbose`) so the sweep does not end `QUIET` while that repo's PRs are unwatched. A failing call is a `CD_ALERT` naming the repo, once per error text and again after 24 hours; a repo that keeps failing for 3 days gets one last notice and drops out of the alert until it recovers. Git never prompts in a sweep, each call is cut off after 90 s (30 s for repos other than the notes repo), and the sweep stops starting new repos after 150 s (`BRIDGE_SWEEP_BUDGET`); skipped repos are reported once and go first next time.

### Notes folder

| Path in `.claude/session-bridge-notes/` | Holds | Written by |
| --- | --- | --- |
| `notes.md` | shared memory: rules, facts, decisions; `## Log` keeps the newest 30 entries, older ones go to `archive/notes-log-<month>.md` | `memory.py` |
| `config.json` | `repo`; optional `docs`, `bot`, `cd_host` + `cd_command`, `deploy_prefixes`, `evidence_dir`, `guard_bash`, `gitlab_hosts`, `gitlab_token_env` | first start; then by hand |
| `focus/<id>/focus.json` | the focus: session, workers, claims, past work (archived workers kept 14 days) | scripts and hooks |
| `focus/<id>/items.json`, `open-items.md` | open items; the `.md` is generated (`open-items.legacy.md` keeps a hand-written one) | `items.py`, hooks |
| `focus/<id>/briefs/`, `agents/` | plans the master writes by hand (briefs go in the start prompt, never here); worker question files | master, workers |
| `focus/<id>/plans.json` | per plan file or Claude Docs link (key `pending:<sid>` until `plan.py attach` gives the reported file or link; a link is kept as `https://claude.ai/artifact/<id>`): planning worker, state (`open`, `revising`, `approved`, `dropped`), sha256 at approval (a link: the approved `rev` of its first tab, and `rev_seen` at attach); approved and dropped entries kept 60 days. SessionStart and each prompt list the pending ones as `PLAN_PENDING` | `plan.py`, hooks |
| `workers/<name>/` | CLI worker: `meta.json` (backend, cwd, session id, model, tmux pane, read offsets; in the master's own tmux also `server`, `master_pane`; native also `agent_name`, `pid`, `mode_offset`), `sent.jsonl` (hashes and times of what the tool typed); headless also `in` (fifo), `out.jsonl`, `err`, `pid`; all mode 0600 | `worker.py` |
| `state/sessions.json` | session list cache (fresh 10 min; in the plain CLI 1 min, then `claude agents` is asked again); the plain CLI has no List sessions, so the sweep (every 3rd) and `focus.py`/`reports.py` fill it from `claude agents --json --all` (each session as a bare id row and a `cli_<id>` row, `lastActivityAt` = its transcript's mtime, else `startedAt`) and no `SESSIONS` line is printed | PostToolUse hook; CLI: sweep |

`bridge.py start` adds the folder to `.git/info/exclude` when git does not ignore it yet (no `.git` in the project: it says `EXCLUDE_SKIPPED` and writes nothing). A project without git still works: pass `--notes <project>/.claude/session-bridge-notes`, the only path form `start` creates.

### Troubleshooting

| Symptom | Check |
| --- | --- |
| Nothing happens after a start | `bridge.py doctor`: every line should be `OK` |
| A hook blocks normal work | `touch ~/.claude/session-bridge/guards-warn` (warn only) or `.../hooks-off` (all off) |
| `ERROR NOT_ATTACHED: not a notes folder` | run `bridge.py start` from inside the project, or pass `--notes <project>/.claude/session-bridge-notes` (absolute; the only form a new notes folder is created at) |
| `NEED_SESSIONS` | call List sessions once: the hook caches it (plain CLI: never raised, `claude agents` is read instead; a `NOTICE` means it gave none) |
| `USER_MSG` missing | `bridge.py doctor`; the worker must be owned (`focus.py own`) and the text typed in its chat by you: a message sent by a session is never a `USER_MSG`. It arrives at that worker's next turn end |
| Archive denied: "is a planning session and its plan … is not approved yet" | the user approved it: `plan.py approve <sid>`; refused with "not rewritten since the answers" means the planning session has not rewritten the plan after the relayed answers (have it do so, or `--as-is "<why>"`); the user dropped it: `plan.py drop <sid> --reason "<their words>"` |
| Plan not reported, or reported at a wrong path (`PLAN_PENDING … <not reported>`; approve says "no plan file reported yet") | ask the planning session for the absolute path of its file, then `plan.py attach <sid> --path <file>` |
| `Plan:` start denied: "no approval recorded" or "plan changed after approval" | `plan.py approve --path <file>` (hand-written plan) or approve again after showing the user the new version |
| `Plan: <link>` start denied: "add `rev <N>`" or "approved rev A, brief rev B" | put the approved rev after the link (`Plan: <link> rev A`); the doc changed since: show the user `view sinceRev A`, then `plan.py approve <sid> --rev <B>`. Known gap: comments and diagram edits do not move a doc's rev, so a diagram changed after approval is not caught |
| `ERROR no row for session` / `two live rows` from `worker.py target` | the native session is not listed by `claude agents --json` (not started yet, ended: `status`, then `resume`), or two sessions share its name: stop the other one |
| `SendMessage` denied by the master-agent hook | the target is a live session you did not start, or the mode pair would hold the message (the reason says which); `worker.py target --name <n>` shows the current state. Not denied but never delivered: `target` shows `held` or `mode-mismatch` |
| `hooks` is `FIX` in `doctor` after an update | the `SendMessage` guard needs a new PreToolUse matcher: ask to re-run `bridge.py hooks install` (it edits your settings; only with your go-ahead) |
| `VIEW <n> workers manual layout` | you dragged a border or the layout was left alone: nothing is broken; `worker.py viewer --rebalance` evens the grid once (zoom: unzoom first) |
| `VIEWER_FAILED` | legacy mode only: no iTerm window or split, workers unaffected: run the printed `tmux -L bridge [-CC] attach -t '=bridge-<focus>'` in iTerm; `-1743` means System Settings > Privacy > Automation must allow your terminal to control iTerm |
| `NEEDS_USER <worker> trust` / `dialog` | a dialog waits in the pane (`trust`: folder trust; `dialog`: bypass-permissions notice or another): `worker.py viewer`, answer it, then `worker.py send --name <n> --buffered` if the brief was held |
| `status` says `gone` | the pane was killed from outside (closed iTerm tab, `kill-server`, reboot): `worker.py resume --name <n>` |
| A worker's stop shows as `UNOWNED` | it was registered by its raw session id (an older `worker.py`): `focus.py own --worker cli_<id>`; the inbox hook now also accepts the raw form |
| Watch silent | `bridge.py doctor` (watch, waiter); in a harness without async Stop hooks run `bridge-inbox.py watch` as a background process |

## Away mode

Optional and opt-in. The app refuses to start a session on a turn you did not write. Away mode never works around that: a refused start waits for you, and only if you enabled Away mode does the master start a background subagent for it instead. Leave it off if you do not want unattended work.

## Tests

```bash
python3 -I -m unittest discover -s tests
```

## License

MIT, see `LICENSE`.
