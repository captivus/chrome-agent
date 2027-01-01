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
import tempfile
import time

from .owner import _pid_namespace
from . import state_dir
from .utils import process_is_ours, process_start_time

# Outside /tmp/chrome-agent on purpose: every launch sweeps that directory for
# orphaned profiles, and an older chrome-agent would take this for one.
# CHROME_AGENT_DISPLAY_DIR moves it (tests use it to keep their displays apart
# from real ones; the keeper inherits it).
STATE_DIR = state_dir.scoped_state_dir("/tmp/chrome-agent-displays", "CHROME_AGENT_DISPLAY_DIR")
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
            record = json.load(f)
        return record if isinstance(record, dict) and isinstance(record.get("pid"), int) else None
    except (OSError, json.JSONDecodeError):
        return None


def _server_alive(record: dict) -> bool:
    namespace = record.get("pidns")
    if namespace is not None:
        if namespace != _pid_namespace() or not record.get("start"):
            return False
    elif not state_dir.may_change_state() or not record.get("start"):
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
    if not state_dir.may_change_state(path):
        raise PermissionError("Cannot claim a display outside the visible chrome-agent state")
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

    return not any(os.path.lexists(path) for path in (
        _record_path(f":{n}"), f"/tmp/.X{n}-lock", f"/tmp/.X11-unix/X{n}",
    )) and not display_running(f":{n}")


def _start(n: int) -> dict | None:
    """Have a keeper start an Xvfb on :n and wait for it to answer. Returns its
    record, or None if it did not come up (the number was taken meanwhile).

    The keeper (detached, a session of its own) starts the server, records it
    as pending, marks it ready once it answers, and stops it once nothing uses
    it: a launcher that dies at any point (Ctrl-C, its process group killed)
    leaves nothing that no one will stop. Review of f2ba3c4."""
    display = f":{n}"
    keeper = _spawn_keeper(display, start=True)
    deadline = time.monotonic() + START_TIMEOUT + 2
    while time.monotonic() < deadline:
        record = _read_record(display)
        if record and record.get("ready") and _server_alive(record):
            return record
        if keeper.poll() is not None:
            return None
        time.sleep(0.05)
    return None


def _write_record(display: str, record: dict) -> None:
    if not state_dir.may_change_state(_record_path(display)):
        raise PermissionError("Cannot write a display record outside the visible chrome-agent state")
    fd, tmp = tempfile.mkstemp(prefix=".display-record-", dir=_state_dir())
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(record, f)
        os.replace(tmp, _record_path(display))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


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

    if not state_dir.may_change_state(STATE_DIR, os.path.join(STATE_DIR, ".lock")):
        raise VirtualDisplayError("Cannot acquire a display outside the visible chrome-agent state")

    with open(os.path.join(_state_dir(), ".lock"), "a") as lock:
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
        if _number_free(n) and (record := _start(n)):
            return record["display"]
    raise VirtualDisplayError(
        f"could not start Xvfb on any display :{FIRST_DISPLAY}-:{LAST_DISPLAY} "
        "without an available, verified X server"
    )


def _claimed_recently(display: str) -> bool:
    try:
        return time.time() - os.path.getmtime(_claim_path(display)) < CLAIM_GRACE
    except OSError:
        return False


def _display_paths(display: str) -> tuple[str, ...]:
    return (
        _record_path(display), _claim_path(display),
        os.path.join(STATE_DIR, f"{_number(display)}.key"),
        os.path.join(STATE_DIR, f"{_number(display)}.log"),
    )


def _forget(display: str, mine: dict | None = None) -> None:
    paths = _display_paths(display)
    if not state_dir.may_change_state(*paths):
        return
    if mine is not None:
        if not _own(_read_record(display), mine):
            return
        staging = mine.get("staging")
        if (staging and os.path.dirname(staging) == STATE_DIR
                and os.path.basename(staging).startswith(".xvfb-")
                and state_dir.may_change_state(staging)):
            shutil.rmtree(staging, ignore_errors=True)
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def stop_display(display: str) -> bool:
    """Stop a managed display's Xvfb (verified by pid and start time)."""
    record = _read_record(display)
    if (not state_dir.may_change_state(*_display_paths(display))
            or not record or not _server_alive(record)):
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
    _forget(display, record)
    return True


def _own(record: dict | None, mine: dict) -> bool:
    return record is not None and all(record.get(key) == mine.get(key) for key in ("pid", "start", "pidns"))


def _drop(display: str, mine: dict) -> None:
    lock_path = os.path.join(STATE_DIR, ".lock")
    if not state_dir.may_change_state(lock_path, *_display_paths(display)):
        return
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _forget(display, mine)


def write_key(path: str, display: str) -> None:
    """An X authority file with a key nobody else knows. A server started with one admits nobody without it; without one
    it admits every account of the computer, which then sees and operates the browsers on it (21 Dec 2026)."""
    if not state_dir.may_change_state(path):
        raise PermissionError("Cannot write an X key outside the visible chrome-agent state")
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


def _serves_display(display: str, pid: int) -> bool:
    """Verify that the pathname listener belongs to the Xvfb we started."""
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect(f"/tmp/.X11-unix/X{_number(display)}")
            peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", peer)[0] == pid
    except OSError:
        return False


def start_and_keep(display: str) -> None:
    """Start Xvfb privately and publish only after it is usable."""
    lock_path = os.path.join(STATE_DIR, ".lock")
    if not state_dir.may_change_state(lock_path, *_display_paths(display)):
        return
    with open(os.path.join(_state_dir(), ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not _number_free(int(_number(display))) or any(
            os.path.lexists(path) for path in _display_paths(display)
        ):
            return
        staging = tempfile.mkdtemp(prefix=".xvfb-", dir=STATE_DIR)
        key = os.path.join(staging, f"{_number(display)}.key")
        log_path = os.path.join(staging, "Xvfb.log")
        claim_source = os.path.join(staging, "claim")
        published = []
        process = mine = None
        try:
            write_key(key, display)
            argv = [shutil.which("Xvfb") or "Xvfb", *_options(display, SCREEN, key)]
            with open(log_path, "w") as log:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            mine = {"display": display, "pid": process.pid, "start": process_start_time(pid=process.pid),
                    "pidns": _pid_namespace(), "argv": argv, "started": time.time(),
                    "keeper": os.getpid(), "ready": True, "staging": staging}
            deadline = time.monotonic() + START_TIMEOUT
            while time.monotonic() < deadline and process.poll() is None:
                if _serves_display(display, process.pid) and admit_own_account(display, key) and _server_alive(mine):
                    with open(claim_source, "x"):
                        pass
                    for source, target in zip((claim_source, key, log_path), _display_paths(display)[1:]):
                        os.link(source, target)  # Never replace another process's files.
                        published.append((source, target))
                    _write_record(display, mine)
                    break
                time.sleep(0.05)
            else:
                return
        finally:
            if mine is None or not _own(_read_record(display), mine):
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                for source, target in published:
                    with contextlib.suppress(FileNotFoundError):
                        if os.path.samefile(source, target):
                            os.unlink(target)
                shutil.rmtree(staging, ignore_errors=True)

    keep(display, mine)


def _query_client_count(display: str) -> int | None:
    from Xlib.display import Display

    try:
        with contextlib.closing(Display(display)) as server:
            server.res_query_version()
            clients = server.res_query_clients().clients
            own_base = server.display.info.resource_id_base
            if not any(client.resource_base == own_base for client in clients):
                return None
            return sum(client.resource_base not in (0, own_base) for client in clients)
    except Exception:
        return None  # Xlib/socket failures and a missing X-Resource extension are inconclusive.


def _display_idle(display: str) -> bool:
    try:
        result = subprocess.run([sys.executable, "-m", "chrome_agent.virtual_display", display, "--clients"],
                                capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "0"


def keep(display: str, mine: dict | None = None) -> None:
    """The keeper loop: stop the display once nothing has used it for two
    checks in a row, and no launch has claimed it recently. Bound to one
    server (MINE, or the one recorded when it starts): it never stops or
    forgets a server that took the number later."""
    lock_path = os.path.join(STATE_DIR, ".lock")
    if not state_dir.may_change_state(lock_path, *_display_paths(display)):
        return
    if mine is None:
        mine = _read_record(display)
        if not mine or not _server_alive(mine):
            return  # Only a running server in this process view can be adopted.
    idle_checks = 0
    while True:
        record = _read_record(display)
        if record is not None and not _own(record, mine):
            return
        if not _server_alive(mine):
            _drop(display, mine)
            return
        if record is None:
            try:
                with open(lock_path, "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    current = _read_record(display)
                    if current is not None and not _own(current, mine):
                        return
                    if (current is None and _server_alive(mine)
                        and _serves_display(display, mine["pid"])):
                        _write_record(display, mine)
            except OSError:
                pass  # Keep watching and retry; unreadable state cannot justify stopping.
            idle_checks = 0
            time.sleep(CHECK_INTERVAL)
            continue
        idle = (not _claimed_recently(display) and _serves_display(display, mine["pid"])
                and _display_idle(display))
        idle_checks = idle_checks + 1 if idle else 0
        if idle_checks >= 2:
            with open(lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if (not _claimed_recently(display) and _own(_read_record(display), mine)
                        and _serves_display(display, mine["pid"]) and _display_idle(display)):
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

    lock_path = os.path.join(STATE_DIR, ".lock")
    if not state_dir.may_change_state(lock_path):
        return []
    if state_dir.may_change_state():
        with open(os.path.join(_state_dir(), ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in os.listdir(STATE_DIR):
                if name.endswith(".json"):
                    display = f":{name[:-5]}"
                    record = _read_record(display)
                    if not (record and _server_alive(record)) and not display_running(display):
                        _forget(display, record)
    rearmed = []
    for display in managed_displays():
        if not _keeper_pids(display):
            _spawn_keeper(display)
            rearmed.append(display)
    return rearmed


def main() -> None:
    """Entry point: ``python -m chrome_agent.virtual_display :N``."""
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] not in ("--start", "--clients")):
        print("usage: python -m chrome_agent.virtual_display :N [--start]", file=sys.stderr)
        sys.exit(2)
    try:
        if len(sys.argv) == 3 and sys.argv[2] == "--clients":
            count = _query_client_count(sys.argv[1])
            if count is None:
                sys.exit(1)
            print(count)
        elif len(sys.argv) == 3:
            start_and_keep(sys.argv[1])
        else:
            keep(sys.argv[1])
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
