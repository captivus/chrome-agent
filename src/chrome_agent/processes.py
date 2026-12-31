"""What the system tells about its processes: which run, their command lines, and which one serves a port.

Linux answers through ``/proc``; macOS through ``ps``, ``sysctl`` and ``lsof``; Windows through its own
calls. Everything here answers "nothing found" ([] or None) where the system will not say.
"""

import asyncio
import os
import subprocess
import sys

from .utils import HAVE_PROC, IS_WINDOWS

if IS_WINDOWS:
    from . import windows


def list_pids() -> list[str]:
    """Every visible PID, as strings."""
    if HAVE_PROC:
        return [e for e in os.listdir("/proc") if e.isdigit()]
    if IS_WINDOWS:
        return [str(pid) for pid in windows.pids()]
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid="], capture_output=True, text=True, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in out.splitlines() if line.strip().isdigit()]


def _darwin_procargs(pid: int | str) -> tuple[list[bytes], list[bytes]]:
    """(argv, environ) of a process via sysctl KERN_PROCARGS2 (macOS)."""
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    CTL_KERN, KERN_ARGMAX, KERN_PROCARGS2 = 1, 8, 49
    argmax = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(argmax))
    mib = (ctypes.c_int * 2)(CTL_KERN, KERN_ARGMAX)
    if libc.sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
        return [], []
    buf = ctypes.create_string_buffer(argmax.value)
    size = ctypes.c_size_t(argmax.value)
    mib3 = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, int(pid))
    if libc.sysctl(mib3, 3, buf, ctypes.byref(size), None, 0) != 0:
        return [], []
    return _parse_procargs2(buf.raw[: size.value])


def _parse_procargs2(raw: bytes) -> tuple[list[bytes], list[bytes]]:
    """Split a KERN_PROCARGS2 buffer: int argc, exec path, NUL padding,
    argv[argc], then the environment."""
    if len(raw) < 4:
        return [], []
    argc = int.from_bytes(raw[:4], sys.byteorder)
    rest = raw[4:]
    # Skip the exec path and the NUL padding after it.
    end = rest.find(b"\0")
    if end < 0:
        return [], []
    pos = end
    while pos < len(rest) and rest[pos] == 0:
        pos += 1
    parts = rest[pos:].split(b"\0")
    argv = parts[:argc]
    environ = [e for e in parts[argc:] if e and b"=" in e]
    return argv, environ


def argv_bytes(pid: int | str) -> list[bytes]:
    """The arguments of a process, without empty ones."""
    if HAVE_PROC:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            return []
        return [part for part in raw.split(b"\0") if part]
    if IS_WINDOWS:
        return [arg.encode() for arg in windows.command_line(int(pid)) if arg]
    try:
        return [a for a in _darwin_procargs(pid)[0] if a]
    except (OSError, ValueError):
        return []


def environ(pid: int | str) -> list[bytes]:
    """The environment a process was started with, as NAME=value."""
    if HAVE_PROC:
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                return f.read().split(b"\0")
        except OSError:
            return []
    if IS_WINDOWS:
        return []
    try:
        return _darwin_procargs(pid)[1]
    except (OSError, ValueError):
        return []


def fd_path(pid: int | str, fd: str) -> str | None:
    """The file behind a descriptor of a process (macOS)."""
    if IS_WINDOWS:
        return None
    try:
        out = subprocess.run(
            ["lsof", "-a", "-w", "-p", str(pid), "-d", fd, "-Fn"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    return None


def cwd(pid: int | str) -> str | None:
    if HAVE_PROC:
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None
    return fd_path(pid, "cwd")


def ppid(pid: int | str) -> str | None:
    if HAVE_PROC:
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[1]
        except (OSError, IndexError):
            return None
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def tokens(pid: int | str) -> list[str]:
    """The arguments of a process, for looking up a Chrome switch among them.

    On Linux Chrome rewrites its arguments into one string joined by spaces, so they are split
    on whitespace there (a path with a space in it is cut short, and then matches nothing). The
    other systems keep the arguments apart, and a Windows account name may well hold a space.
    """
    args = [part.decode(errors="replace") for part in argv_bytes(pid)]
    return " ".join(args).split() if HAVE_PROC else args


def listening_pids(port: int) -> list[str]:
    """The processes listening on ``port`` at 127.0.0.1 or every IPv4 address. Not for Linux (registry.py reads /proc/net)."""
    if IS_WINDOWS:
        return [str(pid) for pid, lport in windows.tcp_listeners() if lport == port]
    # By full path too: /usr/sbin is not on every PATH.
    for lsof in ("lsof", "/usr/sbin/lsof"):
        try:
            out = subprocess.run(
                [lsof, "-nP", "-w", "-a", f"-i4TCP:{port}", "-sTCP:LISTEN", "-Fpn"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError):
            return []
        found, pid = [], None
        for line in out.splitlines():
            if line.startswith("p"):
                pid = line[1:]
            elif line in (f"n127.0.0.1:{port}", f"n*:{port}") and pid and pid not in found:
                found.append(pid)
        return found
    return []


def has_ended(pid: int | str) -> bool:
    """Whether a process has ended and only waits for its parent to collect it."""
    if IS_WINDOWS:
        return False  # process_is_running already says so
    if HAVE_PROC:
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rpartition(")")[2].split()[0] in ("Z", "X")
        except (OSError, IndexError):
            return False
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().startswith("Z")


def own_session() -> dict:
    """``Popen`` arguments for a process that outlives the command, and the terminal, that started it."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def connect_stdin() -> asyncio.StreamReader:
    """This process's input, to be read on the event loop."""
    reader = asyncio.StreamReader()
    if IS_WINDOWS:
        windows.feed_stdin(reader)
    else:
        await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader
