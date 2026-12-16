#!/usr/bin/env python3
"""Master sweep: collects the state and prints the ACTIONS this focus must take.

Everything that code can decide is decided here; the master only carries out the
printed actions (send a message, merge a docs PR, archive a session, spawn an agent).
A focus is told about its own workers' PRs. PRs that no focus owns, and the CD alerts, go to
the duty focus (the longest-attached live one). Each event is reported once; `--all` repeats them.

Actions (one per line, tab separated: ACTION, subject, detail):
  ROUTE          pr      bot "Not ready" or "Undecided" on the current head: send the findings to the
                         owning session (worker=<id or CLI worker name>, `-` when no focus owns the PR)
  CONFLICT       pr      merge conflict: tell the owning session
  CI_RED         pr      a check of the PR's current head failed (once per head): tell the owning session
  OPEN           pr      open PR in a project without a review bot (info)
  WAIT_BOT       pr      ready, the bot has not reviewed the current head (info)
  DRAFT          pr      still a draft (info)
  MERGE_DOCS     docs-pr docs PR out of draft: the master merges it (gh pr merge N --squash)
  MERGED         pr      merged since the last sweep; says whether a deploy is expected
  DEPLOYED       pr      its commit is live on staging and production
  ARCHIVE_READY  pr      merged, deployed if needed, worktree clean, evidence copied: archive the session
  DIRTY          pr      merged but its worktree has uncommitted files: ask the session
  EVIDENCE       pr      evidence folders copied to the main checkout
  CD_ALERT       cd      paused, failed run, or the poller is silent (duty only); also `sweep <root>: <error>`
                         when gh/glab/the GitLab API fails for a repo that has a remote (auth, network), or a
                         root was skipped because the sweep ran out of time. Once per (root, error text), again
                         after 24 h; a root failing for 3 days gets one last notice and drops out of the alert
                         (it is still tried, and speaks again once it recovers and fails anew). While it is
                         alerted but silent the sweep prints a WAIT line (verbose) and does not end QUIET
  NEEDS_USER     <root>  a GitLab repo with no glab login and no token, or a host that looks like GitLab but is not in
                         gitlab_hosts (the token is never sent there): what to set up. Once a day per repo. Also
                         once per worker whose repo cannot be told (its worktree is gone and sits in no git repo):
                         `focus.py own --worker W --repo P`. While a root still needs the user the sweep prints a
                         WAIT line (verbose) and never ends QUIET, so the inbox watch keeps running
  NEEDS_USER     <worker> a native worker (worker.py --backend native) of this focus whose pane shows the dialog of a held
                         message from another session (`held`) or waits on its own permission prompt (`permission`):
                         once per change; a WAIT line (verbose) keeps the sweep out of QUIET while it lasts. One
                         `claude agents --json` call per sweep, only when the focus has a native worker
  NOTES_LONG     notes   notes.md above its Log is over 120 lines (duty only, once a day)
  DUE            item    an items.py entry's due time has passed (once)
  STALE_ITEM     item    an items.py entry's session is archived (once)
  WAIT           name    a refused start still waits for the user, a root still needs the user, or a root keeps
                         failing and was alerted already (info)
  AGENT          name    Away mode: the user has not written for 2 sweeps; start the pending brief
                         as a background agent now, then `pending-start.py agent-start`
  REDISPATCH     name    Away mode: the process hosting a background agent is gone (restart);
                         start a new agent from the branch and the handoff note, then agent-start
  HOLD           item    Away mode: an `ask` item (a question, an approval such as a merge) stayed open for
                         2 sweeps with no user message; Away is on. Once per ask: one status line, never
                         re-ask it, go on with what needs no user, keep user-only steps held
  RUNNING / HELD / AWAY  info: recorded agents that are alive, asks still waiting on the user, the Away flag
  (no output)            nothing to do: silence means no change
  SESSIONS               every 3rd sweep: run part 2 (list_sessions + reports.py). Part 2 is the
                         fallback when the inbox watch is down; a STOPPED watch event runs it at once.
                         Never printed in the plain CLI: the sweep reads `claude agents` itself
  QUIET                  also printed when this focus has nothing open at all (no open PR, nothing
                         waiting on CD, no pending start or agent, and for the duty focus CD idle):
                         input for `bridge-inbox.py quiet`

Output is minimal: the actions, QUIET and SESSIONS when they apply, and nothing at all when there is
no change.
The waiting lines (WAIT, RUNNING, HELD, AWAY), the CD status and the `--- focus <id> duty=yes|no` footer
are printed only with `--verbose`: the master has nothing to do with them.

Usage: sweep.py --notes N [--all] [--init] [--verbose] [--fast]   (--init: treat merged PRs as already handled)
<notes>/config.json: repo (required); optional docs (docs repo), bot (review bot login),
cd_host + cd_command (run over ssh, prints the CD status; both or none), deploy_prefixes
(paths whose merge deploys), evidence_dir (default qa/evidence), gitlab_hosts (self-hosted GitLab host
names; a host containing "gitlab" is read as GitLab, but only gitlab.com and the listed hosts get the token), gitlab_token_env (name of the env var holding a GitLab
token, default GITLAB_TOKEN).
Repos watched: the notes repo plus every repo this focus's workers work in (a worker's `worktree`
tells its repo; `focus.py own --repo P` for a worker without one), de-duplicated by realpath. The repo
found from a worktree is written to the worker record (`repo`, `repo_auto`), so the worker keeps its
place after the worktree is removed; a worker with a worktree or --repo never falls back to the notes
repo (a worker with neither is the notes repo's). Each root
is handled alone with its own cwd. A root with no git, no remote, or a remote gh cannot place is
skipped without a word; a real failure on a root with a remote is a CD_ALERT naming the root, after
the other roots were reported. Git never prompts (no terminal, GIT_TERMINAL_PROMPT=0); every call is cut
off after 90 s (notes repo) or 30 s (other roots), and the whole sweep has a time budget
(BRIDGE_SWEEP_BUDGET, default 150 s, kept under the watch's 300 s kill): roots that did not fit are
skipped, reported once, and go first on the next sweep. Other repos report only the PRs of this focus's workers (the notes repo
also reports unowned ones to the duty), and have no CD: deploy tracking and CD_ALERT stay with the notes
repo. Output of another repo ends its first detail line with `repo=<folder name>`.
Provider by the origin host: a GitLab host (name contains "gitlab", or in gitlab_hosts) lists merge
requests, normalized to PR records (iid = number, source branch, merge commit, draft, conflicts, head
pipeline status as ci=, only when the API or glab returns one); anything else goes through gh (a host
that is neither GitHub nor GitLab-looking is skipped without a word). GitLab data comes from
`glab mr list -F json` (up to 5 pages of 100 open MRs) when glab is installed, else from the REST API v4
at <https|http>://<host>[:<http port>]/api/v4 (ssh remotes use https; a GitLab under a sub-path is not
supported here, use glab) with the token in the env var named by gitlab_token_env. The token is sent only
to gitlab.com and to hosts listed in gitlab_hosts, never to a host that merely contains "gitlab", and is
never printed or stored. No review bot is read on GitLab.
Detail lines of a GitLab repo carry `provider=gitlab`. PR numbers are kept per repo in the state
files: bare for the notes repo (older state stays valid), `<root>#<number>` for the others.
A repo that is not a git repository has no PR steps; every other check (docs PRs included) still runs.
--fast is the PR lane: the Stop-hook waiter and `bridge-inbox.py watch` run it every BRIDGE_PR_POLL_EVERY seconds
(default 60, 0 = off), between the full sweeps, so a bot review, a merge, a red check or a conflict is not left waiting
for the 10-minute sweep. It makes ONE `gh pr list --state all --limit 30` per GitHub root (8 s cap, BRIDGE_PR_CALL_S;
no ssh, no git fetch, no CD status, no docs repo, no GitLab; a merge adds one `gh pr view` for its files only when
deploy_prefixes are set) and prints ROUTE, CONFLICT, CI_RED and MERGED lines in the full sweep's format, from the same
functions and the same state files (routed, conflict, ci_red, merged), so a line is never printed twice and the full
sweep still does everything else (DEPLOYED, ARCHIVE_READY, WAIT lines, CD, items). Silent without a first full sweep
(no state yet), on any failure of a call; the 3rd failing poll of a root in a row prints one `CD_ALERT fast-poll`
line, then nothing until it recovers.
Owner of a PR: its number, branch or worktree in a worker record, else the live CLI worker (tmux or native) whose pane
runs in the PR's worktree (`tmux display-message #{pane_current_path}`; a CLI worker makes its worktree after it starts,
so no record has it). The worktree is then written to the worker's record. A CLI worker (`cli_<id>` with a name) prints
as `worker=<name>` (what worker.py takes), any other as `worker=<id>`, `-` when nobody owns the PR.
State: <notes>/focus/<id>/state/sweep-state.json, <notes>/state/duty-sweep-state.json.
"""
import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.dont_write_bytecode = True  # keep the skill folder clean
import bridge_common as common  # noqa: E402
import focus  # noqa: E402
import items  # noqa: E402

POLL_MAX_AGE_S = 300
NOTES_BODY_MAX = 120
SESSIONS_EVERY = 3  # part 2 (list_sessions) runs on every Nth sweep; the inbox watch covers the rest
HERE = os.path.dirname(os.path.realpath(__file__))
NOTES_CALL_S = 90      # one gh/glab/git call on the notes repo
OTHER_CALL_S = 30      # ... on any other root: one slow repo must not eat the sweep
SWEEP_BUDGET_S = float(os.environ.get("BRIDGE_SWEEP_BUDGET", 150))  # the watch kills a sweep at 300 s
ALERT_REPEAT_S = 24 * 3600   # the same error text of a root is alerted again after this
ALERT_DROP_S = 3 * 24 * 3600  # a root failing this long gets one last notice, then drops out
OPEN_PER_PAGE, OPEN_MAX_PAGES = 100, 5
FAST_CALL_S = float(os.environ.get("BRIDGE_PR_CALL_S", 8))  # the PR lane: one gh call, cut off at once
FAST_FIELDS = "number,title,isDraft,mergeable,headRefName,headRefOid,state,mergedAt,mergeCommit,reviews,statusCheckRollup"
FAST_LIMIT = 30         # PRs one fast poll reads, open and merged together
FAST_BUDGET_S = 30      # a fast poll starts no new root with less than the floor left of this
FAST_FAILS = 3          # failing polls of a root in a row before the one CD_ALERT line
RED_STATES = ("FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR")  # a check run's conclusion, or a status context's state
# Nothing in a sweep may wait for a person: git and its credential helpers get no prompt.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "true"}


def run(cmd, cwd=None, timeout=90):
    """(code, stdout, stderr). Own session (no terminal to prompt on); a call past its time is killed with
    everything it started, so a hung git or ssh cannot hold the sweep."""
    env = {**NO_PROMPT, **os.environ}  # the user's own settings win
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    except OSError as e:
        return 1, "", str(e)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return 1, "", f"timed out after {timeout:.0f} s"
    return p.returncode, out.strip(), err.strip()


class NoRemote(RuntimeError):
    """The folder has no remote gh can use: nothing to monitor, never an alert."""


class NeedsUser(RuntimeError):
    """A GitLab root without credentials or tool: only the user can set it up."""


NO_REMOTE_HINTS = ("no git remotes found", "none of the git remotes", "known github host")
AUTH_HINTS = ("auth login", "not logged in", "not authenticated", "no token", "unauthorized")
# 401 counts only as a status ("HTTP 401", "status: 401", a line starting with it), not inside a number or id.
AUTH_STATUS = re.compile(r"(?im)(?:\b(?:https?|status(?: code)?|error|code)\b[\s:=/\d.]*\b|^\s*)401\b")


def auth_problem(text):
    return any(h in text.lower() for h in AUTH_HINTS) or bool(AUTH_STATUS.search(text))


def one_line(text):
    return " ".join(str(text).split())


def scrub(text, *secrets):
    """Error text safe to print: no user:pass@ in a URL, no Authorization / token header value,
    and none of the secrets (the token, the credentials of the remote URL) wherever they appear."""
    text = re.sub(r"(?<=://)[^/@\s]+@", "", str(text))
    text = re.sub(r"(?i)\b(authorization|private-token|job-token)(\s*[:=]\s*)(bearer\s+|basic\s+)?\S+",
                  r"\1\2***", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def url_secrets(url):
    """The user and password a remote URL carries (they must never be printed)."""
    try:
        u = urllib.parse.urlsplit(url.strip())
        if u.scheme.lower() not in ("http", "https"):
            return []  # "git@host" is the ssh login name every user of the host shares, not a secret
        return [x for x in (u.username, u.password) if x]
    except ValueError:
        return []


def parse_remote(url):
    """(scheme, host, port, project path) of a git remote URL, without any credentials; None for a local path."""
    url = url.strip()
    if "://" in url:
        u = urllib.parse.urlsplit(url)
        try:
            port = u.port
        except ValueError:
            port = None
        host = (u.hostname or "").lower()
        scheme = u.scheme.lower()
        path = u.path
    else:
        m = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(?!//)(.+)$", url)
        if not m:
            return None
        scheme, host, port, path = "ssh", m.group(1).lower(), None, m.group(2)
    path = path.strip("/")
    path = path[:-4] if path.endswith(".git") else path
    if not host or not path:
        return None
    # An ssh port is not the web port: only an http(s) remote says where the API lives.
    return scheme, host, port if scheme in ("http", "https") else None, path


def api_url(remote, api_path):
    """The REST URL of a project. An ssh or git remote says nothing about the web side: https, default port."""
    scheme, host, port, project = remote
    if scheme not in ("http", "https"):
        scheme, port = "https", None
    netloc = f"{host}:{port}" if port else host
    return f"{scheme}://{netloc}/api/v4/projects/{urllib.parse.quote(project, safe='')}/{api_path}"


def parse_json(text, what):
    try:
        return json.loads(text or "[]")
    except ValueError:
        raise RuntimeError(f"{what}: output is not JSON") from None


def gh_json(args, cwd, timeout=NOTES_CALL_S):
    code, out, err = run(["gh"] + args, cwd=cwd, timeout=timeout)
    if code != 0:
        text = err or out
        if any(h in text.lower() for h in NO_REMOTE_HINTS):
            raise NoRemote(text)
        raise RuntimeError(f"gh {' '.join(args[:3])}: {text}")
    return parse_json(out, f"gh {' '.join(args[:3])}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The token goes to the host the remote names and nowhere else."""

    def redirect_request(self, *args, **kwargs):
        return None


class Root:
    """One repo folder whose PRs are watched. The notes repo keeps bare PR numbers in the state files
    (what older versions wrote); every other root keys them as '<path>#<number>'."""

    def __init__(self, path, notes):
        self.path, self.notes = path, notes
        self.name = re.sub(r"\s+", "_", os.path.basename(path) or path)
        self.provider, self.remote = "github", None
        self.trees, self.active, self.secrets = {}, False, []

    def key(self, number):
        return str(number) if self.notes else f"{self.path}#{number}"


def mr_record(m):
    """A GitLab merge request in the shape `gh pr list --json` gives."""
    # The list API may not carry the pipeline: ci= is filled only when the data has one, never guessed.
    pipeline = m.get("head_pipeline") or m.get("pipeline")
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    conflict = m.get("has_conflicts") or m.get("detailed_merge_status") == "conflict"
    sha = m.get("merge_commit_sha") or m.get("squash_commit_sha") or ""
    return {"number": m["iid"], "title": m.get("title") or "", "url": m.get("web_url", ""),
            "isDraft": bool(m.get("draft") or m.get("work_in_progress")),
            "mergeable": "CONFLICTING" if conflict else "MERGEABLE",
            "headRefName": m.get("source_branch", ""), "headRefOid": m.get("sha") or "",
            "mergeCommit": {"oid": sha}, "reviews": [], "ci": pipeline.get("status", "")}


def load_state(path):
    """(state, True when there was none yet)."""
    state = common.load_json(path, None)
    fresh = state is None
    state = state or {}
    # PR keys: "<number>" for the notes repo (as older versions wrote them), "<root>#<number>" for other repos
    state.setdefault("routed", {})      # pr -> review sha already routed
    state.setdefault("conflict", {})    # pr -> head sha already reported
    state.setdefault("ci_red", {})      # pr -> head sha whose red check was already reported
    state.setdefault("fast_fail", {})   # root -> failing PR-lane polls in a row
    state.setdefault("merged", {})      # pr -> {sha, deploy, deployed, closed}
    state.setdefault("docs", {})        # docs pr -> reported
    state.setdefault("cd_alert", "")
    state.setdefault("ticks", 0)        # sweeps so far: gates the SESSIONS line
    state.setdefault("questions", {})   # agents/<name>.md -> mtime already reported
    state.setdefault("notes_long", "")  # day NOTES_LONG was last printed (duty)
    state.setdefault("needs_user", {})  # root -> day its NEEDS_USER was last printed
    state.setdefault("failing", {})     # root -> {since, texts: {error text: when alerted}, dropped}
    state.setdefault("starved", [])     # roots the last sweep had no time for: first in line now
    return state, fresh


def worktrees(repo):
    """branch name -> worktree path"""
    _, out, _ = run(["git", "worktree", "list", "--porcelain"], cwd=repo)
    result, path = {}, None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line.startswith("branch refs/heads/") and path:
            result[line[18:]] = path
    return result


def find_owner(records, repo, number, branch="", tree="", key="prs", root_of=None):
    """(focus id, worker) of a PR: by its number, then its branch, then its worktree.
    Current workers come before removed ones. (None, None) when nobody owns it.
    root_of(worker) is the repo folder a worker works in: with it, only the workers of `repo` count,
    so two repos' #12 never meet. Without it (docs PRs) every worker counts."""
    held = [(r["id"], w) for r in records.values() for w in r["workers"]]
    held += [(r["id"], w) for r in records.values() for w in r.get("past_work", [])]
    if root_of:
        held = [(fid, w) for fid, w in held if root_of(w) == os.path.realpath(repo)]
    # The main checkout is shared, so being in it says nothing about who owns a branch.
    tree = os.path.realpath(tree) if tree else ""
    if tree == os.path.realpath(repo):
        tree = ""
    tests = [lambda w: number in w.get(key, [])]
    if branch:
        tests.append(lambda w: w.get("branch") == branch)
    if tree:
        tests.append(lambda w: bool(w.get("worktree")) and os.path.realpath(w["worktree"]) == tree)
    for matches in tests:
        for fid, worker in held:
            if matches(worker):
                return fid, worker
    return None, None


def bot_review(pr, bot):
    """(verdict, sha, first lines) of the bot's last review, or None."""
    reviews = [r for r in pr.get("reviews", []) if (r.get("author") or {}).get("login") == bot]
    if not reviews:
        return None
    body = reviews[-1].get("body") or ""
    sha = ""
    marker = "pr-reviewer:sha="
    if marker in body:
        sha = body.split(marker, 1)[1][:40].strip(" ->")
    # "Undecided, a maintainer needs to look" is not a pass: the bot will not merge it, so it
    # is routed like "Not ready" (otherwise it would be reported as clean).
    verdict = "NOT_READY" if ("Not ready" in body or "Undecided" in body) else "READY"
    text = body.split("<!--", 1)[0].strip()
    return verdict, sha, text


def red_checks(pr):
    """Names of the failed checks on the PR's head (GitHub's statusCheckRollup: check runs and status contexts)."""
    found = []
    for check in pr.get("statusCheckRollup") or []:
        if isinstance(check, dict) and (check.get("conclusion") in RED_STATES or check.get("state") in RED_STATES):
            found.append(str(check.get("name") or check.get("context") or "check"))
    return found


def who_of(worker):
    """worker=... of a line: a CLI worker with a name by that name (worker.py takes it), any other by its id."""
    if not worker:
        return "worker=-"
    named = worker.get("name") and worker["id"].startswith("cli_")
    return f"worker={worker['name'] if named else worker['id']}"


def cd_status(host, command):
    code, out, err = run(["ssh", "-o", "ConnectTimeout=15", host, command])
    if code != 0:
        return None, err or out
    info = {}
    for line in out.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            info[key.strip()] = value.strip()
    return info, out


def cd_problem(cd, cd_raw, host):
    if cd is None:
        return f"cannot reach {host}: {cd_raw[:120]}"
    problems = []
    if not cd.get("paused", "no").startswith("no"):
        problems.append("CD is paused")
    last = cd.get("last run", "")
    if "result=" in last and "result=ok" not in last and "result=running" not in last:
        problems.append("last run failed: " + last)
    poll = cd.get("last poll", "")
    try:
        stamp = datetime.datetime.strptime(poll.split()[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        age = (datetime.datetime.now(datetime.timezone.utc) - stamp).total_seconds()
        if age > POLL_MAX_AGE_S:
            problems.append(f"poller silent for {int(age)} s")
    except (ValueError, IndexError):
        problems.append("cannot read the last poll time: " + poll)
    return "; ".join(problems)


def live_sha(value):
    # "d2802d6be45a (live d2802d6be45a)" -> the live sha
    if "(live " in value:
        return value.split("(live ", 1)[1].rstrip(")").strip()
    return value.split()[0] if value else ""


def is_ancestor(repo, sha, tip):
    if not sha or not tip:
        return False
    code, _, _ = run(["git", "merge-base", "--is-ancestor", sha, tip], cwd=repo)
    return code == 0


def copy_evidence(repo, worktree, folder):
    """Copy evidence folders the main checkout lacks or that changed; returns names."""
    src = os.path.join(worktree, folder)
    dst = os.path.join(repo, folder)
    if not os.path.isdir(src) or os.path.realpath(worktree) == os.path.realpath(repo):
        return []
    copied = []
    for name in sorted(os.listdir(src)):
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if not os.path.isdir(s):
            continue
        s_count = sum(len(f) for _, _, f in os.walk(s))
        d_count = sum(len(f) for _, _, f in os.walk(d)) if os.path.isdir(d) else -1
        if s_count > d_count:
            shutil.copytree(s, d, dirs_exist_ok=True)
            copied.append(f"{name} ({s_count} files)")
    return copied


class Sweep:
    def __init__(self, a, notes, config, records, fid, duty):
        self.show_all, self.init, self.verbose = a.all, a.init, a.verbose
        self.notes, self.records, self.fid, self.duty = notes, records, fid, duty
        self.repo = config["repo"]
        self.docs = config.get("docs")
        self.bot = config.get("bot")
        self.cd_host, self.cd_command = config.get("cd_host"), config.get("cd_command")
        self.cd_configured = bool(self.cd_host and self.cd_command)
        self.prefixes = tuple(config.get("deploy_prefixes") or ())
        self.evidence = config.get("evidence_dir") or "qa/evidence"
        self.gitlab_hosts = {str(h).lower() for h in config.get("gitlab_hosts") or ()}
        self.token_env = config.get("gitlab_token_env") or "GITLAB_TOKEN"
        self.actions, self.infos, self.errors = [], [], []
        self.root_cache, self.learned = {}, {}  # worker id -> its repo folder (None: unknown); repos found this sweep
        self.failed, self.skipped = set(), []   # roots that failed this sweep; roots with no time left
        self.deadline = time.monotonic() + SWEEP_BUDGET_S
        self.floor = min(10.0, SWEEP_BUDGET_S / 4)  # less than this left: no new root
        self.fast = bool(getattr(a, "fast", False))  # the PR lane: see the module docstring
        self.learned_trees, self.pane_rows = {}, None  # worker id -> worktree seen from its pane; (cwd, focus, worker) of live CLI panes
        if self.fast:
            self.deadline = time.monotonic() + FAST_BUDGET_S
        self.mine_path = os.path.join(notes, "focus", fid, "state", "sweep-state.json")
        self.duty_path = os.path.join(notes, "state", "duty-sweep-state.json")

    def state_for(self, owner, root=None):
        """Where a PR's progress is recorded, or None when it is another focus's business.
        Only the notes repo has unowned PRs to report: another repo is watched for its workers' PRs."""
        if owner == self.fid:
            return self.mine
        if owner is None and self.duty and (root is None or root.notes):
            return self.unowned
        return None

    # -- the repos to watch --------------------------------------------------
    def main_root(self, path):
        """The main checkout of the repo `path` belongs to (a worktree or a folder inside it), or None."""
        p = os.path.realpath(path)
        while not os.path.isdir(p):  # a removed worktree: its parent folder may still tell
            if os.path.dirname(p) == p:
                return None
            p = os.path.dirname(p)
        code, out, _ = run(["git", "worktree", "list", "--porcelain"], cwd=p)
        if code or not out.startswith("worktree "):
            return None
        return os.path.realpath(out.splitlines()[0][9:])

    def worker_root(self, worker):
        """The repo folder a worker works in, or None when it has a worktree and cannot be placed.
        Its own --repo wins; else the repo of its worktree (remembered in the record, see remember_repos);
        else, with the worktree gone, the remembered repo, then the git repo around the vanished path.
        Only a worker with neither worktree nor repo is the notes repo's: a lost one is never guessed."""
        wid = worker["id"]
        if wid not in self.root_cache:
            repo, tree = worker.get("repo"), worker.get("worktree")
            place = lambda p: self.main_root(p) or os.path.realpath(p)
            root = None
            if repo and not worker.get("repo_auto"):
                root = place(repo)
            else:
                if tree and os.path.isdir(tree):
                    root = self.main_root(tree)
                    if root:
                        self.learned[wid] = root
                if root is None and repo:
                    root = place(repo)
                if root is None and tree:
                    root = self.main_root(tree)
                if root is None and not tree:
                    root = os.path.realpath(self.repo)
            self.root_cache[wid] = root
        return self.root_cache[wid]

    def remember_repos(self):
        """Write the repo found from a worktree to the worker record: once the worktree is removed it still tells."""
        if not self.learned:
            return
        with common.locked(os.path.join(self.notes, "state", "focus.lock")):
            record = focus.load_all(self.notes).get(self.fid)
            changed = False
            for worker in (record or {}).get("workers", []) + (record or {}).get("past_work", []):
                root = self.learned.get(worker["id"])
                if root and (not worker.get("repo") or worker.get("repo_auto")) and worker.get("repo") != root:
                    worker["repo"], worker["repo_auto"] = root, True
                    changed = True
            if changed:
                focus.save(self.notes, record)

    def owner(self, root, number, branch):
        """(focus id, worker) of a PR: find_owner, else the live CLI worker whose pane runs in the PR's worktree."""
        tree = root.trees.get(branch, "")
        fid, worker = find_owner(self.records, root.path, number, branch, tree, root_of=self.worker_root)
        if worker is None and tree and os.path.realpath(tree) != os.path.realpath(root.path):
            fid, worker = self.pane_owner(tree)
        return fid, worker

    def pane_owner(self, tree):
        """(focus id, worker) of the live CLI worker (tmux or native) whose pane runs in `tree` or below it, else
        (None, None). A CLI worker makes its worktree after it starts, so no record names it; its pane's working
        directory does. A worker of this focus keeps the worktree it was seen in (remember_trees)."""
        if self.pane_rows is None:
            self.pane_rows = self.worker_panes()
        tree = os.path.realpath(tree)
        for path, fid, worker in self.pane_rows:
            if path == tree or path.startswith(tree + os.sep):
                if fid == self.fid and not worker.get("worktree"):
                    self.learned_trees[worker["id"]] = tree
                return fid, worker
        return None, None

    def worker_panes(self):
        """(real working directory of the pane, focus id, worker record) of each live CLI worker some focus owns.
        One `tmux display-message` per worker, only when a PR has a worktree and no record owner."""
        rows, folder = [], os.path.join(self.notes, "workers")
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return rows
        import worker_tmux as tmuxb
        for name in names:
            try:
                meta = common.load_json(os.path.join(folder, name, "meta.json"), {})
            except common.BridgeError:
                continue
            sid, pane = meta.get("session_id"), meta.get("pane")
            if not sid or not pane or meta.get("stopped") or meta.get("backend") == "headless":
                continue
            found = next(((r["id"], w) for r in self.records.values() for w in r["workers"]
                          if w["id"] in ("cli_" + sid, sid)), None)
            if not found:
                continue
            tmuxb.bind(meta)
            try:
                raw = tmuxb.tmux("display-message", "-p", "-t", pane, "#{pane_dead}\t#{@worker}\t#{pane_current_path}",
                                 check=False)
            except common.BridgeError:
                break  # no tmux here
            parts = (raw or "").rstrip("\n").split("\t", 2)
            if len(parts) == 3 and parts[0] == "0" and parts[1] == meta.get("name") and parts[2]:
                rows.append((os.path.realpath(parts[2]), *found))
        return rows

    def remember_trees(self):
        """Write the worktree a worker was seen in (by its pane) to its record, so find_owner matches it next time."""
        if not self.learned_trees:
            return
        with common.locked(os.path.join(self.notes, "state", "focus.lock")):
            record = focus.load_all(self.notes).get(self.fid)
            changed = False
            for worker in (record or {}).get("workers", []):
                tree = self.learned_trees.get(worker["id"])
                if tree and not worker.get("worktree"):
                    worker["worktree"] = tree
                    changed = True
            if changed:
                focus.save(self.notes, record)

    def roots(self):
        """The notes repo first, then the roots the last sweep had no time for, then every other repo this
        focus's workers (current or removed) work in."""
        notes_root = os.path.realpath(self.repo)
        found, seen = [Root(notes_root, True)], {notes_root}
        mine = self.records.get(self.fid) or {}
        for worker in mine.get("workers", []) + mine.get("past_work", []):
            path = self.worker_root(worker)
            if path is None:
                self.unplaced(worker)
            elif path not in seen:
                seen.add(path)
                found.append(Root(path, False))
        starved = self.mine["starved"]
        found[1:] = sorted(found[1:], key=lambda r: r.path not in starved)
        return found

    def unplaced(self, worker):
        """A worker whose worktree is gone and sits in no git repo: its PRs cannot be watched. Said once."""
        if self.fast:
            return  # the full sweep says it
        seen = self.mine["needs_user"]
        key = f"worker:{worker['id']}"
        if self.show_all or key not in seen:
            seen[key] = "once"
            self.actions.append(("NEEDS_USER", worker["id"], (
                f"cannot tell which repo this worker works in (worktree {worker.get('worktree')} is gone, "
                f"and no git repo around it): its PRs are not watched. "
                f"Run `focus.py own --worker {worker['id']} --repo <absolute path of its repo>`")))

    def setup(self, root):
        """Decide whether the root has PRs to watch. Silent when it has no git, no remote, or no known host.
        Only git's own answer counts: a missing notes repo must still alert."""
        if not root.notes and not os.path.isdir(root.path):
            return  # a repo of work that is over
        code, _, err = run(["git", "rev-parse", "--git-dir"], cwd=root.path)
        if code and "not a git repository" in err:
            return
        if not code:
            c, out, _ = run(["git", "remote"], cwd=root.path)
            remotes = out.split()
            if c == 0 and not remotes:
                return
            if remotes:
                c, url, _ = run(["git", "remote", "get-url", "origin" if "origin" in remotes else remotes[0]],
                                cwd=root.path)
                root.remote = parse_remote(url) if c == 0 else None
                root.secrets = url_secrets(url) if c == 0 else []
        if root.remote:
            _, host, port, _ = root.remote
            if "gitlab" in host or host in self.gitlab_hosts or (port and f"{host}:{port}" in self.gitlab_hosts):
                root.provider = "gitlab"
        root.active = True

    def token_host(self, root):
        """True when the token may be sent to this root's host: gitlab.com, or a host listed in gitlab_hosts.
        A host that only contains "gitlab" is read as GitLab but is never trusted with the token."""
        _, host, port, _ = root.remote
        return host == "gitlab.com" or host in self.gitlab_hosts or bool(port and f"{host}:{port}" in self.gitlab_hosts)

    def tag(self, root, detail):
        """Name the repo (and the provider) on the first line of a detail when it is not plain notes-repo GitHub."""
        marks = ([] if root.notes else [f"repo={root.name}"]) + (["provider=gitlab"] if root.provider == "gitlab" else [])
        if not marks:
            return detail
        first, sep, rest = detail.partition("\n")
        return f"{first} {' '.join(marks)}".strip() + sep + rest

    # -- PR sources: GitHub through gh, GitLab through glab or the REST API ----
    def call_s(self, root=None):
        """Time one call may take: its cap, or what the sweep's budget has left (never under the floor)."""
        cap = OTHER_CALL_S if root is not None and not root.notes else NOTES_CALL_S
        return max(min(cap, self.deadline - time.monotonic()), self.floor)

    def out_of_time(self):
        return self.deadline - time.monotonic() < self.floor

    def list_prs(self, root, state, fields):
        if root.provider == "github":
            args = ["pr", "list", "--state", state]
            limit = {"merged": "20", "all": str(FAST_LIMIT)}.get(state)
            return gh_json(args + (["--limit", limit] if limit else []) + ["--json", fields],
                           root.path, FAST_CALL_S if state == "all" else self.call_s(root))
        if state == "merged":
            raw, _ = self.gitlab_get(root, ["mr", "list", "-F", "json", "--merged", "--per-page", "20"],
                                     "merge_requests?state=merged&order_by=updated_at&per_page=20")
        else:  # glab lists the opened ones by default
            raw = []
            for page in range(1, OPEN_MAX_PAGES + 1):
                data, more = self.gitlab_get(
                    root, ["mr", "list", "-F", "json", "--per-page", str(OPEN_PER_PAGE), "--page", str(page)],
                    f"merge_requests?state=opened&per_page={OPEN_PER_PAGE}&page={page}", OPEN_PER_PAGE)
                raw += data if isinstance(data, list) else [data]
                if not more:
                    break
        try:
            return [mr_record(m) for m in raw]
        except (KeyError, TypeError, AttributeError):
            raise RuntimeError(f"GitLab {root.remote[1]}: unexpected merge request data") from None

    def pr_files(self, root, number):
        if root.provider == "github":
            return [f["path"] for f in gh_json(["pr", "view", str(number), "--json", "files"], root.path,
                                               self.call_s(root)).get("files", [])]
        data, _ = self.gitlab_get(root, None, f"merge_requests/{number}/changes")
        try:
            return [c.get("new_path", "") for c in data.get("changes", [])]
        except (TypeError, AttributeError):
            raise RuntimeError(f"GitLab {root.remote[1]}: unexpected merge request data") from None

    def gitlab_get(self, root, glab_args, api_path, full_page=0):
        """(JSON, more pages?) from GitLab for a root: glab when installed, else the REST API with the token in
        $gitlab_token_env. The token is only held in memory for the request; nothing printed or stored carries it."""
        scheme, host, port, project = root.remote
        shown = f"{host}:{port}" if port else host
        glab = shutil.which("glab")
        if glab:
            args = [glab] + glab_args if glab_args else [glab, "api", f"projects/{urllib.parse.quote(project, safe='')}/{api_path}"]
            code, out, err = run(args, cwd=root.path, timeout=self.call_s(root))
            if code != 0:
                text = scrub(err or out, os.environ.get(self.token_env, ""), *root.secrets)
                if auth_problem(text):
                    raise NeedsUser(f"glab cannot sign in to {shown}: run `glab auth login --hostname {host}`")
                raise RuntimeError(f"glab {' '.join(args[1:3])}: {one_line(text)}")
            data = parse_json(out, f"glab {' '.join(args[1:3])}")
            return data, bool(full_page and isinstance(data, list) and len(data) >= full_page)  # glab gives no header
        if not self.token_host(root):
            raise NeedsUser(f"{shown} looks like GitLab but is not in gitlab_hosts, so no token is sent there: add it to "
                            f"gitlab_hosts in config.json, or install glab and run `glab auth login --hostname {host}`")
        token = os.environ.get(self.token_env, "")
        if not token:
            raise NeedsUser(f"no GitLab access for {shown}: install glab and run `glab auth login --hostname {host}`, "
                            f"or export {self.token_env} (a token with read_api scope) where the sweep runs")
        request = urllib.request.Request(api_url(root.remote, api_path),
                                         headers={"PRIVATE-TOKEN": token, "User-Agent": "master-agent-sweep"})
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=self.call_s(root)) as r:
                more = bool((r.headers.get("X-Next-Page") or "").strip())
                return parse_json(r.read().decode("utf-8", "replace"), f"GitLab API {shown}"), more
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"GitLab API {shown}: HTTP {e.code} for {project}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RuntimeError(scrub(f"GitLab API {shown}: {one_line(e)}", token, *root.secrets)) from None

    def problem(self, key, text):
        """A failure of a root (or of the docs repo). Alerted once per error text, again after 24 h; after 3 days
        of failing one last notice and then silence until it recovers. While alerted but silent: a WAIT line."""
        text = one_line(scrub(text))[:300]
        now = int(time.time())
        entry = self.mine["failing"].setdefault(key, {"since": now, "texts": {}, "dropped": False})
        self.failed.add(key)
        if entry["dropped"] and not self.show_all:
            return
        if not entry["dropped"] and now - entry["since"] >= ALERT_DROP_S:
            entry["dropped"] = True
            self.errors.append(f"{key}: still failing after 3 days, no longer reported: {text}")
            return
        last = entry["texts"].get(text)
        if self.show_all or last is None or now - last >= ALERT_REPEAT_S:
            entry["texts"][text] = now
            entry["texts"] = dict(sorted(entry["texts"].items(), key=lambda kv: kv[1])[-5:])
            self.errors.append(f"{key}: {text}")
        else:
            self.infos.append(("WAIT", key, f"still failing, alerted already: {text}"))

    def guard(self, root, step, *args):
        """Run one PR step of a root; whatever fails stays that root's business."""
        try:
            step(root, *args)
        except NoRemote:
            root.active = False  # a remote that is not a known host: nothing to watch
        except NeedsUser as e:
            root.active = False
            # Only the user can fix it: said once a day, and the WAIT line keeps the sweep out of QUIET so the
            # inbox watch (and with it this root's PRs) is not given up on while they are unwatched.
            self.infos.append(("WAIT", root.path, f"needs the user: {e}"))
            seen = self.mine["needs_user"]
            today = datetime.date.today().isoformat()
            if self.show_all or seen.get(root.path) != today:
                self.actions.append(("NEEDS_USER", root.path, str(e)))
                seen[root.path] = today
        except RuntimeError as e:
            root.active = False
            self.problem(root.path, str(e))
        except (ValueError, KeyError, TypeError, AttributeError) as e:  # a tool printed something unexpected
            root.active = False
            self.problem(root.path, f"unexpected output ({type(e).__name__})")

    def run(self):
        self.mine, _ = load_state(self.mine_path)
        self.unowned, self.unowned_fresh = load_state(self.duty_path) if self.duty else (None, False)
        roots = self.roots()
        self.remember_repos()
        for root in roots:
            if not root.notes and self.out_of_time():
                self.skip(root)
                continue
            self.setup(root)
            if root.active:
                run(["git", "fetch", "-q", "origin"], cwd=root.path, timeout=self.call_s(root))
                root.trees = worktrees(root.path)
                self.guard(root, self.open_prs)
        if self.docs:
            try:
                self.docs_prs()
            except NoRemote:
                pass
            except RuntimeError as e:
                self.problem(self.docs, str(e))
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                self.problem(self.docs, f"unexpected output ({type(e).__name__})")
        cd, cd_raw = cd_status(self.cd_host, self.cd_command) if self.cd_configured else (None, "")
        staging = live_sha(cd.get("staging", "")) if cd else ""
        production = live_sha(cd.get("production", "")) if cd else ""
        for root in roots:
            if root.active:
                if not root.notes and self.out_of_time():
                    self.skip(root)
                    continue
                self.guard(root, self.merged_prs, staging, production)
        self.mine["starved"] = [r.path for r in self.skipped]
        for key in [k for k in self.mine["failing"] if k not in self.failed]:
            del self.mine["failing"][key]  # recovered (or no longer a root with a remote)
        if self.duty and self.cd_configured:
            alert = cd_problem(cd, cd_raw, self.cd_host)
            if alert and (self.show_all or alert != self.unowned["cd_alert"]):
                self.actions.append(("CD_ALERT", "cd", alert))
            self.unowned["cd_alert"] = alert
        self.remember_trees()
        self.pending_starts()
        self.questions()
        self.native_workers()
        self.open_items()
        if self.duty:
            self.notes_long()
        # The first sweeps after a start are by hand or just after a check, so the first SESSIONS is the 3rd.
        self.sessions_due = self.mine["ticks"] % SESSIONS_EVERY == SESSIONS_EVERY - 1
        if self.sessions_due or self.verbose:
            self.cli_sessions()
        self.mine["ticks"] += 1
        common.write_json(self.mine_path, self.mine)
        if self.duty:
            common.write_json(self.duty_path, self.unowned)
        self.report(cd, staging, production)
        if self.errors:  # a real failure (auth, network) of a repo with a remote: after the rest was reported
            raise RuntimeError(one_line("; ".join(self.errors)))

    def run_fast(self):
        """The PR lane: one `gh pr list` per GitHub root, the same lines the full sweep prints for what changed,
        through the same functions and state. Nothing to compare with before the first full sweep: silent then."""
        self.mine, fresh = load_state(self.mine_path)
        if fresh:
            return
        self.unowned, self.unowned_fresh = load_state(self.duty_path) if self.duty else (None, False)
        for root in self.roots():
            if not root.notes and self.out_of_time():
                break
            self.setup(root)
            if root.active and root.provider == "github":
                root.trees = worktrees(root.path)  # local git only
                self.fast_root(root)
        self.remember_trees()
        common.write_json(self.mine_path, self.mine)
        if self.duty:
            common.write_json(self.duty_path, self.unowned)
        for action in self.actions:
            print("\t".join(action))

    def fast_root(self, root):
        """Open and merged PRs of one root from ONE gh call. A failing call is silent: the 3rd in a row is one CD_ALERT
        line, then nothing until a poll works again (the full sweep alerts on its own schedule)."""
        fails = self.mine["fast_fail"]
        try:
            prs = self.list_prs(root, "all", FAST_FIELDS)
            self.open_prs(root, [p for p in prs if p.get("state") == "OPEN"])
            self.merged_prs(root, "", "", [p for p in prs if p.get("state") == "MERGED"], announce_only=True)
        except NoRemote:
            return
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError) as e:
            fails[root.path] = fails.get(root.path, 0) + 1
            if fails[root.path] == FAST_FAILS:
                self.actions.append(("CD_ALERT", "fast-poll", f"{root.path}: gh failed {FAST_FAILS} polls in a row: "
                                     + one_line(scrub(e, *root.secrets))[:200]))
            return
        fails.pop(root.path, None)

    def cli_sessions(self):
        """The plain CLI has no List sessions: part 2's rows come from `claude agents` (quietly), into the cache."""
        if focus.is_cli_host():
            try:
                focus.refresh_cli_sessions(self.notes)
            except (common.BridgeError, OSError):
                pass  # a bad cache file must not fail the sweep

    def skip(self, root):
        if root not in self.skipped:
            self.skipped.append(root)
            self.problem(root.path, "skipped: the sweep ran out of time (an earlier repo was slow); it goes first next time")

    def open_prs(self, root, prs=None):
        """ROUTE, CONFLICT, CI_RED and the info lines of the open PRs (`prs`: the fast lane already has them)."""
        fields = "number,title,isDraft,mergeable,headRefName,headRefOid,reviews,statusCheckRollup"
        bot = self.bot if root.provider == "github" else None  # no review bot on GitLab
        for pr in self.list_prs(root, "open", fields) if prs is None else prs:
            n, head, branch = str(pr["number"]), pr["headRefOid"], pr["headRefName"]
            key = root.key(n)
            owner, worker = self.owner(root, pr["number"], branch)
            state = self.state_for(owner, root)
            if state is None:
                continue
            who = who_of(worker)
            tree = root.trees.get(branch, "worktree unknown")
            label = f"#{n} {pr['title'][:70]}"
            if pr.get("mergeable") == "CONFLICTING" and (self.show_all or state["conflict"].get(key) != head):
                self.actions.append(("CONFLICT", label, self.tag(root, f"{who} head {head[:8]} | {tree}")))
                state["conflict"][key] = head
            red = red_checks(pr)
            if red and (self.show_all or state["ci_red"].get(key) != head):
                self.actions.append(("CI_RED", label, self.tag(root, f"{who} head {head[:8]} | {tree}\n" + ", ".join(red))))
                state["ci_red"][key] = head
            if pr["isDraft"]:
                self.infos.append(("DRAFT", label, self.tag(root, tree)))
                continue
            if not bot:
                ci = f" ci={pr['ci']}" if pr.get("ci") else ""
                self.infos.append(("OPEN", label, self.tag(root, tree + ci)))
                continue
            review = bot_review(pr, bot)
            if review is None or (review[1] and not head.startswith(review[1][:8]) and not review[1].startswith(head[:8])):
                self.infos.append(("WAIT_BOT", label, self.tag(root, f"head {head[:8]}")))
            elif review[0] == "NOT_READY":
                if self.show_all or state["routed"].get(key) != review[1]:
                    self.actions.append(("ROUTE", label, self.tag(root, f"{who} {tree}\n{review[2]}")))
                    state["routed"][key] = review[1]
            else:
                self.infos.append(("WAIT_BOT", label, self.tag(root, "bot review is clean, waiting for the auto-merge")))

    def docs_prs(self):
        prs = gh_json(["pr", "list", "--state", "open", "--json", "number,title,isDraft,mergeable"], self.docs,
                      self.call_s())
        for pr in prs:
            n, label = str(pr["number"]), f"docs#{pr['number']} {pr['title'][:70]}"
            owner, _ = find_owner(self.records, self.repo, pr["number"], key="docs_prs")
            state = self.state_for(owner)
            if state is None:
                continue
            if pr["isDraft"]:
                self.infos.append(("DRAFT", label, ""))
            elif self.show_all or not state["docs"].get(n):
                self.actions.append(("MERGE_DOCS", label, f"mergeable={pr.get('mergeable')}; a spec that leads "
                                     "merges now, a guide for a code change merges after its code PR"))
                state["docs"][n] = True

    def merged_prs(self, root, staging, production, prs=None, announce_only=False):
        """MERGED for each newly merged PR, then (not with announce_only, the fast lane) DEPLOYED, EVIDENCE, DIRTY and
        ARCHIVE_READY as the merge moves on. `prs`: the merged PRs, when the caller already has them."""
        merged = self.list_prs(root, "merged", "number,title,mergeCommit,headRefName") if prs is None else prs
        for pr in merged:
            n, branch = str(pr["number"]), pr["headRefName"]
            key = root.key(n)
            sha = (pr.get("mergeCommit") or {}).get("oid", "")
            label = f"#{n} {pr['title'][:70]}"
            owner, worker = self.owner(root, pr["number"], branch)
            if owner is None and root.notes and not self.mine["merged"].get(key, {"closed": True}).get("closed"):
                owner = self.fid  # already following it, e.g. state moved over from a single bridge
            state = self.state_for(owner, root)
            if state is None:
                continue
            entry = state["merged"].get(key)
            if entry is None:
                # Old merges nobody owns are not news; this focus's own always are.
                if self.init or (owner is None and self.unowned_fresh):
                    state["merged"][key] = {"sha": sha, "deploy": False, "deployed": True, "closed": True}
                    continue
                deploy = False
                if root.notes and self.cd_configured and self.prefixes:  # the CD belongs to the notes repo only
                    deploy = any(p.startswith(self.prefixes) for p in self.pr_files(root, n))
                entry = {"sha": sha, "deploy": deploy, "deployed": not deploy, "closed": False, "branch": branch}
                state["merged"][key] = entry
                self.actions.append(("MERGED", label, self.tag(root, f"{sha[:8]} | " + (
                    "deploy expected (staging then production)" if deploy else "no deploy expected") + (
                    f" | {who_of(worker)}" if worker else ""))))
            if announce_only or entry.get("closed"):
                continue
            if entry["deploy"] and not entry["deployed"]:
                if is_ancestor(root.path, entry["sha"], staging) and is_ancestor(root.path, entry["sha"], production):
                    entry["deployed"] = True
                    self.actions.append(("DEPLOYED", label, f"staging {staging[:8]}, production {production[:8]}"))
                else:
                    self.infos.append(("WAIT_CD", label, f"staging {staging[:8]}, production {production[:8]}"))
                    continue
            tree = root.trees.get(entry.get("branch", ""))
            if tree:
                copied = copy_evidence(root.path, tree, self.evidence)
                if copied:
                    self.actions.append(("EVIDENCE", label, self.tag(
                        root, f"copied to {self.evidence}: " + ", ".join(copied))))
                _, dirty, _ = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=tree)
                if dirty:
                    self.actions.append(("DIRTY", label, self.tag(
                        root, f"{tree}: {len(dirty.splitlines())} uncommitted file(s)")))
                    continue
            self.actions.append(("ARCHIVE_READY", label, self.tag(
                root, tree or "worktree not found (branch switched or already archived)")))
            entry["closed"] = True

    def pending_starts(self):
        """Refused starts of this focus (session vs agent)."""
        code, out, err = run([sys.executable, "-I", os.path.join(HERE, "pending-start.py"),
                              "--notes", self.notes, "tick"], timeout=30)
        if code != 0:
            self.actions.append(("CD_ALERT", "pending-start", err or out))
            return
        for line in out.splitlines():
            parts = line.split(None, 2)
            if not parts:
                continue
            kind, subject, detail = parts[0], (parts[1] if len(parts) > 1 else ""), (parts[2] if len(parts) > 2 else "")
            if kind in ("AGENT", "REDISPATCH"):
                # Away mode: the user has not written for 2 sweeps (AGENT), or the process
                # that hosted a background agent is gone (REDISPATCH). Printed on every sweep
                # until the master records it (pending-start.py agent-start / agent-done).
                self.actions.append((kind, subject, detail))
            elif kind == "HOLD":
                # An ask reached 2 unanswered sweeps (printed once per ask): Away mode is on.
                self.actions.append((kind, subject, detail))
            elif kind in ("WAIT", "RUNNING", "HELD", "AWAY"):
                self.infos.append((kind, subject, detail))

    def native_workers(self):
        """A native worker of this focus whose pane waits on the user (a held peer message, a permission prompt):
        NEEDS_USER once per change, and a WAIT line while it lasts."""
        root = os.path.join(self.notes, "workers")
        found = []
        for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            try:
                meta = common.load_json(os.path.join(root, name, "meta.json"), {})
            except common.BridgeError:
                continue
            if meta.get("backend") == "native" and not meta.get("stopped") and meta.get("focus") == self.fid:
                found.append((os.path.join(root, name), meta))
        seen = self.mine.setdefault("native_seen", {})
        for gone in set(seen) - {m["name"] for _, m in found}:
            del seen[gone]
        if not found:
            return
        import worker_native as native
        rows = native.agents()
        for d, meta in found:
            try:
                row = next((r for r in rows or [] if r.get("sessionId") == meta["session_id"]), None)
                state, _ = native.tmuxb.state_and_busy(meta)
                lines = native.attention(d, meta, row, native.tmuxb.capture(meta["pane"])) if state in ("alive", "dialog") else []
            except (common.BridgeError, KeyError):
                continue
            name = meta["name"]
            if not lines:
                seen.pop(name, None)
                continue
            kind = lines[0][2]
            self.infos.append(("WAIT", name, f"{kind}: waits on the user"))
            if self.show_all or seen.get(name) != kind:
                self.actions.append(("NEEDS_USER", name, "\t".join(lines[0][2:])))
                seen[name] = kind

    def open_items(self):
        """items.py entries: DUE once the due time passed, STALE_ITEM once their session is archived."""
        data = common.load_json(os.path.join(self.notes, "focus", self.fid, "items.json"), None)
        if not data:
            return
        seen = self.mine.setdefault("items_seen", {})
        for gone in set(seen) - {i["id"] for i in data["items"]}:
            del seen[gone]
        rows = common.cached_sessions(self.notes, max_age=24 * 3600) or []
        archived = {s.get("sessionId") for s in rows if s.get("isArchived")}
        for item in data["items"]:
            marks = seen.get(item["id"], "")
            if items.is_due(item) and (self.show_all or "due" not in marks):
                self.actions.append(("DUE", item["id"], f"{item['due']} {item['text']}"))
                marks += " due"
            if item.get("session") in archived and (self.show_all or "stale" not in marks):
                self.actions.append(("STALE_ITEM", item["id"], f"session {item['session']} archived: {item['text']}"))
                marks += " stale"
            if marks:
                seen[item["id"]] = marks

    def notes_long(self):
        """notes.md above its Log is a hand-kept summary: once a day, say when it outgrew its budget."""
        try:
            with open(os.path.join(self.notes, "notes.md"), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return
        body = text.split("\n## Log", 1)[0].count("\n")
        today = datetime.date.today().isoformat()
        if body > NOTES_BODY_MAX and (self.show_all or self.unowned["notes_long"] != today):
            self.unowned["notes_long"] = today
            self.actions.append(("NOTES_LONG", "notes.md", f"{body} lines above ## Log (budget {NOTES_BODY_MAX})"))

    def questions(self):
        """A worker's written question or handoff note: <notes>/focus/<id>/agents/<name>.md.

        The fallback for a harness with no inbound message: a worker that cannot reach the master
        writes to this folder, and the master only sees it if the sweep reads it. Each file is
        reported once per change (mtime), so a quiet project stays quiet.
        """
        folder = os.path.join(self.notes, "focus", self.fid, "agents")
        seen = self.mine.setdefault("questions", {})
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for name in names:
            if not name.endswith(".md"):
                continue
            path = os.path.join(folder, name)
            try:
                stamp = int(os.path.getmtime(path))
            except OSError:
                continue
            if seen.get(name) == stamp:
                continue
            seen[name] = stamp
            self.actions.append(("QUESTION", name, path))

    def report(self, cd, staging, production):
        for action in self.actions:
            print("\t".join(action))
        if self.verbose:
            if self.infos:
                print("--- waiting (no action) ---")
                for info in self.infos:
                    print("\t".join(info))
            if cd:
                print(f"--- cd: staging {staging[:8]} production {production[:8]} running={cd.get('running', '?')}")
        # Nothing open for this focus. The Away flag alone is not work: Away with nothing pending
        # and no agent is quiet too. A HELD ask is the user's to answer, not work to watch either.
        waiting = [i for i in self.infos if i[0] not in ("AWAY", "HELD")]
        cd_idle = not (self.duty and self.cd_configured) or bool(cd and str(cd.get("running", "")).startswith("no"))
        if not self.actions and not waiting and cd_idle and not self.errors:
            print("QUIET")
        if (self.sessions_due or self.verbose) and not focus.is_cli_host():  # the CLI has no List sessions to call
            print("SESSIONS")
        if self.verbose:
            print(f"--- focus {self.fid} duty={'yes' if self.duty else 'no'}")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--notes")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--init", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--fast", action="store_true", help="the PR lane: one gh call per root, no full sweep")
    a = parser.parse_args(argv)
    notes = common.notes_dir(a.notes)
    me = common.identity()
    with common.locked(os.path.join(notes, "state", "focus.lock")):
        records = focus.load_all(notes)
        mine = focus.my_focus(records, me)
        if not a.fast:  # the PR lane leaves the heartbeat and the housekeeping to the full sweep
            focus.touch(mine, me)  # a sweep is a heartbeat
            focus.retire_stale_cli(notes, mine)  # silent housekeeping: ended CLI workers idle for 7 days leave the focus
            focus.save(notes, mine)
        # None: every live focus stopped watching, so whoever sweeps takes care of the rest.
        duty = focus.duty_focus(records) in (None, mine["id"])
    config = common.ensure_config(notes)
    # Two sessions may both believe they hold the duty while it changes hands.
    lock = common.locked(os.path.join(notes, "state", "duty-sweep.lock")) if duty else contextlib.nullcontext()
    with lock:
        sweep = Sweep(a, notes, config, records, mine["id"], duty)
        if a.fast:
            sweep.run_fast()
        else:
            sweep.run()


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except common.BridgeError as e:
        print(f"ERROR\t{e}")
        sys.exit(2)
    except RuntimeError as e:
        print(f"CD_ALERT\tsweep\t{e}")
        sys.exit(1)
