"""Where chrome-agent keeps its state, one folder per account.

The state (registry, locks, session profiles) was always ``/tmp/chrome-agent``.
The first account to use that folder owns it, and no other account can write
there, so a second account on the machine could not launch a browser at all.
Now an account keeps using ``/tmp/chrome-agent`` when it is its own (or nobody
has it yet), and otherwise gets ``~/.local/state/chrome-agent``, private to it
(in its home, because anyone could create a guessable name in ``/tmp`` first).
``CHROME_AGENT_DIR`` overrides both. On Windows it is always the folder in the home:
``/tmp`` means another folder on every drive there, and the system's temporary
folder is another one for a program that sets ``TMP`` for its commands.

An account can also have browser ports of its own: ``~/.config/chrome-agent/ports``
with one line such as ``9500-9599``. A file, because a login, cron and a service
all find it, where an environment variable would have to be set in each.
"""

import os
import socket
import stat
import sys
import tempfile
from pathlib import Path


def _mine(path: str) -> bool:
    """A real directory (not a link) that belongs to this account."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def account_dir(shared: str, env: str) -> str:
    """This account's folder for state that is kept at ``shared`` by default.

    An own folder that already exists wins over ``shared``: if the other
    account's folder goes away while a browser is registered here, the answer
    must not change under that browser. Never raises: a folder that cannot be
    made fails where it is first written.
    """
    chosen = os.environ.get(env)
    if chosen:
        return os.path.abspath(chosen)   # no trailing slash: callers compare with it as a prefix
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    own = os.path.join(base, os.path.basename(shared))
    if not hasattr(os, "getuid"):  # Windows
        return own
    if _mine(own):
        return own
    try:
        os.mkdir(shared)   # taken now: of two accounts starting at once only one gets it
    except OSError:
        pass
    if _mine(shared) or any(c.isspace() for c in own):
        return shared      # profiles are read back from command lines, so no path may hold a space
    try:
        os.makedirs(base, exist_ok=True)
        os.mkdir(own, 0o700)
    except OSError:
        pass
    return own


def _host_visible() -> bool:
    if sys.platform != "linux":
        return True
    try:
        if os.readlink("/proc/self/ns/pid") != "pid:[4026531836]":
            return False
        with socket.socket() as server, socket.socket() as client:
            server.bind(("127.0.0.1", 0))
            server.listen()
            inode = str(os.fstat(server.fileno()).st_ino)
            # The listener must appear in the initial PID namespace's init
            # process's network table. A working private loopback isn't enough.
            with open("/proc/1/net/tcp") as table:
                if not any(len(fields) > 9 and fields[3] == "0A" and fields[9] == inode
                           for fields in map(str.split, table)):
                    return False
            client.settimeout(1)
            client.connect(server.getsockname())
        with tempfile.TemporaryDirectory(prefix="ca-view-", dir="/tmp") as probe:
            with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
                server.bind(os.path.join(probe, "socket"))
                server.listen()
                client.settimeout(1)
                client.connect(server.getsockname())
    except OSError:
        return False
    return True


def private_state_root() -> Path:
    """A namespace's own state, independent of the caller's environment."""
    namespaces = [os.stat(f"/proc/self/ns/{kind}").st_ino for kind in ("pid", "net", "mnt")]
    return Path("/tmp") / ("chrome-agent-private-" + "-".join(map(str, (os.getuid(), *namespaces))))


def may_change_state(*paths: str | os.PathLike) -> bool:
    """Allow shared writes only with a host view; otherwise only our private state."""
    if _host_visible():
        return True
    if not paths:
        return False
    try:
        root = private_state_root()
        info = root.lstat()
        return (
            stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700
            and all(Path(path).resolve().is_relative_to(root) for path in paths)
        )
    except (OSError, RuntimeError):
        return False


def scoped_state_dir(shared: str, env: str) -> str:
    if chosen := os.environ.get(env):
        return os.path.abspath(chosen)  # Explicit shared paths are still readable.
    if may_change_state():
        return account_dir(shared, env)
    # No mutation of the shared state to set up a restricted caller's scope.
    root = private_state_root()
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / os.path.basename(shared)
    if not may_change_state(path):
        raise PermissionError(f"Cannot use private chrome-agent state at {root}")
    return str(path)


STATE_DIR = scoped_state_dir("/tmp/chrome-agent", "CHROME_AGENT_DIR")


def port_range() -> tuple[int, int] | None:
    """First and last port for this account's browsers, or None when none is set.

    A setting that cannot be read raises: falling back to the usual ports could
    put a browser where only another account may connect.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "chrome-agent", "ports")
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Cannot read this account's browser ports: {exc}") from exc
    first, _, last = text.strip().partition("-")
    try:
        ports = int(first), int(last)
    except ValueError:
        ports = 0, 0
    if not 1024 <= ports[0] <= ports[1] <= 65535:
        raise RuntimeError(f"{path} must hold one range of ports such as 9500-9599, not {text.strip()[:60]!r}")
    return ports


def port_is_ours(port: int) -> bool:
    """Whether this account may use ``port`` for a browser: always, when it has no range."""
    ports = port_range()
    return ports is None or ports[0] <= port <= ports[1]
