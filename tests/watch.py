"""Ends a test's helper once its runner is gone, however the runner died: `watch.py RUNNER TARGET`, TARGET a pid or, negative,
a process group. It ends itself once either is gone. `jail.watch` and the stub systemctl start it."""
import os
import signal
import subprocess
import sys
import time


def there(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # macOS answers so for a group of zombies alone
        pass
    return True


def born(pid):
    """When the process `pid` started, which tells it from a later one of that number; None when there is none."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            return stat.read().rsplit(b")", 1)[1].split()[19]
    except FileNotFoundError:
        if os.path.isdir("/proc/self"):
            return None
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True).stdout.strip() or None


runner, target = map(int, sys.argv[1:])
first = born(abs(target))  # a group outlives its leader, so no leader is no other group
while there(runner) and there(target):
    time.sleep(0.2)
try:
    if there(target) and born(abs(target)) in (None, first):
        os.kill(target, signal.SIGKILL)
except (ProcessLookupError, PermissionError):
    pass
