"""Ends a browser whose launch did not finish.

The browser starts in a session of its own (launcher.py), so a signal to the launching command's process group no
longer reaches it. Until the launch has registered it and handed it to its supervisor, this guard is what ends it if
the launch does not get there: the launcher holds the write end of the guard's stdin and writes ``ok`` once the
handoff is done. End of input without ``ok`` (the launcher raised, was interrupted, or was killed, group and all)
ends the browser, if it is still that very process (pid and start time), with its whole session.

Run as ``python -m chrome_agent.startup_guard PID PID_START``, in a session of its own.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

from .processes import has_ended, own_session
from .utils import IS_WINDOWS, process_is_running, process_start_time


class StartupGuard:
    """The launcher's side: ``release()`` once the browser is handed over, ``abandon()`` to have it ended now."""

    def __init__(self, proc: subprocess.Popen | None):
        self.proc = proc

    @classmethod
    def start(cls, pid: int, pid_start: str | None) -> "StartupGuard":
        if pid_start is None:  # no identity to check against: nothing can be ended safely
            return cls(None)
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "chrome_agent.startup_guard", str(pid), pid_start],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, **own_session(),
            )
        except OSError:
            return cls(None)
        return cls(proc)

    def _finish(self, word: bytes) -> None:
        if self.proc is None:
            return
        proc, self.proc = self.proc, None
        try:
            if word:
                proc.stdin.write(word)
            proc.stdin.close()
        except OSError:
            pass
        if not word:
            try:
                proc.wait(timeout=8)  # the browser is ended before the launch's error is reported
            except subprocess.TimeoutExpired:
                pass

    def release(self) -> None:
        self._finish(b"ok")

    def abandon(self) -> None:
        self._finish(b"")


def _same(pid: int, start: str) -> bool:
    """Still that very process, and not already ended (a zombie waits only for its parent to collect it)."""
    return process_is_running(pid) and not has_ended(pid) and process_start_time(pid=pid) == start


def end_browser(pid: int, start: str) -> None:
    if not _same(pid, start):
        return
    if IS_WINDOWS:  # its helpers end by themselves
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        return
    for sig, wait in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pid, sig)  # the browser leads its own session: its renderers and helpers go with it
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, sig)
            except OSError:
                return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _same(pid, start):
                return
            time.sleep(0.1)


def main(argv: list[str]) -> int:
    pid, start = int(argv[1]), argv[2]
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    got = b""
    while True:
        try:
            chunk = os.read(0, 16)
        except InterruptedError:
            continue
        except OSError:
            break
        if not chunk:
            break
        got += chunk
    if got.strip() != b"ok":
        end_browser(pid, start)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
