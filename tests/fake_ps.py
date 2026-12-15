"""A stand-in for `ps` (BRIDGE_PS): a process chain of its own. `ps -o ppid= -p P` for the pid of the process that
runs it (the worker) answers 4242 (a parent that has the master's terminal); `ps -o tty= -p P` answers FAKE_PS_TTY
(`ttys777`) for 4242 and `??` (no controlling terminal) for every other pid; 4242's parent is 1."""
import os
import sys

pid = sys.argv[sys.argv.index("-p") + 1]
if "tty=" in sys.argv:
    print(os.environ.get("FAKE_PS_TTY", "ttys777") if pid == "4242" else "??")
elif pid == str(os.getppid()):
    print("4242")
else:
    print("1")
