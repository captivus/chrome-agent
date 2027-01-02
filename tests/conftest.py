"""Test fixtures for chrome-agent.

Launches a real headless Chrome browser with CDP enabled for integration
tests. Uses the subprocess-based launcher (no Playwright dependency).
"""

import asyncio
import os
import re
import shutil
import signal
import sys
import tempfile
from pathlib import Path

import pytest

from isolation import linux_seal_root, private_test_environment


if sys.platform.startswith("linux"):
    private = linux_seal_root()
    for key, leaf in (("CHROME_AGENT_DIR", "registry"), ("CHROME_AGENT_DISPLAY_DIR", "displays")):
        configured = os.environ.get(key)
        if configured and Path(configured).resolve() != private / "suite" / leaf:
            pytest.exit(f"Refusing to use {key} outside this run's private test state.", returncode=4)
    private.mkdir(mode=0o700, exist_ok=True)
    os.environ.update(private_test_environment(private / "suite"))
    home = private / "home"
    temp = private / "tmp"
    for folder in (home, temp):
        folder.mkdir(mode=0o700, exist_ok=True)
    os.environ.update(HOME=str(home), TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    tempfile.tempdir = str(temp)
    # A local display number is interpreted only through the sealed X sockets.
    if not re.fullmatch(r":[0-9]+(?:\.[0-9]+)?", os.environ.get("DISPLAY", "")):
        os.environ.pop("DISPLAY", None)
    for key in ("WAYLAND_DISPLAY", "XAUTHORITY", "PULSE_SERVER", "DBUS_SESSION_BUS_ADDRESS"):
        os.environ.pop(key, None)


@pytest.fixture
def cli_env(tmp_path):
    """Build subprocess settings from scratch so the caller's roots are never inherited."""
    root = tmp_path.resolve() / "cli"
    child = {**os.environ, **private_test_environment(root)}
    for folder in ("home", "tmp"):
        (root / folder).mkdir(mode=0o700, exist_ok=True)
    child.update(HOME=str(root / "home"), TMPDIR=str(root / "tmp"), TMP=str(root / "tmp"), TEMP=str(root / "tmp"))
    if sys.platform == "win32":
        child["USERPROFILE"] = child["HOME"]
    return child


# Import only after setting both roots. Imports capture the paths, and CLI
# subprocesses and display keepers inherit the same isolated environment.
from chrome_agent import registry
from chrome_agent.launcher import launch_browser


@pytest.fixture
def initial_pid_namespace_registry(tmp_path, monkeypatch):
    """Exercise host-only registry and profile decisions on the test's own state."""
    from chrome_agent import launcher

    path = str(tmp_path / "registry.json")
    monkeypatch.setattr(registry, "REGISTRY_PATH", path)
    monkeypatch.setattr(launcher, "REGISTRY_PATH", path)
    monkeypatch.setattr(registry, "_can_prune_shared_state", lambda: True)


FIXTURE_PATH = Path(__file__).parent / "fixture.html"
CDP_PORT = 9333  # Use a non-default port to avoid conflicts

# Real browsers on this machine live on chrome-agent's normal ports. The tests
# allocate from a range of their own, and nothing in this process may connect
# to a normal one, whatever a test (or the code under test) tries.
LIVE_PORTS = range(registry.BASE_PORT, registry.MAX_PORT)
registry.BASE_PORT, registry.MAX_PORT = 9600, 9700


def _refuse_live_ports(event, args):
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][1] in LIVE_PORTS:
        raise ConnectionRefusedError(f"a test tried to connect to port {args[1][1]}, which a real browser may be using")


sys.addaudithook(_refuse_live_ports)


@pytest.fixture(scope="session")
def event_loop():
    """Create a session-scoped event loop for async fixtures."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session")
def browser_session(event_loop, tmp_path_factory):
    """Launch a headless browser with CDP for the entire test session.

    Uses an isolated registry inside the test environment. Provides a browser
    running on CDP_PORT;
    tests that need CDP access use CDPClient or get_ws_url directly.
    """
    reg_path = str(tmp_path_factory.mktemp("registry") / "registry.json")
    result = event_loop.run_until_complete(
        launch_browser(
            port_override=CDP_PORT,
            headless=True,
            pin_to_desktop=False,
            registry_path=reg_path,
        )
    )
    yield result
    # Teardown: kill the browser and remove its session directory.
    try:
        os.kill(result.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    shutil.rmtree(result.user_data_dir, ignore_errors=True)


@pytest.fixture(scope="session")
def fixture_url():
    """URL to the test fixture page."""
    return f"file://{FIXTURE_PATH.resolve()}"
