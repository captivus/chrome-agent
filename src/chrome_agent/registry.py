"""Instance registry for chrome-agent.

Manages named browser instances: auto-allocates ports, derives names
from directory basenames, stores name-to-port-to-PID mappings, supports
lookup by name, and detects/cleans up stale entries.

Registry data is stored under /tmp/chrome-agent/registry.json by default
(one folder per account: see state_dir.py).
All public functions accept an optional registry_path parameter for test
isolation.
"""

import contextlib
import errno
import fnmatch
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import processes
from . import state_dir
from .state_dir import STATE_DIR
from .utils import (
    GONE,
    IS_WINDOWS,
    on_another_network,
    process_is_ours,
    release_lock,
    runs_beside_us,
    take_lock,
    while_in_use,
)

logger = logging.getLogger(__name__)

REGISTRY_PATH = os.path.join(STATE_DIR, "registry.json")

# Characters that make an instance argument a glob pattern rather than a
# literal name. Instance names are derived from directory basenames, which
# never contain these, so the distinction is unambiguous.
GLOB_CHARS = "*?["
BASE_PORT = 9222
MAX_PORT = BASE_PORT + 100


@dataclass
class InstanceInfo:
    """Information about a registered browser instance."""
    name: str
    port: int
    pid: int
    browser_version: str
    user_data_dir: str = ""
    alive: bool = True
    pid_start: str | None = None
    # The agent session the browser belongs to (see owner.py), or None for
    # one that runs until stopped.
    owner: dict | None = None
    # The X display a headed browser was put on (recorded at launch; None for
    # headless, and for entries written before it was recorded).
    display: str | None = None
    # Launched with --quiet-page: nothing page-observable is done to it.
    quiet_page: bool = False
    # Set by a launch with --workspace (not stored): where the window went (workspace.py).
    placement: dict | None = None


class InstanceNotFoundError(Exception):
    """Named instance not found in the registry."""
    def __init__(self, name: str, available: list[str]):
        self.name = name
        self.available = available
        if available:
            avail_str = ", ".join(available)
            super().__init__(
                f"Instance '{name}' not found. Available: {avail_str}"
            )
        else:
            super().__init__(
                f"Instance '{name}' not found. No instances registered. "
                f"Launch one with: chrome-agent launch"
            )


class NoMatchingInstancesError(InstanceNotFoundError):
    """A glob pattern matched no registered instance.

    Subclasses InstanceNotFoundError so existing handlers keep working; only
    the message differs, naming the argument as a pattern rather than a name.
    """
    def __init__(self, pattern: str, available: list[str]):
        Exception.__init__(self)
        self.name = pattern
        self.available = available
        if available:
            avail_str = ", ".join(available)
            self.args = (
                f"Pattern '{pattern}' matched no instances. Available: {avail_str}",
            )
        else:
            self.args = (
                f"Pattern '{pattern}' matched no instances. No instances "
                f"registered. Launch one with: chrome-agent launch",
            )


class AmbiguousInstanceError(Exception):
    """A glob pattern matched several instances where one was required."""
    def __init__(self, pattern: str, matches: list[str]):
        self.pattern = pattern
        self.matches = matches
        match_str = ", ".join(matches)
        super().__init__(
            f"Pattern '{pattern}' matches {len(matches)} instances: {match_str}. "
            f"Narrow the pattern, or name one instance."
        )


def is_pattern(name: str) -> bool:
    """Whether an instance argument should be read as a glob rather than a name."""
    return any(char in name for char in GLOB_CHARS)


def resolve_instance_names(
    name_or_pattern: str,
    registry_path: str | None = None,
) -> list[str]:
    """Resolve an instance argument to the registered names it designates.

    A literal name resolves to itself (raising InstanceNotFoundError when it is
    not registered, exactly as lookup does). A glob pattern -- any argument
    containing *, ? or [ -- is matched case-sensitively against every
    registered name with fnmatch, and every match is returned, sorted.

    Note for interactive use: a shell expands an unquoted glob before
    chrome-agent ever sees it (zsh aborts the command outright when nothing in
    the working directory matches), so patterns must be quoted.
    """
    path = _resolve_path(registry_path)
    registry = _load_registry(path)

    if not is_pattern(name_or_pattern):
        if name_or_pattern not in registry:
            raise InstanceNotFoundError(
                name=name_or_pattern,
                available=list(registry.keys()),
            )
        return [name_or_pattern]

    matches = sorted(
        name for name in registry
        if fnmatch.fnmatchcase(name, name_or_pattern)
    )
    if not matches:
        raise NoMatchingInstancesError(
            pattern=name_or_pattern,
            available=list(registry.keys()),
        )
    return matches


def resolve_instance_name(
    name_or_pattern: str,
    registry_path: str | None = None,
) -> str:
    """Resolve an instance argument that must designate exactly one instance.

    Used by the commands that act on a single browser (attach, one-shot CDP,
    help). Raises AmbiguousInstanceError, listing the candidates, when a
    pattern matches more than one -- the same shape as the ambiguous-target
    error a bare one-shot gives across multiple instances.
    """
    matches = resolve_instance_names(
        name_or_pattern=name_or_pattern,
        registry_path=registry_path,
    )
    if len(matches) > 1:
        raise AmbiguousInstanceError(pattern=name_or_pattern, matches=matches)
    return matches[0]


def _resolve_path(registry_path: str | None) -> str:
    """Resolve registry path, using default if None."""
    return registry_path if registry_path is not None else REGISTRY_PATH


def _load_registry(registry_path: str) -> dict:
    """Load the registry from disk. Returns empty dict on missing or corrupt file."""
    if not os.path.exists(registry_path):
        return {}
    try:
        with while_in_use(lambda: open(registry_path)) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Corrupted registry at %s, resetting to empty: %s", registry_path, exc)
        return {}


def _save_registry(registry: dict, registry_path: str) -> None:
    """Save the registry atomically via temp-file-and-rename."""
    if not state_dir.may_change_state(registry_path):
        raise PermissionError("Cannot write the registry outside the visible chrome-agent state")
    os.makedirs(os.path.dirname(registry_path), exist_ok=True)
    # A temp file of its own: concurrent launches each save, and a shared
    # name let one rename the other's file away (FileNotFoundError).
    fd, tmp_path = tempfile.mkstemp(
        prefix=os.path.basename(registry_path) + ".", suffix=".tmp",
        dir=os.path.dirname(registry_path),
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(registry, f, indent=2)
        os.chmod(tmp_path, 0o664)
        while_in_use(lambda: os.replace(tmp_path, registry_path))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# Per-registry-path lock state in this process: [RLock, depth, fd]. The flock
# is taken by the outermost holder only, so a function holding the lock can
# call another that takes it (flock on a second descriptor would deadlock).
_registry_locks: dict[str, list] = {}
_registry_locks_guard = threading.Lock()


@contextlib.contextmanager
def _registry_lock(registry_path: str):
    """Hold the registry's lock (``<registry>.lock``) for a read-modify-write.

    Every change to the registry reads the whole file, edits it, and writes it
    back. Without a lock, two of those at once (concurrent launches, a launch
    and a supervisor retiring its browser) lost one writer's change: live
    browsers dropped out of the registry, where no owner check or ``status``
    could see them, and their names were handed out again. Re-entrant within
    a process. Degrades to no lock where flock is unavailable.
    """
    if not state_dir.may_change_state(registry_path, registry_path + ".lock"):
        raise PermissionError("Cannot lock the registry outside the visible chrome-agent state")
    with _registry_locks_guard:
        state = _registry_locks.setdefault(registry_path, [threading.RLock(), 0, None])
    with state[0]:
        if state[1] == 0:
            state[2] = _flock(registry_path + ".lock")
        state[1] += 1
        try:
            yield
        finally:
            state[1] -= 1
            if state[1] == 0 and state[2] is not None:
                release_lock(state[2])
                state[2] = None


def _flock(lock_path: str) -> int | None:
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o664)
    except OSError:
        return None
    if take_lock(fd):
        return fd
    os.close(fd)
    return None


@contextlib.contextmanager
def _editing_registry(registry_path: str):
    """Load the registry under its lock, yield it for editing, then save it."""
    with _registry_lock(registry_path):
        registry = _load_registry(registry_path)
        yield registry
        _save_registry(registry, registry_path)


def _listening_sockets() -> list[tuple[str, int, str]] | None:
    """Every TCP listener as (address in /proc's hex form, port, inode), or None without /proc/net."""
    found = []
    readable = False
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    fields = line.split()
                    if len(fields) >= 10 and fields[3] == "0A":  # 0A = LISTEN
                        addr, _, port = fields[1].partition(":")
                        found.append((addr, int(port, 16), fields[9]))
            readable = True
        except OSError:
            continue  # no IPv6, or no /proc at all
    return found if readable else None


_IPV4_LOCAL = ("0100007F", "00000000")  # 127.0.0.1, 0.0.0.0
_IPV6_LOCAL = ("00000000000000000000000001000000", "0" * 32,  # ::1, ::
               "0000000000000000FFFF00000100007F")  # ::ffff:127.0.0.1


def _port_is_listening(port: int) -> bool:
    """Whether anything listens on a port at localhost, found out without connecting.

    The port may be another browser's, and a connection to it is not harmless:
    whoever watches that browser (a login helper with a password in the page)
    must take any connection for a possible reader.
    """
    listeners = _listening_sockets()
    if listeners is not None:
        return any(lport == port and addr in _IPV4_LOCAL + _IPV6_LOCAL for addr, lport, _ in listeners)
    if IS_WINDOWS:  # it lists them; binding would also fail for a while after a browser has closed
        return _is_served(port)
    # No /proc (macOS): an address that is listened on cannot be bound. The
    # wildcards are tried too, as BSD lets 127.0.0.1 be bound beside a 0.0.0.0
    # listener. SO_REUSEADDR so that a port with only closed connections
    # (TIME_WAIT) is free.
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "0.0.0.0"),
                         (socket.AF_INET6, "::1"), (socket.AF_INET6, "::")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind((host, port))
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                return True
    return False


def _cdp_port_claimants(port: int) -> set[str]:
    """Profile dirs of every process claiming CDP ``port`` on its command line.

    Scans command lines for ``--remote-debugging-port=<port>``.
    Chrome always carries that flag together with ``--user-data-dir``, and
    browsers launched inside PID-namespaced sandboxes still appear here under
    their real host PIDs -- so this attributes a listening port to profile
    directories regardless of how the browser was launched.

    Returns the SET of ``--user-data-dir`` values ("" for a claimant without
    one, or of another account). A process on a network of its own, as in a
    container, is none. Multiple processes can claim the same port (observed in practice:
    two browsers launched with the same ``--remote-debugging-port``; only one
    won the bind) -- callers must ask "is OUR dir among the claimants", never
    "who is THE owner". An empty set means nothing attributable was found
    (the system would not say, or no claiming process).
    """
    needle = f"--remote-debugging-port={port}"
    claimants: set[str] = set()
    for entry in processes.list_pids():
        tokens = processes.tokens(entry)
        if needle not in tokens:
            continue
        elsewhere = on_another_network(entry)
        if elsewhere:
            continue
        if elsewhere is None:  # another account's: it may hold the port, but it is never our browser, whatever profile it names
            claimants.add("")
            continue
        for token in tokens:
            if token.startswith("--user-data-dir="):
                claimants.add(token.split("=", 1)[1])
                break
        else:
            claimants.add("")
    return claimants


def _listening_inodes(port: int) -> set[str]:
    """Socket inodes of the IPv4 loopback/any LISTEN sockets on ``port``.

    chrome-agent reaches a browser at 127.0.0.1 (see ``local.py``), so only
    the IPv4 listener matters: a browser that lost the bind for 127.0.0.1
    falls back to [::1] and is unreachable here.
    """
    return {inode for addr, lport, inode in _listening_sockets() or () if lport == port and addr in _IPV4_LOCAL}


def _is_served(port: int) -> bool:
    """Whether anything answers at 127.0.0.1 on ``port``, by what the system lists: nothing is opened or bound."""
    return bool(_listening_inodes(port) if processes.HAVE_PROC else processes.listening_pids(port))


def port_listener_is_foreign(port: int) -> bool:
    """Whether every listener on ``port`` belongs to another account.

    ``/proc/net/tcp`` names each socket's owner to everybody, while another
    account's open files are hidden, so ``port_listener_profile`` cannot tell
    whose browser that is. Accounts do not share a launch lock, so two of them
    can pick the same port. False when it cannot be told.
    """
    owners: set[int] = set()
    try:
        with open("/proc/net/tcp") as f:
            next(f, None)
            for line in f:
                fields = line.split()
                if len(fields) < 10 or fields[3] != "0A":  # 0A = LISTEN
                    continue
                addr, _, lport = fields[1].partition(":")
                if lport == f"{port:04X}" and addr in ("0100007F", "00000000"):
                    owners.add(int(fields[7]))
    except (OSError, ValueError):
        return False
    return bool(owners) and hasattr(os, "getuid") and os.getuid() not in owners


def port_listener_profile(port: int) -> str | None:
    """The ``--user-data-dir`` of the browser serving CDP on ``port``.

    Finds the process that holds the listening socket (not merely one that
    names the port on its command line: two browsers given the same port
    both claim it, and only one serves it). Returns None when this cannot
    be told (no listener, or the holder is not readable) -- callers
    treat None as "unknown", never as "someone else's".
    """
    needle = f"--remote-debugging-port={port}"
    profiles: dict[str, str] = {}

    def names_the_port(pid: str) -> bool:
        tokens = processes.tokens(pid)
        if needle not in tokens or any(t.startswith("--type=") for t in tokens):
            return False
        profiles[pid] = next((t.split("=", 1)[1] for t in tokens if t.startswith("--user-data-dir=")), "")
        return True

    for pid in _port_holders(port, names_the_port):
        return profiles[pid]
    return None


def _names_profile(pid: int | str, user_data_dir: str) -> bool:
    """Whether a process was started on this profile.

    A command that only mentions the profile somewhere in its text (a shell, a
    search) was not: the flag must be an argument of its own, or stand in the
    single string that Chrome makes of its command line.
    """
    flag = f"--user-data-dir={user_data_dir}"
    args = [arg.decode(errors="replace") for arg in processes.argv_bytes(pid)]
    return flag in args if len(args) != 1 else f" {flag} " in f"{args[0]} "


def _port_holders(port: int, only=lambda pid: True) -> list[str]:
    """The processes that hold the listening socket of ``port``, whatever their command lines say; [] if it cannot be told.

    ``only`` picks the processes to look at (looking through the open files of every one takes a while)."""
    if not processes.HAVE_PROC:
        return [pid for pid in processes.listening_pids(port) if only(pid)]
    targets = {f"socket:[{i}]" for i in _listening_inodes(port)}
    found = []
    for entry in os.listdir("/proc") if targets else ():
        if not entry.isdigit() or not only(entry):
            continue
        try:
            for fd in os.listdir(f"/proc/{entry}/fd"):
                try:
                    if os.readlink(f"/proc/{entry}/fd/{fd}") in targets:
                        found.append(entry)
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return found


def _port_serves(port: int, user_data_dir: str) -> bool:
    """Whether it is OUR browser that answers on ``port``, as far as can be told.

    Only the process that holds the listening socket counts: another browser
    may name the same port, or serve it without naming it. Where the holder
    cannot be read, a second claimant leaves it open, and then the port is not
    taken for ours. No evidence at all counts as ours.
    """
    holders = _port_holders(port)
    if holders:
        return any(_names_profile(pid, user_data_dir) for pid in holders)
    if port_listener_is_foreign(port):
        return False
    return _cdp_port_claimants(port=port) <= {user_data_dir}


def _profile_in_use(user_data_dir: str) -> int | None:
    """A process beside us that was started on this profile, or None.

    The recorded PID may be that of a wrapper that ended long ago.
    """
    if not user_data_dir:
        return None
    for entry in processes.list_pids():
        if _names_profile(entry, user_data_dir) and runs_beside_us(entry):
            return int(entry)
    return None


def _instance_is_alive(
    pid: int,
    port: int,
    pid_start: str | None = None,
    user_data_dir: str = "",
    *,
    probe_port: bool = True,
) -> bool:
    """Whether a registered instance is still usable.

    Liveness ladder, strongest evidence first:

    1. **PID identity** -- the recorded PID is a live process of ours
       (signalable, and matching the recorded start-time token when one
       exists). PermissionError means *not ours*: chrome-agent launches
       Chrome as the invoking user, and a PID recorded from inside a
       PID-namespaced sandbox (e.g. an agent CLI's bwrap) aliases to an
       unrelated host process -- often a root kernel thread -- that a bare
       existence check misreads as our live browser forever.
    2. **Port dead** -- nothing listening means nothing drivable: dead, unless
       a process still runs on the profile, which must then not be deleted.
    3. **Port attribution** -- a bare listener is not proof: the recorded
       port can since have been claimed by a *different* instance's browser
       (observed in practice) or an unrelated service. Attribute the
       listener via ``_cdp_port_claimants``; alive only if *this* entry's
       profile dir is among the claimants, or still in use otherwise. This also keeps the snap/wrapper
       fork case alive (recorded PID exits immediately, real browser claims
       the port with our profile).
    4. **Unattributable listener** -- no evidence either way:
       treat as alive (conservative; never destroy on ambiguity).
    """
    if process_is_ours(pid=pid, expected_start=pid_start):
        return True
    listening = _port_is_listening(port) if probe_port else _is_served(port)
    if not listening:
        return _profile_in_use(user_data_dir) is not None
    claimants = _cdp_port_claimants(port=port)
    if not claimants:
        return True
    return bool(user_data_dir) and (user_data_dir in claimants or _profile_in_use(user_data_dir) is not None)


def _derive_base_name(working_dir: str) -> str:
    """Derive a cleaned base name from a directory path.

    Lowercases, replaces spaces with hyphens, strips non-alphanumeric
    characters (keeping hyphens and dots), collapses multiple hyphens,
    and strips leading/trailing hyphens and dots.
    Falls back to "chrome" for empty/unusable names.
    """
    basename = os.path.basename(working_dir)
    cleaned = basename.lower()
    cleaned = cleaned.replace(" ", "-")
    cleaned = re.sub(r"[^a-z0-9.\-]", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned.strip("-.")
    if not cleaned:
        cleaned = "chrome"
    return cleaned


def _derive_unique_name(base_name: str, registry: dict) -> str:
    """Find the next available suffixed name (base-01, base-02, etc.)."""
    suffix = 1
    while True:
        candidate = f"{base_name}-{suffix:02d}"
        if candidate not in registry:
            return candidate
        suffix += 1


def port_is_taken(port: int) -> bool:
    """Whether anything listens on ``port``, also where this account may not connect.

    A firewall that keeps accounts apart refuses the connection, which looks
    like a free port. ``/proc/net/tcp`` lists every account's listeners.
    """
    return _port_is_listening(port) or _is_served(port) or (IS_WINDOWS and _is_reserved(port))


def _is_reserved(port: int) -> bool:
    """Whether Windows keeps ``port`` for itself (Hyper-V and WSL set ranges aside): nobody listens, and nobody may."""
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def allocate_port(registry: dict, reserved: set[int] | None = None) -> int:
    """Find the next available port in this account's range (see state_dir.py).

    Skips ports used by live registry entries, ports with active listeners,
    and ``reserved`` ports (those a saved session will be restored onto).
    Raises RuntimeError if no ports available in range.
    """
    from .state_dir import port_range
    used_ports = set(reserved or ())
    for entry in registry.values():
        # Identity check, not bare existence: a ghost entry whose namespace-local
        # PID aliases to a foreign host process must not reserve a port forever.
        # (Live browsers whose recorded PID died -- wrapper forks -- still hold
        # their port via the active-listener check below.)
        if process_is_ours(pid=entry["pid"], expected_start=entry.get("pid_start")):
            used_ports.add(entry["port"])

    first, last = port_range() or (BASE_PORT, MAX_PORT - 1)
    for port in range(first, last + 1):
        if port not in used_ports and not port_is_taken(port):
            return port

    raise RuntimeError(f"No available ports in range {first}-{last}")


def register(
    working_dir: str,
    pid: int,
    browser_version: str,
    user_data_dir: str,
    port_override: int | None = None,
    registry_path: str | None = None,
    pid_start: str | None = None,
    name_override: str | None = None,
    launch: dict | None = None,
    owner: dict | None = None,
    display: str | None = None,
    quiet_page: bool = False,
) -> InstanceInfo:
    """Register a new browser instance in the registry.

    Derives the instance name from working_dir basename, unless
    ``name_override`` gives it (a restored session keeps its original name).
    Auto-allocates a port unless port_override is specified. ``launch``
    records how the browser was started, so a saved session can be relaunched
    the same way. ``owner`` records the agent session it belongs to.
    """
    path = _resolve_path(registry_path)
    with _editing_registry(path) as registry:
        return _register_into(
            registry, working_dir=working_dir, pid=pid, browser_version=browser_version,
            user_data_dir=user_data_dir, port_override=port_override, pid_start=pid_start,
            name_override=name_override, launch=launch, owner=owner,
            display=display, quiet_page=quiet_page,
        )


def _register_into(
    registry: dict, *, working_dir: str, pid: int, browser_version: str,
    user_data_dir: str, port_override: int | None, pid_start: str | None,
    name_override: str | None, launch: dict | None, owner: dict | None,
    display: str | None = None, quiet_page: bool = False,
) -> InstanceInfo:
    if port_override is not None:
        port = port_override
    else:
        port = allocate_port(registry)

    if name_override is not None:
        instance_name = name_override
    else:
        base_name = _derive_base_name(working_dir)
        instance_name = _derive_unique_name(base_name, registry)

    registry[instance_name] = {
        "port": port,
        "pid": pid,
        "browser_version": browser_version,
        "user_data_dir": user_data_dir,
        "launched": datetime.now(timezone.utc).isoformat(),
        "pid_start": pid_start,
        "working_dir": working_dir,
    }
    if launch is not None:
        registry[instance_name]["launch"] = launch
    if owner is not None:
        registry[instance_name]["owner"] = owner
    if display:
        registry[instance_name]["display"] = display
    if quiet_page:
        registry[instance_name]["quiet_page"] = True

    logger.info("Registered instance %s on port %d (pid %d)", instance_name, port, pid)

    return InstanceInfo(
        name=instance_name,
        port=port,
        pid=pid,
        browser_version=browser_version,
        user_data_dir=user_data_dir,
        pid_start=pid_start,
        owner=owner,
        display=display,
        quiet_page=quiet_page,
    )


def lookup(
    instance_name: str,
    registry_path: str | None = None,
) -> InstanceInfo:
    """Look up a registered instance by name.

    Raises InstanceNotFoundError if the name is not in the registry.
    Checks PID liveness and sets alive accordingly.
    """
    path = _resolve_path(registry_path)
    registry = _load_registry(path)

    if instance_name not in registry:
        raise InstanceNotFoundError(
            name=instance_name,
            available=list(registry.keys()),
        )

    entry = registry[instance_name]
    alive = _instance_is_alive(
        entry["pid"],
        entry["port"],
        pid_start=entry.get("pid_start"),
        user_data_dir=entry.get("user_data_dir", ""),
    )

    return InstanceInfo(
        name=instance_name,
        port=entry["port"],
        pid=entry["pid"],
        browser_version=entry.get("browser_version", ""),
        user_data_dir=entry.get("user_data_dir", ""),
        alive=alive,
        pid_start=entry.get("pid_start"),
        owner=entry.get("owner"),
        display=entry.get("display"),
        quiet_page=bool(entry.get("quiet_page")),
    )


def enumerate_instances(
    registry_path: str | None = None,
    *,
    probe_ports: bool = True,
) -> list[InstanceInfo]:
    """List registered instances with liveness, optionally without opening sockets."""
    path = _resolve_path(registry_path)
    registry = _load_registry(path)

    results = []
    for name, entry in registry.items():
        alive = _instance_is_alive(
            entry["pid"],
            entry["port"],
            pid_start=entry.get("pid_start"),
            user_data_dir=entry.get("user_data_dir", ""),
            probe_port=probe_ports,
        )
        results.append(InstanceInfo(
            name=name,
            port=entry["port"],
            pid=entry["pid"],
            browser_version=entry.get("browser_version", ""),
            user_data_dir=entry.get("user_data_dir", ""),
            alive=alive,
            pid_start=entry.get("pid_start"),
            owner=entry.get("owner"),
            display=entry.get("display"),
            quiet_page=bool(entry.get("quiet_page")),
        ))
    return results


def instance_is_alive(info: InstanceInfo) -> bool:
    """Whether the browser behind a resolved instance is still usable and ours.

    Public wrapper over the ``_instance_is_alive`` liveness ladder for callers
    that hold an ``InstanceInfo`` captured earlier (e.g. an attach observer
    re-checking its own instance on a timer). A browser's pid/port/profile do
    not change for its lifetime, so the fields captured at startup stay valid.
    """
    return _instance_is_alive(
        info.pid,
        info.port,
        pid_start=info.pid_start,
        user_data_dir=info.user_data_dir,
    )


def set_owner(
    instance_name: str,
    owner: dict | None,
    registry_path: str | None = None,
) -> dict | None:
    """Set (or, with None, clear) an instance's owner. Returns the previous one.

    Clearing it is ``chrome-agent keep``: the browser then runs until it is
    stopped. The supervisor re-reads the owner from the registry on every
    check, so the change takes effect at once.
    """
    path = _resolve_path(registry_path)
    with _registry_lock(path):
        registry = _load_registry(path)
        if instance_name not in registry:
            raise InstanceNotFoundError(name=instance_name, available=list(registry.keys()))
        previous = registry[instance_name].pop("owner", None)
        if owner is not None:
            registry[instance_name]["owner"] = owner
        _save_registry(registry, path)
    return previous


def registration_status(
    instance_name: str,
    registry_path: str | None = None,
) -> str:
    """Whether an instance name is still registered -- a three-way verdict.

    Distinguishes a genuine deregister from a transient/corrupt registry read,
    which matters for any consumer that exits when its instance is retired: a
    corrupt file must not be misread as "everyone is gone".

    Returns:
      "present"  -- the name is a key in a readable, parseable registry.
      "retired"  -- the registry parsed to a NON-EMPTY dict and the name is
                    absent. The other entries prove the file is healthy, so the
                    absence is a real deregister, not a torn/empty read.
      "unknown"  -- the registry is missing, empty ({}), or unparseable.
                    Absence here is ambiguous and must NOT be read as retired.

    Reads and parses the file directly rather than via ``_load_registry``,
    which collapses a corrupt file to {} and would erase the corrupt-vs-empty
    distinction this function exists to preserve.
    """
    path = _resolve_path(registry_path)
    if not os.path.exists(path):
        return "unknown"
    try:
        with open(path) as f:
            registry = json.load(f)
    except (json.JSONDecodeError, OSError):
        return "unknown"
    if not isinstance(registry, dict) or not registry:
        return "unknown"
    return "present" if instance_name in registry else "retired"


# How long a browser may take to close, first after being asked over CDP, then
# after SIGTERM (which Chrome also answers by closing in order).
_CLOSE_SECONDS = 10.0
_TERM_SECONDS = 5.0
_ANSWER_SECONDS = 5.0  # for its answer to Browser.close


class StillRunningError(RuntimeError):
    """The browser did not close. Its entry and its profile are kept."""

    def __init__(self, name: str, pid: int) -> None:
        super().__init__(
            f"{name} did not close: process {pid} still runs. It stays listed, and its profile with "
            f"any sign-in in it is kept. Try stop again, or end process {pid} first"
        )


def _running_pid(pid: int, pid_start: str | None, user_data_dir: str) -> int | None:
    """The process our browser still runs as: the recorded one, or another on its profile. None when it is gone.

    A recorded PID that was never ours (a foreign alias) does not count, nor
    does one that has ended but was not collected by its parent yet.
    """
    if process_is_ours(pid=pid, expected_start=pid_start) and not processes.has_ended(pid):
        return pid
    return _profile_in_use(user_data_dir)


def _gone_within(pid: int, pid_start: str | None, user_data_dir: str, seconds: float) -> bool:
    """Whether our browser is gone, looking for up to ``seconds``."""
    import time

    deadline = time.monotonic() + seconds
    while _running_pid(pid, pid_start, user_data_dir) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _terminate(info: InstanceInfo, seconds: float) -> None:
    """SIGTERM the recorded process, verified right before, and wait until the browser is gone.

    Only the recorded process is ever signalled. Raises StillRunningError if
    the browser, or another process on its profile, still runs afterwards.
    """
    if process_is_ours(pid=info.pid, expected_start=info.pid_start):
        try:
            os.kill(info.pid, 15)
        except GONE:
            pass
    if not _gone_within(info.pid, info.pid_start, info.user_data_dir, seconds):
        raise StillRunningError(
            info.name, _running_pid(info.pid, info.pid_start, info.user_data_dir) or info.pid)


def stop(
    instance_name: str,
    target_id: str | None = None,
    registry_path: str | None = None,
) -> str:
    """Stop a browser instance or close a specific tab.

    Without target_id: sends Browser.close to shut down the entire browser,
    waits for the process to exit, removes the registry entry and session dir.
    A browser that does not close keeps both: its profile may hold a sign-in.

    With target_id: sends Target.closeTarget for that specific tab. The
    browser and other tabs remain alive.

    Returns a status message describing what was done.
    Raises InstanceNotFoundError if the instance name is not in the registry,
    StillRunningError if the browser does not close.
    """
    import asyncio

    path = _resolve_path(registry_path)
    if not state_dir.may_change_state(path):
        return f"{instance_name} is outside the visible chrome-agent state; left alone"
    entry = _load_registry(path).get(instance_name)
    if entry is not None and not state_dir.may_change_state(entry.get("user_data_dir") or path):
        return f"{instance_name} is outside the visible chrome-agent state; left alone"
    info = lookup(instance_name=instance_name, registry_path=registry_path)
    if not state_dir.may_change_state(info.user_data_dir or path):
        return f"{instance_name} is outside the visible chrome-agent state; left alone"

    if not info.alive:
        # Already dead -- just clean up the registry entry
        _forget(info, path)
        logger.info("Instance %s was already dead, cleaned up", instance_name)
        return f"{instance_name} was already dead, cleaned up"

    if target_id is not None:
        # Close a specific tab via Target.closeTarget
        async def _close_target():
            from .cdp_client import CDPClient, get_ws_url
            browser_ws = get_ws_url(port=info.port, target_type="browser")
            async with CDPClient(ws_url=browser_ws) as cdp:
                result = await cdp.send(
                    method="Target.closeTarget",
                    params={"targetId": target_id},
                )
                return result.get("success", False)

        success = asyncio.run(_close_target())
        if success:
            logger.info("Closed target %s in instance %s", target_id[:8], instance_name)
            return f"Closed tab {target_id[:8]} in {instance_name}"
        else:
            return f"Failed to close tab {target_id[:8]} in {instance_name}"

    # The entry reads alive, but before firing Browser.close at the recorded
    # port, make sure the LISTENER is our browser. Two observed hazards: a
    # ghost entry whose recorded port was since claimed by a different
    # instance's browser, and a live-but-CDP-less browser that lost the bind
    # race for its port (two launches given the same --remote-debugging-port).
    # In both, Browser.close at the port would kill the WRONG browser.
    if not _port_serves(info.port, info.user_data_dir):
        if process_is_ours(pid=info.pid, expected_start=info.pid_start):
            # Our browser process is alive but does not own its recorded port:
            # terminate it directly by (verified) PID instead of via CDP.
            _terminate(info, _TERM_SECONDS)
            outcome = (
                f"Stopped {instance_name} (terminated by PID; port {info.port} "
                f"was serving a different browser)"
            )
        else:
            in_use = _profile_in_use(info.user_data_dir)
            if in_use is not None:  # started through a wrapper: which process to end is not known for certain
                raise StillRunningError(instance_name, in_use)
            outcome = (
                f"{instance_name} was stale (port {info.port} serves a different "
                f"browser), cleaned up without touching it"
            )
        _forget(info, path)
        logger.info("%s", outcome)
        return outcome

    # Close the entire browser via Browser.close
    async def _close_browser():
        from .cdp_client import CDPClient, get_ws_url
        browser_ws = get_ws_url(port=info.port, target_type="browser")
        async with CDPClient(ws_url=browser_ws) as cdp:
            await cdp.send(method="Browser.close")

    async def _ask_to_close():
        await asyncio.wait_for(_close_browser(), _ANSWER_SECONDS)

    # Only a browser that is gone loses its profile. One that does not close when
    # asked is terminated in order, and if it still runs, everything stays.
    closed, patience = False, _TERM_SECONDS
    try:
        asyncio.run(_ask_to_close())
        closed = _gone_within(info.pid, info.pid_start, info.user_data_dir, _CLOSE_SECONDS)
    except Exception as exc:
        logger.warning("Browser.close failed for %s: %s", instance_name, exc or type(exc).__name__)
        patience = _CLOSE_SECONDS  # it may be closing already: some end before they answer
    if not closed:
        _terminate(info, patience)

    # Clean up registry entry and session directory
    _forget(info, path)

    logger.info("Stopped instance %s", instance_name)
    return f"Stopped {instance_name}"


def _same_browser(entry: dict | None, known: dict) -> bool:
    """Whether a registry entry is still that of the browser we knew. Names are reused, also while we wait."""
    return entry is not None and all((entry.get(k) or "") == (known.get(k) or "") for k in ("pid", "pid_start", "user_data_dir"))


def _forget(info: InstanceInfo, path: str) -> None:
    """Drop this browser's entry (under the lock) and delete its session directory.

    When the name is gone or belongs to a newer browser, nothing is touched:
    whoever freed the name has removed the profile.
    """
    if not state_dir.may_change_state(path, info.user_data_dir or path):
        return
    with _editing_registry(path) as registry:
        if not _same_browser(registry.get(info.name), vars(info)):
            return
        del registry[info.name]
    if info.user_data_dir:
        _remove_session_dir(info.user_data_dir)


def _remove_session_dir(session_dir: str) -> None:
    """Remove a session directory, retrying while Chrome releases its files.

    Called right after a browser closes, where helper processes can briefly
    outlive the listening socket and still hold profile files -- a single
    ``rmtree(ignore_errors=True)`` would then leave the tree behind. Retry for
    a few seconds until the directory is actually gone.
    """
    import time
    if not state_dir.may_change_state(session_dir):
        return
    for _ in range(20):
        if not os.path.exists(session_dir):
            return
        shutil.rmtree(session_dir, ignore_errors=True)
        if not os.path.exists(session_dir):
            return
        time.sleep(0.3)
    # If Chrome is still releasing files after the retry window, leave the
    # orphan -- the launch-time sweep (cleanup_sessions) reclaims it later.


def deregister(
    instance_name: str,
    registry_path: str | None = None,
) -> bool:
    """Remove an instance from the registry and delete its session directory.

    Unlike stop(), this does NOT contact the browser -- it is used by the
    per-instance supervisor after the browser has already closed. Idempotent:
    a no-op if the instance is not (or no longer) registered, so it is safe to
    race with stop() / cleanup(). A browser whose port is closed but whose process
    still runs is left alone: its entry and its profile stay, for stop().

    Returns True if an entry was removed.
    """
    path = _resolve_path(registry_path)
    known = _load_registry(path).get(instance_name)
    if known is None or not state_dir.may_change_state(path, known.get("user_data_dir") or path):
        return False
    if not _gone_within(known.get("pid") or 0, known.get("pid_start"), known.get("user_data_dir", ""), _CLOSE_SECONDS):
        logger.warning("%s closed its port but still runs; its profile is kept", instance_name)
        return False
    with _registry_lock(path):
        registry = _load_registry(path)
        entry = registry.get(instance_name)
        if not _same_browser(entry, known):
            return False
        del registry[instance_name]
        _save_registry(registry, path)
    session_dir = entry.get("user_data_dir")
    if session_dir:
        _remove_session_dir(session_dir)
    logger.info("Deregistered instance %s (browser closed)", instance_name)
    return True


def cleanup(
    registry_path: str | None = None,
) -> list[str]:
    """Remove stale registry entries and their session directories.

    Returns the list of removed instance names.
    """
    path = _resolve_path(registry_path)
    if not state_dir.may_change_state(path):
        return []
    removed = []
    with _editing_registry(path) as registry:
        for name, entry in list(registry.items()):
            if not state_dir.may_change_state(entry.get("user_data_dir") or path):
                continue
            if not _instance_is_alive(
                entry["pid"],
                entry["port"],
                pid_start=entry.get("pid_start"),
                user_data_dir=entry.get("user_data_dir", ""),
            ):
                del registry[name]
                removed.append(name)
                session_dir = entry.get("user_data_dir")
                if session_dir and os.path.exists(session_dir):
                    shutil.rmtree(session_dir, ignore_errors=True)
                logger.info("Cleaned up stale instance %s", name)
    return removed
