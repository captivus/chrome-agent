"""Finding a free port must not connect to anybody.

A program that watches its browser's debugging port (a login helper with a
password in the page) has to treat every connection as a possible reader. A
launch with a registry of its own does not know that browser's port, so it
looks at it -- and must do so without connecting.
"""

import socket
import sys
import threading

import pytest

from isolation import require_cli_seal

require_cli_seal()

import chrome_agent.registry as registry_mod
from chrome_agent.launcher import launch_browser
from chrome_agent.registry import _port_is_listening, register


class Listener:
    """A listening socket that records every connection made to it."""

    def __init__(self, host="127.0.0.1", family=socket.AF_INET, port=0):
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        if family == socket.AF_INET6:
            self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, host != "::")
        self.sock.bind((host, port))
        self.sock.listen()
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self._thread = threading.Thread(target=self._accept)
        self._closing = False
        self._thread.start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                # A pending connection is always accepted before a timeout, so
                # one quiet interval after close() means none was missed.
                if self._closing:
                    return
                continue
            self.connections += 1
            conn.close()

    def close(self) -> int:
        """Stop, and return how many connections were made."""
        self._closing = True
        self._thread.join()
        self.sock.close()
        return self.connections


@pytest.fixture
def no_proc_net(monkeypatch):
    """A system without /proc/net (macOS): only the bind test is left."""
    monkeypatch.setattr(registry_mod, "_listening_sockets", lambda: None)


def _register(tmp_path, name, **kw):
    import os
    return register(working_dir=f"/home/user/{name}", pid=os.getpid(), browser_version="Chrome/1",
                    user_data_dir=str(tmp_path / name), registry_path=str(tmp_path / f"{name}.json"), **kw)


def _second_registry_connects_to_nobody(tmp_path, monkeypatch):
    listener = Listener()
    monkeypatch.setattr(registry_mod, "BASE_PORT", listener.port)
    monkeypatch.setattr(registry_mod, "MAX_PORT", listener.port + 20)
    try:
        _register(tmp_path, "first", port_override=listener.port)
        second = _register(tmp_path, "second")  # its registry does not list the first
        assert second.port > listener.port, "a port in use must be skipped"
    finally:
        connections = listener.close()
    assert connections == 0


def test_allocating_from_a_second_registry_connects_to_nobody(tmp_path, monkeypatch):
    _second_registry_connects_to_nobody(tmp_path, monkeypatch)


def test_allocating_connects_to_nobody_without_proc(tmp_path, monkeypatch, no_proc_net):
    _second_registry_connects_to_nobody(tmp_path, monkeypatch)


HOSTS = [("127.0.0.1", socket.AF_INET), ("0.0.0.0", socket.AF_INET), ("::1", socket.AF_INET6), ("::", socket.AF_INET6)]


def test_tests_cannot_reach_real_browsers_ports():
    with pytest.raises(ConnectionRefusedError, match="a real browser may be using"):
        socket.create_connection(("127.0.0.1", 9222), timeout=1)
    assert registry_mod.BASE_PORT >= 9322


def _sees(host, family):
    try:
        listener = Listener(host, family)
    except OSError:
        pytest.skip(f"cannot listen on {host}")
    try:
        assert _port_is_listening(listener.port)
    finally:
        assert listener.close() == 0
    assert not _port_is_listening(listener.port)


@pytest.mark.parametrize("host,family", HOSTS)
def test_sees_a_listener_wherever_localhost_reaches(host, family):
    _sees(host, family)


@pytest.mark.parametrize("host,family", HOSTS)
def test_the_bind_test_sees_the_same_listeners(host, family, no_proc_net):
    _sees(host, family)


@pytest.mark.parametrize("without_proc", [False, True])
def test_a_port_with_only_closed_connections_is_free(without_proc, monkeypatch):
    """A server that closed first leaves its port in TIME_WAIT; nothing listens."""
    if without_proc:
        monkeypatch.setattr(registry_mod, "_listening_sockets", lambda: None)
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    conn, _ = server.accept()
    conn.close()
    client.recv(1)
    client.close()
    server.close()
    assert not _port_is_listening(port)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc to tell whose port it is")
@pytest.mark.asyncio
async def test_launch_onto_another_browsers_port_does_not_connect_to_it(tmp_path, monkeypatch):
    """`launch --port N` onto a served port is refused before anything connects."""
    listener = Listener()
    monkeypatch.setattr(registry_mod, "port_listener_profile", lambda port: "/somebody/else")
    try:
        with pytest.raises(RuntimeError, match="served by a different browser"):
            await launch_browser(port_override=listener.port, headless=True, pin_to_desktop=False,
                                 registry_path=str(tmp_path / "registry.json"))
    finally:
        connections = listener.close()
    assert connections == 0
