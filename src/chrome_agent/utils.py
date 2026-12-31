"""Shared utilities for chrome-agent.

Functions in this module are used by multiple feature modules and must
not have dependencies on other chrome-agent modules to avoid circular imports.
"""

import os
import subprocess
import sys
import time

IS_WINDOWS = sys.platform == "win32"
HAVE_PROC = os.path.isdir("/proc/self")

# What os.kill raises for a process that is no longer there. Windows says "access denied" for one that is just ending.
GONE = (ProcessLookupError, OSError) if IS_WINDOWS else (ProcessLookupError,)

if IS_WINDOWS:
    from . import windows


def process_is_running(pid: int) -> bool:
    """Check if a process with the given PID is running.

    Uses signal 0 (existence check without killing).
    Returns True if the process exists, False if it does not.
    Returns True on PermissionError (process exists but we can't signal it).
    """
    if IS_WINDOWS:  # signal 0 is Ctrl-C there, not a question
        return windows.running(pid) is not False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def runs_beside_us(pid: int | str) -> bool:
    """Whether a process found in /proc is this account's and on this network. A browser of another account or in a
    container is listed there too, and may name the same port. Without /proc (macOS, Windows) no container is listed."""
    if not HAVE_PROC:
        return process_is_ours(int(pid))
    try:
        return (os.stat(f"/proc/{pid}").st_uid == os.getuid()
                and os.readlink(f"/proc/{pid}/ns/net") == os.readlink("/proc/self/ns/net"))
    except OSError:
        return False


def on_another_network(pid: int | str) -> bool | None:
    """Whether a process found in /proc has a network of its own, as in a container: it cannot listen on a port of ours.
    None for another account's process, where that may not be read. One of this account that hides it counts as beside us: a browser
    that may be ours is kept. One that has just ended listens on nothing either."""
    if not HAVE_PROC:
        return False
    try:
        return os.readlink(f"/proc/{pid}/ns/net") != os.readlink("/proc/self/ns/net")
    except PermissionError:
        try:  # not the owner of /proc/PID: for a process that hides itself that is root
            with open(f"/proc/{pid}/status") as f:
                uids = next(line for line in f if line.startswith("Uid:")).split()[1:]
        except (OSError, StopIteration):
            return None
        return False if str(os.getuid()) in uids else None
    except OSError:
        return True


def process_is_ours(pid: int, expected_start: str | None = None) -> bool:
    """Whether ``pid`` is a live process belonging to this user -- and, when
    an ``expected_start`` token is given, the same process originally
    recorded, not a later occupant of a recycled PID.

    chrome-agent launches Chrome as the invoking user, so a PID this user
    cannot signal is never one of our browsers. That is why this differs from
    ``process_is_running``, which deliberately treats PermissionError as
    "running": here PermissionError means "running but not ours". The
    distinction matters for PIDs recorded from inside a PID-namespaced
    sandbox (e.g. an agent CLI's bwrap): the namespace-local PID aliases to
    an unrelated host process -- often a root kernel thread -- which must
    never be treated as, or signalled as, our browser.
    """
    if IS_WINDOWS:
        if not windows.running(pid):  # None: not ours to look at, so not ours
            return False
    else:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
    if expected_start is not None:
        actual = process_start_time(pid=pid)
        if actual is not None and actual != expected_start:
            return False
    return True


def process_start_time(pid: int) -> str | None:
    """Opaque start-time identity token for a live process, or None.

    Two processes that ever shared a PID are told apart by start time, so
    (pid, start-token) is a durable process identity across PID reuse.
    Linux: field 22 of ``/proc/<pid>/stat`` (clock ticks since boot).
    Windows: GetProcessTimes creation FILETIME.
    Elsewhere: ``ps -o lstart=`` where available. Returns None when
    undeterminable -- callers treat that as "no identity evidence", never as
    a mismatch.
    """
    if IS_WINDOWS:
        return windows.start_time(pid)
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
        # Fields after the (comm) -- which may itself contain spaces/parens --
        # start at field 3; starttime is field 22, i.e. index 19 here.
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},  # one process, one token, whoever asks
        )
        value = result.stdout.strip()
        return value or None
    except Exception:
        return None


def take_lock(fd: int, wait: bool = True) -> bool | None:
    """Take the exclusive lock on an open file, waiting for it if ``wait``. False when somebody holds it, None when
    this system or this folder has no locks."""
    try:
        import fcntl
    except ImportError:
        return _take_windows_lock(fd, wait)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return True
    except BlockingIOError:
        return False
    except OSError:
        return None


def _take_windows_lock(fd: int, wait: bool) -> bool | None:
    try:
        import msvcrt
    except ImportError:
        return None
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except PermissionError:
            if not wait:
                return False
            time.sleep(0.02)
        except OSError:
            return None


def release_lock(fd: int) -> None:
    """Let go of a lock that ``take_lock`` gave, and close its file."""
    if IS_WINDOWS:  # closing frees it there too, but not at once
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    os.close(fd)


def while_in_use(action, seconds: float = 2.0):
    """``action()``, tried again for a moment on Windows, where a file that another process has open cannot be
    replaced, nor opened while it is being replaced."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return action()
        except PermissionError:
            if not IS_WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
