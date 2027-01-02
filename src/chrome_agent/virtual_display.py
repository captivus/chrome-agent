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
  *keeper* process (``python -m chrome_agent.virtual_display``). It asks
  the X server about connected clients and stops Xvfb after two idle checks.
  A missing display record is repaired rather than treated as a shutdown.

Xvfb's own ``-terminate`` (exit when the last client leaves) looks like the
obvious tool and is unusable: the server exits on *any* connection closing,
including a bare socket probe (``desktop.display_running``) and any brief gap
before a browser connects.

A launch *claims* the display (touches ``<n>.claim``) before starting Chrome;
the keeper leaves a display alone for ``CLAIM_GRACE`` seconds after a claim, so
a browser that is still starting is never pulled out from under. Each managed
display is recorded in ``<n>.json`` (Xvfb's pid, start time and command line),
which is how ``status``, ``save`` and ``cleanup`` recognize one, and how
``cleanup`` re-arms a keeper that was killed.
"""

import contextlib
import fcntl
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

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
SCOPE_TIMEOUT = 2.0
CLIENT_QUERY_GRACE = 120.0

logger = logging.getLogger(__name__)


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
        if isinstance(record, dict) and type(record.get("pid")) is int and 0 < record["pid"] < 2**31:
            if isinstance(record.get("start"), str) and record["start"]:
                return record
        return None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _server_alive(record: dict) -> bool:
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
        if argv[1:4] == wanted:
            pids.append(int(entry))
    return pids


def _spawn_keeper(display: str, start: bool = False) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "chrome_agent.virtual_display", display, *(["--start"] if start else [])],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _number_free(n: int) -> bool:
    """An X server may still listen on its abstract socket after unlinking its pathname."""
    from .desktop import display_running

    if display_running(f":{n}"):
        return False
    path = f"/tmp/.X11-unix/X{n}"
    try:
        with open("/proc/net/unix") as sockets:
            return not any(line.rstrip().endswith((f" {path}", f" @{path}")) for line in sockets)
    except OSError:
        return False


def _start(n: int) -> dict | None:
    """Have a keeper start an Xvfb on :n and wait for it to answer. Returns its
    record, or None if it did not come up (the number was taken meanwhile).

    The keeper (detached, a session of its own) starts the server, records it
    as pending, marks it ready once it answers, and stops it once nothing uses
    it: a launcher that dies at any point (Ctrl-C, its process group killed)
    leaves nothing that no one will stop. Review of f2ba3c4."""
    display = f":{n}"
    keeper = _spawn_keeper(display, start=True)
    deadline = time.monotonic() + SCOPE_TIMEOUT + START_TIMEOUT + 2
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
            if not _number_free(n) or _keeper_pids(f":{n}"):
                continue
            record = _start(n)
            if record is None:
                continue
            display = record["display"]
            claim(display)
            return display
    raise VirtualDisplayError(
        f"could not start and verify Xvfb on any display :{FIRST_DISPLAY}-:{LAST_DISPLAY}"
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


def stop_display(display: str, *, expected: dict | None = None) -> bool:
    """Stop a managed display's Xvfb (verified by pid and start time)."""
    record = _read_record(display)
    if not record or (expected is not None and not _own(record, expected)):
        return False
    if _server_alive(record):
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
    _forget(display)
    if not _server_alive(record):
        _remove_staging(record)
    return True


def _remove_staging(record: dict) -> None:
    staging = record.get("staging")
    if staging and os.path.dirname(staging) == STATE_DIR and os.path.basename(staging).startswith(".xvfb-"):
        shutil.rmtree(staging, ignore_errors=True)


def _own(record: dict | None, mine: dict) -> bool:
    return bool(record) and record.get("pid") == mine["pid"] and record.get("start") == mine["start"]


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
        _remove_staging(mine)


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


def _serves_display(display: str, pid: int) -> bool:
    """Verify the pathname listener with kernel peer credentials."""
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect(f"/tmp/.X11-unix/X{_number(display)}")
            peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", peer)[0] == pid
    except OSError:
        return False


def _keeper_scope_skip_reason() -> str | None:
    if not _can_prune_shared_state():
        return "host PID namespace unavailable"
    uid = os.getuid()
    runtime = Path("/run/user") / str(uid)
    try:
        # Linux reserves these initial namespace inode numbers in linux/nsfs.h.
        if (os.readlink("/proc/self/ns/mnt") != "mnt:[4026531832]"
                or os.readlink("/proc/self/ns/net") != "net:[4026531833]"):
            return "host mount or network namespace unavailable"
        cgroups = Path("/proc/self/cgroup").read_text().splitlines()
        if not any(f"/user@{uid}.service/" in line and line.endswith(".service") for line in cgroups):
            return "the launcher is outside a systemd user service"
        if not (runtime / "systemd/private").is_socket():
            return "no systemd user manager"
        if not (runtime / "bus").is_socket():
            return "systemd user bus unavailable"
    except OSError:
        return "could not verify the host user service"
    return None


def _scope_keeper(display: str) -> str | None:
    """Try once to move this keeper, and return a concise reason on fallback."""
    try:
        reason = _keeper_scope_skip_reason()
        if reason:
            return reason
        runtime = Path("/run/user") / str(os.getuid())
        pid = os.getpid()
        unit = f"chrome-agent-display-{_number(display)}-{pid}.scope"
        deadline = time.monotonic() + SCOPE_TIMEOUT
        subprocess.run([
            "busctl", f"--address=unix:path={runtime / 'bus'}", f"--timeout={SCOPE_TIMEOUT}s", "call",
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
            unit, "fail", "3", "PIDs", "au", "1", str(pid),
            "Description", "s", f"chrome-agent keeper for {display}",
            "CollectMode", "s", "inactive-or-failed", "0",
        ], capture_output=True, check=True, timeout=SCOPE_TIMEOUT)
        # Starting the transient unit returns a job, so wait for placement.
        while time.monotonic() < deadline:
            if any(line.endswith(f"/{unit}") for line in Path("/proc/self/cgroup").read_text().splitlines()):
                return None
            time.sleep(max(0.0, min(0.05, deadline - time.monotonic())))
    except FileNotFoundError:
        return "busctl is unavailable"
    except subprocess.TimeoutExpired:
        return "systemd scope request timed out"
    except subprocess.CalledProcessError:
        return "systemd scope request failed"
    except OSError:
        return "could not verify systemd scope membership"
    except Exception as exc:
        return f"unexpected systemd scope setup error ({type(exc).__name__})"
    return "systemd scope membership was not verified within the deadline"


def start_and_keep(display: str) -> None:
    """Publish the display only when our Xvfb owns the socket and is ready."""
    number = _number(display)
    record_path = _record_path(display)
    key_path = os.path.join(STATE_DIR, f"{number}.key")
    log_path = os.path.join(STATE_DIR, f"{number}.log")
    claim_path = _claim_path(display)
    if any(os.path.lexists(path) for path in (key_path, claim_path, record_path)):
        return
    if not _number_free(int(number)) or set(_keeper_pids(display)) - {os.getpid()}:
        return

    scope_fallback = _scope_keeper(display)
    staging = tempfile.mkdtemp(prefix=".xvfb-", dir=_state_dir())
    paths = (key_path, log_path, claim_path, record_path)
    staged = tuple(os.path.join(staging, os.path.basename(path)) for path in paths)
    key, log, initial_claim, record = staged
    old_log = os.path.lexists(log_path)
    publication = [(source, target) for source, target in zip(staged, paths) if not old_log or target != log_path]
    process = None
    published = []
    try:
        write_key(key, display)
        argv = [shutil.which("Xvfb") or "Xvfb", *_options(display, SCREEN, key)]
        if old_log:
            try:
                fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                return
            output = os.fdopen(fd, "wb")
        else:
            output = open(log, "wb")
        with output as out:
            if not stat.S_ISREG(os.fstat(out.fileno()).st_mode):
                return
            if scope_fallback:
                with contextlib.suppress(OSError):
                    os.write(out.fileno(), f"chrome-agent: keeper scope skipped: {scope_fallback}\n".encode())
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        mine = {"display": display, "pid": process.pid, "start": process_start_time(pid=process.pid),
                "argv": argv, "started": time.time(), "keeper": os.getpid(), "ready": True,
                "staging": staging}
        if mine["start"] is None:
            return
        deadline = time.monotonic() + START_TIMEOUT
        while process.poll() is None and time.monotonic() < deadline:
            if (_serves_display(display, process.pid) and admit_own_account(display, key)
                    and _serves_display(display, process.pid)):
                break
            time.sleep(0.05)
        else:
            return

        with open(initial_claim, "x"):
            pass
        with open(record, "w") as out:
            json.dump(mine, out)
        for source, target in publication:
            os.link(source, target)  # Publish the record last, and never replace a competing file.
            published.append((source, target))
    except FileExistsError:
        return
    finally:
        if len(published) != len(publication):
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
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        return  # A live Xvfb still needs its staged key.
    _remove_staging(mine)


def _query_client_count(display: str) -> int | None:
    from Xlib.display import Display

    try:
        with contextlib.closing(Display(display)) as server:
            server.res_query_version()
            clients = server.res_query_clients().clients
            own_base = server.display.info.resource_id_base
            if any(client.resource_base == own_base for client in clients):
                return sum(client.resource_base not in (0, own_base) for client in clients)
    except Exception:  # Xlib failures and missing X-Resource support are inconclusive.
        pass
    return None


def _client_count(display: str) -> int | None:
    # Bound the X request: a wedged server must not block record recovery.
    try:
        result = subprocess.run([sys.executable, "-m", "chrome_agent.virtual_display", display, "--clients"],
                                capture_output=True, text=True, timeout=2)
        if result.returncode == 0:
            return int(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def _no_registered_browser(display: str) -> bool:
    from .registry import REGISTRY_PATH

    try:
        with open(REGISTRY_PATH) as f:
            entries = json.load(f)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return isinstance(entries, dict) and all(
        isinstance(entry, dict) and entry.get("display") != display
        for entry in entries.values()
    )


def keep(display: str, mine: dict | None = None) -> None:
    """Repair missing metadata for our live Xvfb and retire it only when idle."""
    if mine is None:
        if not _can_prune_shared_state():
            logger.warning("Cannot adopt virtual display %s from this PID namespace; left alone", display)
            return
        mine = _read_record(display)
        if mine is None:
            return

    unanswered_since = None

    def idle_reason() -> str | None:
        nonlocal unanswered_since
        if _claimed_recently(display) or not _serves_display(display, mine["pid"]):
            unanswered_since = None
            return None
        clients = _client_count(display)
        if clients is not None:
            unanswered_since = None
            return "X-Resource reported zero clients" if clients == 0 else None
        now = time.monotonic()
        if unanswered_since is None:
            unanswered_since = now
        if (now - unanswered_since >= CLIENT_QUERY_GRACE and _no_registered_browser(display)
                and not display_users(display, exclude={os.getpid(), mine["pid"]})):
            return f"X-Resource inconclusive for {CLIENT_QUERY_GRACE:g}s, no registry entry or DISPLAY process"
        return None

    first_idle = None
    lock_path = os.path.join(_state_dir(), ".lock")
    while True:
        record = _read_record(display)
        if record is not None and not _own(record, mine):
            return
        if not _server_alive(mine):
            _drop(display, mine, log=True)
            return
        if record is None:
            try:
                with open(lock_path, "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    current = _read_record(display)
                    if current is not None and not _own(current, mine):
                        return
                    if current is None and _server_alive(mine):
                        _write_record(display, mine)
            except OSError:
                pass  # Retry unreadable or unwritable metadata without stopping the server.
            first_idle = None
            unanswered_since = None
        elif first_idle:
            with open(lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if _own(_read_record(display), mine):
                    second_idle = idle_reason()
                    if second_idle:
                        # The per-display Xvfb log is removed at shutdown.
                        with contextlib.suppress(OSError):
                            with open(os.path.join(STATE_DIR, "keeper-stops.log"), "a", encoding="utf-8") as log:
                                log.write(f"{datetime.now(timezone.utc).isoformat()} keeper={os.getpid()} "
                                          f"display={display} xvfb={mine['pid']} idle shutdown, no recent claim, "
                                          f"listener verified. Checks: {first_idle} | {second_idle}\n")
                        stop_display(display, expected=mine)
                        return
            first_idle = None
        else:
            first_idle = idle_reason()
        time.sleep(CHECK_INTERVAL)


def rearm_keepers() -> list[str]:
    """Start a keeper for every managed display that has lost its own (the
    keeper was killed), and drop the records of displays that are gone (one
    started inside a sandbox dies with it, keeper and all). Returns the
    re-armed displays. Used by ``cleanup``."""
    if not _can_prune_shared_state():
        logger.warning("Cannot clean or rearm shared virtual displays from this PID namespace; left alone")
        return []

    from .desktop import display_running

    try:
        with open(os.path.join(STATE_DIR, ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            numbers = set()
            for name in os.listdir(STATE_DIR):
                number, _, kind = name.partition(".")
                if number.isascii() and number.isdecimal() and kind in {"json", "claim", "key", "log"}:
                    numbers.add(number)
            for number in numbers:
                display = f":{number}"
                record = _read_record(display)
                if not (record and _server_alive(record)) and not display_running(display):
                    _forget(display)
    except OSError:
        pass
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
