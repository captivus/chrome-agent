"""Virtual X displays that chrome-agent starts, shares and removes itself.

A headed browser opening on the user's desktop takes focus from them, and
headless is no substitute (sites detect it). So an agent's browser goes on a
virtual X display: a real headed Chrome, drawn into an Xvfb nobody looks at.

chrome-agent manages those displays itself:

- **Find or start.** ``acquire_display`` reuses a display chrome-agent already
  manages, or starts a new Xvfb on the first free number from ``FIRST_DISPLAY``
  up (clear of the :9x numbers people pick by hand). A file lock serializes
  concurrent launches so two agents do not race for one number.
- **Shared.** Every agent browser goes on the same display while it is up, so
  one Xvfb serves many instances.
- **Removed with its last browser.** Each managed display has a small detached
  *keeper* process (``python -m chrome_agent.virtual_display``). It checks
  every few seconds whether any process still runs with ``DISPLAY`` set to
  that display (Chrome's helpers carry it, so this sees a browser however it
  was stopped -- ``stop``, a closed window, a crash, a kill) and stops the
  Xvfb once nothing has used it for two checks in a row.

Xvfb's own ``-terminate`` (exit when the last client leaves) looks like the
obvious tool and is unusable: the server exits on *any* connection closing,
including a bare socket probe (``desktop.display_running``) and any brief gap
before a browser connects.

A launch *claims* the display (touches ``<n>.claim``) before starting Chrome;
the keeper leaves a display alone for ``CLAIM_GRACE`` seconds after a claim, so
a browser that is still starting is never pulled out from under. Each managed
display is recorded in ``<n>.json`` (Xvfb's PID, PID namespace, start time and command line),
which is how ``status``, ``save`` and ``cleanup`` recognize one, and how
``cleanup`` re-arms a keeper that was killed.
"""

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

from .owner import _pid_namespace
from .registry import _can_prune_shared_state
from .state_dir import account_dir
from .utils import process_is_ours, process_start_time

# Outside /tmp/chrome-agent on purpose: every launch sweeps that directory for
# orphaned profiles, and an older chrome-agent would take this for one.
# CHROME_AGENT_DISPLAY_DIR moves it (tests use it to keep their displays apart
# from real ones; the keeper inherits it).
STATE_DIR = account_dir("/tmp/chrome-agent-displays", "CHROME_AGENT_DISPLAY_DIR")
FIRST_DISPLAY = 100
LAST_DISPLAY = 199
SCREEN = "1920x1080x24"
CHECK_INTERVAL = 2.0
CLAIM_GRACE = 30.0
START_TIMEOUT = 10.0


class VirtualDisplayError(RuntimeError):
    """A virtual display could not be provided."""


INSTALL_HINT = (
    "an agent's browser goes on a virtual X display, which needs Xvfb, and "
    "Xvfb is not installed (Debian/Ubuntu: sudo apt install xvfb; Fedora: "
    "sudo dnf install xorg-x11-server-Xvfb; Arch: sudo pacman -S "
    "xorg-server-xvfb). Or launch with --display desktop to use your screen, "
    "or --headless for no window at all"
)


def _state_dir() -> str:
    os.makedirs(STATE_DIR, exist_ok=True)
    return STATE_DIR


def _number(display: str) -> str:
    return display.split(":", 1)[-1].split(".", 1)[0]


def _record_path(display: str) -> str:
    return os.path.join(STATE_DIR, f"{_number(display)}.json")


def _claim_path(display: str) -> str:
    return os.path.join(STATE_DIR, f"{_number(display)}.claim")


def _read_record(display: str) -> dict | None:
    try:
        with open(_record_path(display)) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _server_alive(record: dict) -> bool:
    namespace = record.get("pidns")
    if namespace is not None:
        if namespace != _pid_namespace() or not record.get("start"):
            return False
    elif not _can_prune_shared_state() or not record.get("start"):
        return False  # A legacy PID is meaningful only in the host process view.
    if not process_is_ours(pid=record["pid"], expected_start=record.get("start")):
        return False
    # An exited Xvfb whose parent (a long-running launcher, e.g. a test run)
    # has not reaped it still answers signal 0; it is no server.
    try:
        with open(f"/proc/{record['pid']}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def managed_displays() -> dict[str, dict]:
    """Every live display chrome-agent manages: {":100": its record}."""
    found = {}
    try:
        names = os.listdir(STATE_DIR)
    except OSError:
        return found
    for name in names:
        if not name.endswith(".json"):
            continue
        display = f":{name[:-5]}"
        record = _read_record(display)
        if record and _server_alive(record):
            found[display] = record
    return found


def is_managed(display: str | None) -> bool:
    if not display:
        return False
    record = _read_record(display)
    return bool(record) and _server_alive(record)


def closed_to_others(argv: list[str]) -> bool:
    """Whether a server chrome-agent started with ARGV admits only its own account (since 21 Dec 2026)."""
    return "-auth" in argv


def is_open_to_others(display: str | None) -> bool:
    """A display chrome-agent manages that an older version started: every account of the computer can enter it."""
    record = _read_record(display) if display else None
    return bool(record) and _server_alive(record) and not closed_to_others(record.get("argv", []))


def ours_by_command(argv: list[str]) -> bool:
    """Whether ARGV is a command of ``start_and_keep``. Its key file is gone once that server ended, and a server started
    without the file would admit everybody: it is never started again from its command line."""
    if len(argv) != 10:
        return False
    display, size, key = argv[1], argv[4], argv[8]
    return argv[1:] == _options(display, size, key) and os.path.basename(key) == f"{_number(display)}.key"


def _options(display: str, size: str, key: str) -> list[str]:
    return [display, "-screen", "0", size, "-nolisten", "tcp", "-auth", key,
            "-noreset"]  # else it forgets who may enter each time its last window closes


def _enters_without_key(display: str) -> bool | None:
    """Whether the server lets this process in when it shows no key: the X greeting, and nothing after it. None: no answer."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(2)
        s.connect(f"/tmp/.X11-unix/X{_number(display)}")
        s.sendall(struct.pack("@BxHHHHxx", 0x6C if sys.byteorder == "little" else 0x42, 11, 0, 0, 0))
        answer = s.recv(8)[:1]
        return answer == b"\x01" if answer else None


def claim(display: str) -> None:
    """Tell the keeper a browser is about to start on ``display``."""
    path = _claim_path(display)
    with open(path, "a"):
        pass
    os.utime(path)


def _keeper_pids(display: str) -> list[int]:
    wanted = ["-m", "chrome_agent.virtual_display", f":{_number(display)}"]
    pids = []
    namespace = _pid_namespace()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid != os.getuid():
                continue  # another account's, or a container's with the same number
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if argv[1:4] == wanted and namespace is not None and _pid_namespace(entry) == namespace:
            pids.append(int(entry))
    return pids


def _spawn_keeper(display: str, start: bool = False) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "chrome_agent.virtual_display", display, *(["--start"] if start else [])],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _number_free(n: int) -> bool:
    """Nothing answers on :n. A socket or lock file left by a server that was
    killed (one in a sandbox dies with it) does not count: Xvfb clears stale
    ones itself, and refuses a lock a live server holds -- ``_start`` then
    moves on to the next number."""
    from .desktop import display_running

    if not _can_prune_shared_state():
        # A PID or socket hidden from this caller can still be in use on the host.
        if any(os.path.lexists(path) for path in (_record_path(f":{n}"),
                                                f"/tmp/.X{n}-lock", f"/tmp/.X11-unix/X{n}")):
            return False
    return not display_running(f":{n}")


def _start(n: int) -> dict | None:
    """Have a keeper start an Xvfb on :n and wait for it to answer. Returns its
    record, or None if it did not come up (the number was taken meanwhile).

    The keeper (detached, a session of its own) starts the server, records it
    as pending, marks it ready once it answers, and stops it once nothing uses
    it: a launcher that dies at any point (Ctrl-C, its process group killed)
    leaves nothing that no one will stop. Review of f2ba3c4."""
    display = f":{n}"
    claim(display)
    keeper = _spawn_keeper(display, start=True)
    deadline = time.monotonic() + START_TIMEOUT + 2
    while time.monotonic() < deadline:
        record = _read_record(display)
        if record and record.get("keeper") == keeper.pid and record.get("ready") and _server_alive(record):
            return record
        if keeper.poll() is not None:
            return None
        time.sleep(0.05)
    return None


def _write_record(display: str, record: dict) -> None:
    _state_dir()
    tmp = _record_path(display) + f".{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(record, f)
    os.replace(tmp, _record_path(display))


def acquire_display() -> str:
    """A managed virtual display for a browser about to launch: an existing
    one if chrome-agent already runs one, else a new Xvfb. The display is
    claimed before it is returned (see the module docstring)."""
    if not sys.platform.startswith("linux"):
        raise VirtualDisplayError(
            "virtual displays need X11 (Linux); on this platform launch with "
            "--display desktop or --headless"
        )
    if shutil.which("Xvfb") is None:
        raise VirtualDisplayError(INSTALL_HINT)

    with open(os.path.join(_state_dir(), ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for display, record in sorted(managed_displays().items(), key=lambda found: int(_number(found[0]))):
            if not record.get("ready", True):
                continue  # still starting, or its launch died meanwhile: its keeper sees to it; never handed out unanswered
            if not closed_to_others(record.get("argv", [])):
                continue  # started before screens were closed: every account can enter it; it ends with its last browser
            claim(display)
            if not _keeper_pids(display):
                _spawn_keeper(display)
            return display
        for n in range(FIRST_DISPLAY, LAST_DISPLAY + 1):
            if not _number_free(n):
                continue
            record = _start(n)
            if record is None:
                continue
            display = record["display"]
            claim(display)
            return display
    raise VirtualDisplayError(
        f"could not start Xvfb on any display :{FIRST_DISPLAY}-:{LAST_DISPLAY} "
        f"(see {STATE_DIR}/<n>.log)"
    )


def display_users(display: str, exclude: set[int] = frozenset()) -> list[int]:
    """PIDs of our processes running with DISPLAY set to ``display``."""
    number = _number(display)
    wanted = {f"DISPLAY=:{number}".encode(), f"DISPLAY=:{number}.0".encode()}
    users = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) in exclude:
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as f:
                items = f.read().split(b"\0")
        except OSError:
            continue
        if any(item in wanted for item in items):
            users.append(int(entry))
    return users


def _claimed_recently(display: str) -> bool:
    try:
        return time.time() - os.path.getmtime(_claim_path(display)) < CLAIM_GRACE
    except OSError:
        return False


def _forget(display: str) -> None:
    for path in (_record_path(display), _claim_path(display),
                 os.path.join(STATE_DIR, f"{_number(display)}.key"),
                 os.path.join(STATE_DIR, f"{_number(display)}.log")):
        try:
            os.remove(path)
        except OSError:
            pass


def stop_display(display: str) -> bool:
    """Stop a managed display's Xvfb (verified by pid and start time)."""
    record = _read_record(display)
    if not record or not _server_alive(record):
        return False
    try:
        os.kill(record["pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5
    while _server_alive(record) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _server_alive(record):
        try:
            os.kill(record["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass
    if _own(_read_record(display), record):
        _forget(display)
    return True


def _own(record: dict | None, mine: dict) -> bool:
    return record is not None and all(record.get(key) == mine.get(key) for key in ("pid", "start", "pidns"))


def _drop(display: str, mine: dict, log: bool) -> None:
    """Remove DISPLAY's record and claim (and its log if LOG), under the lock, only while the record is MINE's: a
    keeper never touches a later server's files (review of f2ba3c4)."""
    with open(os.path.join(_state_dir(), ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not _own(_read_record(display), mine):
            return
        for path in (_record_path(display), _claim_path(display),
                     os.path.join(STATE_DIR, f"{_number(display)}.key"),
                     *([os.path.join(STATE_DIR, f"{_number(display)}.log")] if log else [])):
            try:
                os.remove(path)
            except OSError:
                pass


def write_key(path: str, display: str) -> None:
    """An X authority file with a key nobody else knows. A server started with one admits nobody without it; without one
    it admits every account of the computer, which then sees and operates the browsers on it (21 Dec 2026)."""
    parts = [socket.gethostname().encode(), _number(display).encode(), b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16)]
    entry = struct.pack(">H", 256) + b"".join(struct.pack(">H", len(p)) + p for p in parts)  # 256: this computer
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(entry)


def admit_own_account(display: str, key: str) -> bool:
    """Let this account's programs onto DISPLAY without the key, so that Chrome and every other client starts as
    before. The server learns a caller's account from the kernel. False: it is not ready yet, it took no notice of the
    key (it would let everybody in), or it did not take the rule. Both are asked of the server, not concluded."""
    from Xlib import X
    from Xlib.display import Display

    before = os.environ.get("XAUTHORITY")
    os.environ["XAUTHORITY"] = key
    try:
        if _enters_without_key(display):
            return False
        server = Display(display)
        try:
            server.change_hosts(X.HostInsert, X.FamilyServerInterpreted, list(f"localuser\0#{os.getuid()}".encode()))
            server.sync()
        finally:
            server.close()
    except Exception:  # noqa: BLE001 - the caller tries again until its deadline
        return False
    finally:
        if before is None:
            os.environ.pop("XAUTHORITY", None)
        else:
            os.environ["XAUTHORITY"] = before
    try:
        return _enters_without_key(display)
    except OSError:
        return False


def start_and_keep(display: str) -> None:
    """The keeper of a new display: start its Xvfb, record it (pending, then ready once it answers), keep it."""
    from .desktop import display_running

    key = os.path.join(_state_dir(), f"{_number(display)}.key")
    write_key(key, display)
    argv = [shutil.which("Xvfb") or "Xvfb", *_options(display, SCREEN, key)]
    log = open(os.path.join(_state_dir(), f"{_number(display)}.log"), "w")
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    finally:
        log.close()
    mine = {"display": display, "pid": process.pid, "start": process_start_time(pid=process.pid),
            "pidns": _pid_namespace(), "argv": argv,
            "started": time.time(), "keeper": os.getpid(), "ready": False}
    _write_record(display, mine)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline and process.poll() is None:
        if display_running(display) and admit_own_account(display, key):
            mine["ready"] = True
            _write_record(display, mine)
            break
        time.sleep(0.05)
    else:
        if process.poll() is None:
            process.kill()
        process.wait()
        _drop(display, mine, log=False)  # its log stays: the launch's error names it
        return
    keep(display, mine)
    if process.poll() is None:
        process.wait(timeout=10)


def keep(display: str, mine: dict | None = None) -> None:
    """The keeper loop: stop the display once nothing has used it for two
    checks in a row, and no launch has claimed it recently. Bound to one
    server (MINE, or the one recorded when it starts): it never stops or
    forgets a server that took the number later."""
    if mine is None:
        mine = _read_record(display)
        if not mine:
            return
    idle_checks = 0
    while True:
        record = _read_record(display)
        if not _own(record, mine):
            if record is not None or not _server_alive(mine):
                return
            # Losing metadata is not a reason to stop an X server. Restore the
            # record only if it is still absent and the same server is alive.
            with open(os.path.join(_state_dir(), ".lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if os.path.lexists(_record_path(display)) or not _server_alive(mine):
                    return
                _write_record(display, mine)
            idle_checks = 0
            continue
        if not _server_alive(record):
            _drop(display, mine, log=True)
            return
        busy = _claimed_recently(display) or display_users(
            display, exclude={os.getpid(), record["pid"]}
        )
        idle_checks = 0 if busy else idle_checks + 1
        if idle_checks >= 2:
            with open(os.path.join(_state_dir(), ".lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                # Re-check under the lock: a launch may have just claimed it, or another server taken the number.
                if (not _claimed_recently(display) and _own(_read_record(display), mine)
                        and not display_users(display, exclude={os.getpid(), record["pid"]})):
                    stop_display(display)
                    return
            idle_checks = 0
        time.sleep(CHECK_INTERVAL)


def rearm_keepers() -> list[str]:
    """Start a keeper for every managed display that has lost its own (the
    keeper was killed), and drop the records of displays that are gone (one
    started inside a sandbox dies with it, keeper and all). Returns the
    re-armed displays. Used by ``cleanup``."""
    from .desktop import display_running

    if _can_prune_shared_state():
        with open(os.path.join(_state_dir(), ".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in os.listdir(STATE_DIR):
                if name.endswith(".json"):
                    display = f":{name[:-5]}"
                    record = _read_record(display)
                    if not (record and _server_alive(record)) and not display_running(display):
                        _forget(display)
    rearmed = []
    for display in managed_displays():
        if not _keeper_pids(display):
            _spawn_keeper(display)
            rearmed.append(display)
    return rearmed


def main() -> None:
    """Entry point: ``python -m chrome_agent.virtual_display :N``."""
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--start"):
        print("usage: python -m chrome_agent.virtual_display :N [--start]", file=sys.stderr)
        sys.exit(2)
    try:
        if len(sys.argv) == 3:
            start_and_keep(sys.argv[1])
        else:
            keep(sys.argv[1])
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
