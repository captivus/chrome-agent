"""What chrome-agent asks Windows about processes and ports. Imported on Windows only."""

import asyncio
import ctypes
import msvcrt
import os
import stat
import threading
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_iphlpapi = ctypes.WinDLL("iphlpapi")
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = (wintypes.HANDLE,)
_k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
_k32.K32EnumProcesses.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_k32.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_k32.GetCommandLineW.argtypes = ()
_k32.GetCommandLineW.restype = wintypes.LPCWSTR
_k32.LocalFree.argtypes = (ctypes.c_void_p,)
_ntdll.NtQueryInformationProcess.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
_iphlpapi.GetExtendedTcpTable.argtypes = (
    ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
_shell32.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
_shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)

_QUERY = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_ACCESS_DENIED = 5
_STILL_ACTIVE = 259
_COMMAND_LINE = 60  # ProcessCommandLineInformation


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class _TcpRow(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in ("state", "address", "port", "remote", "remote_port", "pid")]


def running(pid: int) -> bool | None:
    """Whether a process runs; None for one that does, but that we may not even look at: a service, or another account's.

    One that ended still opens while somebody holds a handle on it, so its exit code is asked."""
    handle = _k32.OpenProcess(_QUERY, False, pid)
    if not handle:
        return None if ctypes.get_last_error() == _ACCESS_DENIED else False
    try:
        code = wintypes.DWORD()
        return not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == _STILL_ACTIVE
    finally:
        _k32.CloseHandle(handle)


def start_time(pid: int) -> str | None:
    """When a process was created, as a token to compare."""
    handle = _k32.OpenProcess(_QUERY, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return f"{times[0].dwHighDateTime:08x}-{times[0].dwLowDateTime:08x}"
    finally:
        _k32.CloseHandle(handle)


def pids() -> list[int]:
    size = 4096
    while True:
        found = (wintypes.DWORD * size)()
        used = wintypes.DWORD()
        if not _k32.K32EnumProcesses(found, ctypes.sizeof(found), ctypes.byref(used)):
            return []
        if used.value < ctypes.sizeof(found):
            return [pid for pid in found[:used.value // ctypes.sizeof(wintypes.DWORD)] if pid]
        size *= 2


def command_line(pid: int) -> list[str]:
    """The arguments a process was started with; [] when it may not be asked."""
    handle = _k32.OpenProcess(_QUERY, False, pid)
    if not handle:
        return []
    try:
        size = wintypes.ULONG()
        _ntdll.NtQueryInformationProcess(handle, _COMMAND_LINE, None, 0, ctypes.byref(size))
        if not size.value:
            return []
        buffer = ctypes.create_string_buffer(size.value)
        if _ntdll.NtQueryInformationProcess(handle, _COMMAND_LINE, buffer, size, ctypes.byref(size)):
            return []
        text = _UnicodeString.from_buffer(buffer)
        line = ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""
    finally:
        _k32.CloseHandle(handle)
    if not line.strip():
        return []  # CommandLineToArgvW would answer with our own program for an empty line
    count = ctypes.c_int()
    args = _shell32.CommandLineToArgvW(line, ctypes.byref(count))
    if not args:
        return []
    try:
        return args[:count.value]
    finally:
        _k32.LocalFree(args)


def own_command_line() -> str:
    """The string this program was started with, before it was cut into arguments."""
    return _k32.GetCommandLineW() or ""


def tcp_listeners() -> list[tuple[int, int]]:
    """(process, port) of every listener on 127.0.0.1 or on every IPv4 address."""
    size = wintypes.DWORD(0)
    buffer = None
    for _ in range(5):  # the table may grow between asking its size and reading it
        error = _iphlpapi.GetExtendedTcpTable(buffer, ctypes.byref(size), False, 2, 3, 0)  # AF_INET, OWNER_PID_LISTENER
        if not error and buffer is not None:
            break
        buffer = ctypes.create_string_buffer(size.value)
    else:
        return []
    count = wintypes.DWORD.from_buffer(buffer).value
    rows = (_TcpRow * count).from_buffer(buffer, ctypes.sizeof(wintypes.DWORD))
    found = []
    for row in rows:
        port = ((row.port & 0xFF) << 8) | ((row.port >> 8) & 0xFF)  # in network order
        if row.address in (0, 0x0100007F):
            found.append((row.pid, port))
    return found


def feed_stdin(reader: asyncio.StreamReader) -> None:
    """Give ``reader`` what comes in on this process's input, up to its end.

    By a thread, as asyncio can wait there only for pipes that were made for it, and neither for the one a
    parent process gives us nor for a console. NUL is no input at all, not an end of it: a watcher started
    without one goes on, as on Linux.
    """
    loop = asyncio.get_running_loop()
    try:
        if stat.S_ISCHR(os.fstat(0).st_mode) and not _is_console(0):
            return
    except OSError:  # started without one, as by a program with no window
        return

    def read() -> None:
        while True:
            try:
                data = os.read(0, 4096)  # not sys.stdin: its lock, held here, would break the end of the program
            except OSError:
                data = b""
            try:
                loop.call_soon_threadsafe(*((reader.feed_data, data) if data else (reader.feed_eof,)))
            except RuntimeError:
                return  # the loop has closed
            if not data:
                return

    threading.Thread(target=read, daemon=True).start()


def _is_console(fd: int) -> bool:
    return bool(_k32.GetConsoleMode(msvcrt.get_osfhandle(fd), ctypes.byref(wintypes.DWORD())))
