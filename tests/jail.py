"""The test jail: every scratch directory, port and environment a test uses comes from here.

Scratch directories share one prefix and go when the test ends. `clean_env` gives a subprocess a
scratch HOME and drops CODEX_HOME and every GPT_GATEWAY_* variable the shell may carry, so no test reads or writes
the real home or a live gateway's settings.
"""
import contextlib
import json
import os
import re
import resource
import shutil
import signal
import socket
import subprocess
import tempfile
import textwrap
import threading
import time
from unittest import mock

from gpt_gateway import clock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREFIX = "gpt-gateway-test-"
UNPRIVILEGED = 65534  # nobody, the id a root run demotes a permission test to
WATCH = os.path.join(ROOT, "tests", "watch.py")


def watch(target):
    """End the helper `target` (a pid, or a process group as -pgid) once this test process is gone, however it died."""
    watcher = subprocess.Popen(["/usr/bin/python3", "-I", "-B", WATCH, str(os.getpid()), str(target)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    threading.Thread(target=watcher.wait, daemon=True).start()  # reaped when it ends, whatever order the cleanups run in


def run(argv, **kwargs):
    """`subprocess.run` with captured text, for a script that starts processes of its own: what its process group
    holds ends with this test process however that died, and at once when the call is cut short."""
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, **kwargs)
    try:
        watch(-process.pid)
        out, err = process.communicate()
    except BaseException:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def scratch(test):
    """A fresh directory, removed when `test` ends."""
    path = os.path.realpath(tempfile.mkdtemp(prefix=PREFIX))
    test.addCleanup(shutil.rmtree, path, True)
    return path


def demote(test, *paths):
    """Root reads every file whatever its mode, so a test of an unreadable file runs as an unprivileged user there.
    Gives the scratch trees at `paths` to that user, opens the way down to them and into this checkout (whose code the
    child runs) for the length of `test`, and returns the `subprocess` arguments that run a child as it; `{}` when this
    process is not root, and the test runs as itself."""
    if os.geteuid() != 0:
        return {}
    for path in paths:
        for directory, names, files in os.walk(path):
            for name in [""] + names + files:
                os.lchown(os.path.join(directory, name), UNPRIVILEGED, UNPRIVILEGED)
    for start in [os.path.dirname(path) for path in paths] + [ROOT]:
        ancestor = start
        while ancestor != os.path.dirname(ancestor):
            mode = os.stat(ancestor).st_mode & 0o7777
            if not mode & 0o001:
                os.chmod(ancestor, mode | 0o001)
                test.addCleanup(os.chmod, ancestor, mode)
            ancestor = os.path.dirname(ancestor)
    return {"user": UNPRIVILEGED, "group": UNPRIVILEGED, "extra_groups": []}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def clean_env(home, **overrides):
    """Drop CODEX_HOME and GPT_GATEWAY_*; set HOME to `home` and the database inside it, then apply `overrides`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GPT_GATEWAY_", "GIT_"))
           and k not in ("CODEX_HOME", "PLUGIN_LOG_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")}
    env["HOME"] = home
    env["GPT_GATEWAY_DB"] = os.path.join(home, "state", "gateway.db")
    env.update(overrides)
    return env


def write_secret(path, secret):
    """The install's route credential: `secret` in a 0600 file at `path`; returns the path."""
    write_json(path, secret)
    os.chmod(path, 0o600)
    return path


def write_json(path, data, bump=0):
    """Write `data` (an object, or text as is); `bump` moves the mtime that many seconds past any earlier write."""
    with open(path, "w") as f:
        f.write(data if isinstance(data, str) else json.dumps(data))
    if bump:
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 10**9))


def write_middleware(directory, module, source):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, module + ".py")
    with open(path, "w") as f:
        f.write(textwrap.dedent(source))
    return path


def raise_open_files(test, wanted):
    """Give this process room for `wanted` descriptors for the rest of `test`: macOS starts a shell's soft limit at
    256, which a test holding a hundred sockets and their hundred accepted ends cannot live in. A hard limit below
    `wanted` skips the test, saying so."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        if hard != resource.RLIM_INFINITY and hard < wanted:
            test.skipTest("the hard open-file limit is %d, under the %d this test needs" % (hard, wanted))
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        test.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))


def wait_for(check):
    """True once `check()` holds. No deadline: a slow host is never a failure, and a condition that never comes is
    the run's own time limit to report."""
    while not check():
        time.sleep(0.05)
    return True


# (file, shipped text, test text): the limits of an installed copy that only a slow host would reach.
LIFTS = (("gpt_gateway/db.py", "WAIT_SECONDS = 5.0", "WAIT_SECONDS = 3600.0"),
         ("gpt_gateway/frames.py", "SEND_SECONDS = 2 ", "SEND_SECONDS = 3600 "),
         ("gpt_gateway/upstream.py", "REUSE_WINDOW_SECONDS = 1.0", "REUSE_WINDOW_SECONDS = 3600.0"),
         ("gpt_gateway/upstream.py", "CONNECT_SECONDS = 15 ", "CONNECT_SECONDS = 3600 "),
         ("run.sh", "[ $i -ge 60 ]", "[ $i -ge 1000000 ]"), ("run.sh", "--max-time 1 ", "--max-time 60 "),
         ("ctl.sh", "[ $i -ge 80 ]", "[ $i -ge 1000000 ]"), ("ctl.sh", "--max-time 1 ", "--max-time 60 "),
         ("install.sh", "[ $i -ge 80 ]", "[ $i -ge 1000000 ]"), ("install.sh", "--max-time 1 ", "--max-time 60 "),
         ("install.sh", "DRAIN * 4 + 120", "DRAIN * 4 + 1000000"))


def lift_limits(tree):
    """Raise every limit of LIFTS in the copy at `tree`; a shipped text that moved fails here."""
    for directory, _, names in os.walk(tree):
        for name in names:
            path = os.path.join(directory, name)
            relative = "/" + os.path.relpath(path, tree)
            for suffix, shipped, lifted in LIFTS:
                if relative.endswith("/" + suffix):
                    with open(path) as source:
                        text = source.read()
                    assert shipped in text, "%s no longer holds %r" % (path, shipped)
                    with open(path, "w") as target:
                        target.write(text.replace(shipped, lifted))


@contextlib.contextmanager
def slow_join(reader_class, slow):
    """When `slow`, the gateway's clock jumps a million seconds as a ChatGPT reader closes, as if its join took that
    long: a time read after the join shows it."""
    skew, close, monotonic = [0], reader_class.close, clock.monotonic

    def closed(reader):
        close(reader)
        skew[0] = 10 ** 6 if slow else 0
    with mock.patch.object(reader_class, "close", closed), \
            mock.patch.object(clock, "monotonic", lambda: monotonic() + skew[0]):
        yield


def ship_list():
    """The SHIP line of service/install.sh: what an install copies."""
    with open(os.path.join(ROOT, "service", "install.sh")) as f:
        found = re.search(r'^SHIP="([^"]*)"$', f.read(), re.M)
    return found.group(1).split()


def stage_install(dest):
    """An installed copy at `dest`, preserving package trees, with an empty middleware/; returns dest."""
    os.makedirs(dest, exist_ok=True)
    for item in ship_list():
        src, target = os.path.join(ROOT, item), os.path.join(dest, os.path.basename(item))
        if os.path.isdir(src):
            os.makedirs(target)
            for directory, _, names in os.walk(src):
                package = os.path.join(target, os.path.relpath(directory, src))
                for name in names:
                    if name.endswith(".py"):
                        os.makedirs(package, exist_ok=True)
                        shutil.copy(os.path.join(directory, name), package)
        else:
            shutil.copy(src, target)
    os.makedirs(os.path.join(dest, "middleware"), exist_ok=True)
    lift_limits(dest)
    return dest
