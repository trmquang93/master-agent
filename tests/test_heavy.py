"""heavy.py: machine-wide slots for heavy jobs, worker caps and the xcodebuild rules."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from helpers import SKILL, ProjectCase

PRINT_ENV = "import os,sys;print(' '.join(os.environ.get(n, '-') for n in sys.argv[1:]))"


def read(path):
    with open(path) as handle:
        return handle.read().strip()


class HeavyCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.heavy_dir = os.path.join(self._tmp.name, "heavy")
        self.bin = os.path.join(self._tmp.name, "bin")
        os.makedirs(self.bin)
        self.env = {"BRIDGE_HEAVY_DIR": self.heavy_dir, "BRIDGE_HEAVY_POLL": "0.05", "BRIDGE_HEAVY_WAIT": "1",
                    "BRIDGE_HEAVY_SLOTS": "2"}

    def heavy(self, *args, env=None, **kw):
        merged = dict(self.env)
        merged.update(env or {})
        return self.run_script("heavy.py", list(args), extra_env=merged, **kw)

    def fake(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)
        return path

    def hold(self, *command, env=None):
        merged = {"PATH": os.environ["PATH"], "HOME": self._tmp.name}
        merged.update(self.env)
        merged.update(env or {})
        process = subprocess.Popen([sys.executable, "-I", os.path.join(SKILL, "heavy.py"), "run", "--"] + list(command),
                                   env=merged, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        process.terminate()
        process.wait(timeout=10)

    def wait_for(self, name):
        path = os.path.join(self.heavy_dir, name)
        for _ in range(100):
            if os.path.isdir(path):
                return path
            time.sleep(0.05)
        self.fail("never appeared: " + name)

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def plant(self, name, pid):
        path = os.path.join(self.heavy_dir, name)
        os.makedirs(path)
        with open(os.path.join(path, "pid"), "w") as handle:
            handle.write(str(pid))
        return path


class SlotTest(HeavyCase):
    def test_exit_code_passes_through_and_the_slot_is_released(self):
        r = self.heavy("run", "--", "sh", "-c", "exit 7")
        self.assertEqual(r.returncode, 7)
        self.assertEqual(os.listdir(self.heavy_dir), [])
        self.assertEqual(self.heavy("run", "--", "true").returncode, 0)

    def test_full_slots_make_a_job_wait_then_give_up_with_75(self):
        self.hold("sleep", "30")
        self.hold("sleep", "30")
        self.wait_for("slot-1")
        self.wait_for("slot-2")
        r = self.heavy("run", "--", "true")
        self.assertEqual(r.returncode, 75)
        self.assertIn("waiting for a slot", r.stderr)
        self.assertIn("no slot after 1s", r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 2)

    def test_a_waiting_job_runs_once_a_slot_frees_up(self):
        first = self.hold("sleep", "30", env={"BRIDGE_HEAVY_SLOTS": "1"})
        self.wait_for("slot-1")
        first.terminate()
        r = self.heavy("run", "--", "true", env={"BRIDGE_HEAVY_SLOTS": "1", "BRIDGE_HEAVY_WAIT": "10"})
        self.assertEqual(r.returncode, 0)

    def test_a_dead_owners_slot_is_reclaimed(self):
        dead = self.dead_pid()
        self.plant("slot-1", dead)
        self.plant("slot-2", dead)
        r = self.heavy("run", "--", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("slot-1", os.listdir(self.heavy_dir))

    def test_a_held_cleanup_mutex_leaves_the_dead_slot_alone(self):
        dead = self.dead_pid()
        slot_one = self.plant("slot-1", dead)
        slot_two = self.plant("slot-2", dead)
        os.makedirs(os.path.join(self.heavy_dir, "reap-lock"))
        r = self.heavy("run", "--", "true")
        self.assertEqual(r.returncode, 75)
        self.assertTrue(os.path.isdir(slot_one))
        self.assertTrue(os.path.isdir(slot_two))

    def kill_group(self, pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass

    def wait_for_child(self, slot):
        path = os.path.join(slot, "child")
        for _ in range(100):
            if os.path.exists(path) and read(path):
                return int(read(path))
            time.sleep(0.05)
        self.fail("no child recorded")

    def test_killing_the_wrapper_keeps_the_slot_while_the_job_lives(self):
        env = {"BRIDGE_HEAVY_SLOTS": "1"}
        wrapper = self.hold("sleep", "30", env=env)
        child = self.wait_for_child(self.wait_for("slot-1"))
        self.addCleanup(self.kill_group, child)
        os.kill(wrapper.pid, signal.SIGKILL)
        wrapper.wait()
        r = self.heavy("run", "--", "true", env=env)
        self.assertEqual(r.returncode, 75)
        self.kill_group(child)
        time.sleep(0.2)
        r = self.heavy("run", "--", "true", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_signal_reaches_the_job_and_frees_the_slot(self):
        wrapper = self.hold("sleep", "30")
        child = self.wait_for_child(self.wait_for("slot-1"))
        self.addCleanup(self.kill_group, child)
        wrapper.terminate()
        self.assertEqual(wrapper.wait(timeout=10), 143)
        self.assertEqual(os.listdir(self.heavy_dir), [])

    def test_a_bad_poll_value_falls_back(self):
        r = self.heavy("run", "--", "true", env={"BRIDGE_HEAVY_POLL": "soon"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_status_line(self):
        self.assertEqual(self.heavy("status").stdout.strip(), "heavy 0/2")
        process = self.hold("sleep", "30")
        self.wait_for("slot-1")
        line = self.heavy("status").stdout.strip()
        self.assertEqual(line, f"heavy 1/2: {process.pid} sleep 30")


class CapTest(HeavyCase):
    def test_worker_caps_are_set_and_the_callers_values_are_kept(self):
        names = ["VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS", "OMP_NUM_THREADS",
                 "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_MAX_THREADS",
                 "VITEST_MIN_THREADS", "VITEST_MIN_FORKS"]
        r = self.heavy("run", "--", sys.executable, "-c", PRINT_ENV, *names, env={"BRIDGE_HEAVY_WORKERS": "5"})
        self.assertEqual(r.stdout.split(), ["5"] * 8 + ["1", "1"])
        r = self.heavy("run", "--", sys.executable, "-c", PRINT_ENV, *names,
                       env={"BRIDGE_HEAVY_WORKERS": "5", "VITEST_MAX_WORKERS": "9", "VITEST_MIN_FORKS": "3"})
        self.assertEqual(r.stdout.split(), ["9"] + ["5"] * 7 + ["1", "3"])

    def test_default_cap_is_at_least_two(self):
        r = self.heavy("run", "--", sys.executable, "-c", PRINT_ENV, "OMP_NUM_THREADS",
                       env={"BRIDGE_HEAVY_SLOTS": "64"})
        self.assertEqual(r.stdout.strip(), "2")


class XcodeTest(HeavyCase):
    def setUp(self):
        super().setUp()
        self.xcodebuild = self.fake("xcodebuild", 'if [ -n "$HOLD" ]; then sleep 30; fi; echo "$@"')
        self.path_env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "BRIDGE_HEAVY_WORKERS": "4"}

    def test_a_job_waiting_for_the_xcode_lock_holds_no_slot(self):
        env = dict(self.path_env, BRIDGE_HEAVY_SLOTS="2")
        self.hold("xcodebuild", "test", env=dict(env, HOLD="1"))
        self.wait_for("xcode-lock")
        self.hold("xcodebuild", "test", env=dict(env, HOLD="1", BRIDGE_HEAVY_WAIT="20"))
        time.sleep(0.5)
        self.assertEqual(sorted(os.listdir(self.heavy_dir)), ["slot-1", "xcode-lock"])
        r = self.heavy("run", "--", "true", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_jobs_and_parallel_testing_are_added(self):
        r = self.heavy("run", "--", "xcodebuild", "build", env=self.path_env)
        self.assertEqual(r.stdout.strip(), "build -jobs 4")
        r = self.heavy("run", "--", self.xcodebuild, "test", env=self.path_env)
        self.assertEqual(r.stdout.strip(), "test -jobs 4 -parallel-testing-worker-count 2")
        r = self.heavy("run", "--", self.xcodebuild, "test-without-building", env=dict(self.path_env, BRIDGE_HEAVY_SIMS="3"))
        self.assertEqual(r.stdout.strip(), "test-without-building -jobs 4 -parallel-testing-worker-count 3")

    def test_flags_the_caller_gave_are_kept(self):
        r = self.heavy("run", "--", "xcodebuild", "-jobs", "1", "-parallel-testing-enabled", "NO", "test", env=self.path_env)
        self.assertEqual(r.stdout.strip(), "-jobs 1 -parallel-testing-enabled NO test")

    def test_xcrun_xcodebuild_gets_the_args(self):
        self.fake("xcrun", 'exec "$@"')
        r = self.heavy("run", "--", "xcrun", "xcodebuild", "test", env=self.path_env)
        self.assertEqual(r.stdout.strip(), "test -jobs 4 -parallel-testing-worker-count 2")

    def test_only_one_xcodebuild_test_at_a_time(self):
        env = dict(self.path_env, BRIDGE_HEAVY_SLOTS="3")
        self.hold("xcodebuild", "test", env=dict(env, HOLD="1"))
        self.wait_for("xcode-lock")
        r = self.heavy("run", "--", "xcodebuild", "test", env=env)
        self.assertEqual(r.returncode, 75)
        self.assertIn("xcode lock", r.stderr)
        r = self.heavy("run", "--", "sh", "-c", "xcodebuild -scheme x test", env=env)
        self.assertEqual(r.returncode, 75)
        r = self.heavy("run", "--", "xcodebuild", "build", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(os.listdir(self.heavy_dir)), 2)


if __name__ == "__main__":
    unittest.main()
