"""Processes, ports, locks and files, asked of the system these tests run on (Linux, macOS or Windows)."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from chrome_agent import processes, registry, utils

PROFILE = os.path.join("some where", "session-x")  # with a space, as in a Windows account name


def _child(code, *args):
    """A Python that prints a line when it is ready."""
    proc = subprocess.Popen([sys.executable, "-c", code, *args], stdout=subprocess.PIPE, stdin=subprocess.PIPE,
                            **processes.own_session())  # as the launcher starts a browser
    return proc, proc.stdout.readline().decode().strip()


SERVE = ("import socket, os; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); "
         "print(os.getpid(), s.getsockname()[1], flush=True); input()")


@pytest.fixture
def server():
    """A process that listens on a port of its own; (its pid, the port). The pid is its own word: on Windows a
    virtual environment's python.exe starts another one."""
    proc, line = _child(SERVE)
    yield tuple(int(n) for n in line.split())
    proc.communicate(b"\n", timeout=10)


def test_a_command_line_is_read_with_its_spaces():
    proc, pid = _child("import os; print(os.getpid(), flush=True); input()", f"--user-data-dir={PROFILE}", "last one")
    try:
        args = [a.decode() for a in processes.argv_bytes(pid)]
        assert args[-2:] == [f"--user-data-dir={PROFILE}", "last one"]
        assert pid in processes.list_pids()
        assert registry._names_profile(pid, PROFILE)
        assert not registry._names_profile(pid, PROFILE[:-1])
        assert registry._profile_in_use(PROFILE) is not None
    finally:
        proc.communicate(b"\n", timeout=10)
    assert registry._profile_in_use(PROFILE) is None


def test_the_holder_of_a_port_is_found(server):
    pid, port = server
    assert registry._port_holders(port) == [str(pid)]
    assert registry._is_served(port) and registry.port_is_taken(port)
    assert registry.port_listener_profile(port) is None, "it is no browser"
    assert not registry._port_serves(port, PROFILE)


def test_a_free_port_has_no_holder():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert registry._port_holders(port) == []
    assert not registry.port_is_taken(port)


def test_a_process_is_told_from_one_that_ended(server):
    pid, _ = server
    start = utils.process_start_time(pid)
    assert start and utils.process_is_running(pid) and utils.runs_beside_us(pid)
    assert utils.process_is_ours(pid, start) and not utils.process_is_ours(pid, "another time")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    while utils.process_is_running(pid) and not processes.has_ended(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert processes.has_ended(pid) or not utils.process_is_running(pid)


SYSTEM = 4 if sys.platform == "win32" else 1


def test_a_process_of_the_system_is_not_ours():
    """A recorded pid can be a service's after a restart: such an entry must not count as our running browser."""
    assert utils.process_is_running(SYSTEM)
    assert not utils.process_is_ours(SYSTEM, "a recorded time")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows")
def test_a_process_that_windows_hides_from_us_is_not_ours(monkeypatch):
    """As for an ordinary account; the tests may run as an administrator, who may look at every process."""
    from chrome_agent import windows

    monkeypatch.setattr(windows._k32, "OpenProcess", lambda *args: None)
    monkeypatch.setattr(windows.ctypes, "get_last_error", lambda: windows._ACCESS_DENIED)
    assert utils.process_is_running(SYSTEM)
    assert not utils.process_is_ours(SYSTEM) and not utils.process_is_ours(SYSTEM, "a recorded time")
    assert not utils.runs_beside_us(SYSTEM)


def test_an_unfinished_launch_is_ended():
    from chrome_agent.startup_guard import StartupGuard

    proc, pid = _child("import os, time; print(os.getpid(), flush=True); time.sleep(60)")
    proc2, pid2 = _child("import os, time; print(os.getpid(), flush=True); time.sleep(60)")
    StartupGuard.start(int(pid), utils.process_start_time(int(pid))).abandon()
    guard = StartupGuard.start(int(pid2), utils.process_start_time(int(pid2)))
    watcher = guard.proc
    guard.release()
    watcher.wait(timeout=10)
    try:
        assert proc.wait(timeout=10) is not None
        assert proc2.poll() is None, "one that was handed over is left alone"
    finally:
        os.kill(int(pid2), signal.SIGTERM)
        proc2.wait(timeout=10)


def test_only_one_holds_the_lock(tmp_path):
    path = str(tmp_path / "x.lock")
    first, second = (os.open(path, os.O_RDWR | os.O_CREAT) for _ in range(2))
    assert utils.take_lock(first) is True
    assert utils.take_lock(second, wait=False) is False
    utils.release_lock(first)
    assert utils.take_lock(second, wait=False) is True
    utils.release_lock(second)


def test_no_entry_is_lost_while_others_read_and_write(tmp_path):
    path = str(tmp_path / "registry.json")
    code = ("import sys; from chrome_agent import registry\n"
            "for i in range(40):\n"
            "    with registry._editing_registry(sys.argv[1]) as r: r[f'{sys.argv[2]}-{i}'] = {'port': i}\n")
    reading = threading.Event()

    def read():
        while not reading.is_set():
            registry._load_registry(path)

    reader = threading.Thread(target=read)
    reader.start()
    try:
        writers = [subprocess.Popen([sys.executable, "-c", code, path, n]) for n in "abc"]
        assert [w.wait(timeout=60) for w in writers] == [0, 0, 0]
    finally:
        reading.set()
        reader.join()
    with open(path) as f:
        assert len(json.load(f)) == 120


def test_the_state_folder_is_a_full_path():
    assert os.path.isabs(registry.REGISTRY_PATH) and os.path.splitdrive(registry.REGISTRY_PATH)[0] == (
        os.path.splitdrive(os.path.expanduser("~"))[0])
