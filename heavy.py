#!/usr/bin/env python3
"""Run heavy jobs (full test suites, builds, simulator runs, headless browsers) through machine-wide slots.

Usage: heavy.py run -- <command> [args...]   take a slot, run the command at nice 10, pass its exit code through
       heavy.py status                       one line: heavy <busy>/<slots>: <pid> <command>, ...

At most BRIDGE_HEAVY_SLOTS (default 2) jobs run at once on the machine; the others wait their turn. No slot within
BRIDGE_HEAVY_WAIT seconds (default 3600) exits 75 with one line on stderr. State lives in BRIDGE_HEAVY_DIR
(default ~/.claude/session-bridge/heavy): a slot is a directory made atomically that holds the owner's pid; a slot
whose owner is gone is free. The job's worker fan-out is capped (BRIDGE_HEAVY_WORKERS overrides the default
max(2, cores // slots - 1)); a value the caller already set wins. xcodebuild gets -jobs and, for test runs, a parallel
testing worker count (BRIDGE_HEAVY_SIMS, default 2); one xcodebuild test or archive runs at a time per machine.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True  # keep the skill folder clean

STALE_SECONDS = 60
CAP_VARIABLES = ("VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS", "OMP_NUM_THREADS",
                 "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_MAX_THREADS")
MINIMUM_VARIABLES = ("VITEST_MIN_THREADS", "VITEST_MIN_FORKS")
XCODE_ACTIONS = ("test", "test-without-building", "archive")
XCODE_LOCKED = re.compile(r"xcodebuild\s(?:.*[\s\"'])?(?:test|test-without-building|archive)(?=[\s;&|\"')])")


def number_from_env(name, default):
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def state_dir():
    configured = os.environ.get("BRIDGE_HEAVY_DIR")
    return configured or os.path.expanduser("~/.claude/session-bridge/heavy")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def float_from_env(name, default):
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_text(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def read_pid_file(folder, name):
    text = read_text(os.path.join(folder, name))
    return int(text) if text.isdigit() else 0


def read_pid(folder):
    return read_pid_file(folder, "pid")


def older_than_a_minute(path):
    try:
        return time.time() - os.path.getmtime(path) > STALE_SECONDS
    except OSError:
        return False


def stale(folder):
    if not os.path.isdir(folder):
        return False
    pid = read_pid(folder)
    child = read_pid_file(folder, "child")
    if child and group_alive(child):
        return False
    if pid:
        return not alive(pid)
    return older_than_a_minute(folder)


def reap(folder, directory):
    """Remove a stale lock under one cleanup mutex, re-checking inside it, so two waiters never both remove it."""
    mutex = os.path.join(directory, "reap-lock")
    try:
        os.mkdir(mutex)
    except FileExistsError:
        if older_than_a_minute(mutex):
            shutil.rmtree(mutex, ignore_errors=True)
        return False
    except OSError:
        return False
    try:
        if stale(folder):
            shutil.rmtree(folder, ignore_errors=True)
            return True
        return False
    finally:
        shutil.rmtree(mutex, ignore_errors=True)


def claim(folder, directory, label):
    if stale(folder):
        reap(folder, directory)
    try:
        os.mkdir(folder)
    except OSError:
        return False
    with open(os.path.join(folder, "pid"), "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    with open(os.path.join(folder, "label"), "w", encoding="utf-8") as handle:
        handle.write(label)
    return True


def status_line(directory, slots):
    busy = []
    for number in range(1, slots + 1):
        folder = os.path.join(directory, f"slot-{number}")
        pid = read_pid(folder)
        child = read_pid_file(folder, "child")
        if child and group_alive(child) and not (pid and alive(pid)):
            pid = child
        if pid and (alive(pid) or group_alive(pid)):
            busy.append(f"{pid} {read_text(os.path.join(folder, 'label'))[:40]}")
    line = f"heavy {len(busy)}/{slots}"
    return line + ": " + ", ".join(busy) if busy else line


def worker_cap(slots):
    cores = os.cpu_count() or 4
    default = cores // slots - 1
    return max(2, number_from_env("BRIDGE_HEAVY_WORKERS", default))


def job_environment(cap):
    environment = dict(os.environ)
    for name in CAP_VARIABLES:
        if not environment.get(name):
            environment[name] = str(cap)
    for name in MINIMUM_VARIABLES:
        if not environment.get(name):
            environment[name] = "1"
    return environment


def is_xcodebuild(argv):
    if os.path.basename(argv[0]) == "xcodebuild":
        return True
    return os.path.basename(argv[0]) == "xcrun" and len(argv) > 1 and os.path.basename(argv[1]) == "xcodebuild"


def xcode_arguments(argv, cap):
    result = list(argv)
    if "-jobs" not in result:
        result += ["-jobs", str(cap)]
    runs_tests = "test" in result or "test-without-building" in result
    parallel_flags = ("-parallel-testing-enabled", "-parallel-testing-worker-count")
    if runs_tests and not any(flag in result for flag in parallel_flags):
        result += ["-parallel-testing-worker-count", str(number_from_env("BRIDGE_HEAVY_SIMS", 2))]
    return result


def needs_xcode_lock(argv):
    text = " " + " ".join(argv) + " "
    return bool(XCODE_LOCKED.search(text))


def acquire(folders, directory, label, deadline, poll, announce):
    said = False
    while True:
        for folder in folders:
            if claim(folder, directory, label):
                return folder
        if not said:
            announce()
            said = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ""
        time.sleep(min(poll, remaining))


def release(folder):
    if folder:
        shutil.rmtree(folder, ignore_errors=True)


def run(argv):
    directory = state_dir()
    os.makedirs(directory, exist_ok=True)
    slots = number_from_env("BRIDGE_HEAVY_SLOTS", 2)
    wait = number_from_env("BRIDGE_HEAVY_WAIT", 3600)
    poll = float_from_env("BRIDGE_HEAVY_POLL", 5)
    deadline = time.monotonic() + wait
    label = " ".join(argv)
    folders = [os.path.join(directory, f"slot-{number}") for number in range(1, slots + 1)]
    held = []
    child = []

    def forward(number, frame):
        if child:
            try:
                os.killpg(child[0].pid, number)
            except OSError:
                pass
        else:
            raise SystemExit(128 + number)

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signal.signal(getattr(signal, name), forward)

    try:
        cap = worker_cap(slots)
        command = list(argv)
        if is_xcodebuild(command):
            command = xcode_arguments(command, cap)
        if needs_xcode_lock(command):
            lock = os.path.join(directory, "xcode-lock")
            got = acquire([lock], directory, label, deadline, poll,
                          lambda: print("heavy: waiting for the xcode lock", file=sys.stderr))
            if not got:
                print(f"heavy: no xcode lock after {wait}s", file=sys.stderr)
                return 75
            held.append(got)

        def waiting():
            print(f"heavy: waiting for a slot ({status_line(directory, slots)})", file=sys.stderr)

        slot = acquire(folders, directory, label, deadline, poll, waiting)
        if not slot:
            print(f"heavy: no slot after {wait}s ({status_line(directory, slots)})", file=sys.stderr)
            return 75
        held.append(slot)
        guarded = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        signal.pthread_sigmask(signal.SIG_BLOCK, guarded)
        try:
            process = subprocess.Popen(["nice", "-n", "10"] + command, env=job_environment(cap),
                                       start_new_session=True,
                                       preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_SETMASK, []))
            child.append(process)
            for folder in held:
                with open(os.path.join(folder, "child"), "w", encoding="utf-8") as handle:
                    handle.write(str(process.pid))
        except OSError as problem:
            print(f"heavy: cannot run {command[0]}: {problem}", file=sys.stderr)
            return 127
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, guarded)
        code = process.wait()
        return code if code >= 0 else 128 - code
    finally:
        for folder in held:
            release(folder)


def main(argv):
    if argv[:1] == ["status"]:
        print(status_line(state_dir(), number_from_env("BRIDGE_HEAVY_SLOTS", 2)))
        return 0
    if argv[:1] == ["run"]:
        command = argv[1:]
        if command[:1] == ["--"]:
            command = command[1:]
        if command:
            return run(command)
    print("usage: heavy.py run -- <command> [args...] | heavy.py status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
