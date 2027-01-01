"""Test fixtures for chrome-agent.

Launches a real headless Chrome browser with CDP enabled for integration
tests. Uses the subprocess-based launcher (no Playwright dependency).
"""

import asyncio
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

import pytest

def _test_root() -> Path:
    if not sys.platform.startswith("linux"):
        return Path(tempfile.mkdtemp(prefix="chrome-agent-tests-")).resolve()

    root = Path("/tmp/chrome-agent-test-state")
    try:
        mounts = [
            (fields.split()[4], info.split()[0])
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
            for fields, info in (line.split(" - ", 1),)
        ]
        tmp = os.stat("/tmp")
        parent_tmp = os.environ.get("CHROME_AGENT_TEST_PARENT_TMP")
        private_tmp = (
            parent_tmp and parent_tmp != f"{tmp.st_dev}:{tmp.st_ino}"
            and ("/tmp", "tmpfs") in mounts
            and not any(mount.startswith("/tmp/") for mount, _ in mounts)
        )
        isolated = all(
            os.environ.get(f"CHROME_AGENT_TEST_PARENT_{kind.upper()}NS")
            and os.environ[f"CHROME_AGENT_TEST_PARENT_{kind.upper()}NS"]
            != os.readlink(f"/proc/self/ns/{kind}")
            for kind in ("pid", "net")
        )
    except (OSError, ValueError, IndexError):
        private_tmp = isolated = False

    if os.environ.get("CHROME_AGENT_TEST_SEAL") != str(root) or not (private_tmp and isolated):
        pytest.exit("Run Linux tests with tests/isolated.sh, which isolates /tmp, PIDs and sockets.", returncode=4)
    return root


def _configure_test_state(root: Path) -> None:
    settings = {
        "CHROME_AGENT_DIR": root / "registry",
        "CHROME_AGENT_DISPLAY_DIR": root / "displays",
        "XDG_STATE_HOME": root / "state",
        "XDG_DATA_HOME": root / "data",
        "XDG_CONFIG_HOME": root / "config",
        "XDG_CACHE_HOME": root / "cache",
        "XDG_RUNTIME_DIR": root / "runtime",
        "CHROME_CONFIG_HOME": root / "config",
        "HOME": root / "home",
        "TMPDIR": root / "tmp",
        "TEMP": root / "tmp",
        "TMP": root / "tmp",
    }
    for key in ("CHROME_AGENT_DIR", "CHROME_AGENT_DISPLAY_DIR"):
        configured = os.environ.get(key)
        if configured and Path(configured).resolve() != settings[key]:
            pytest.exit(f"Refusing to use {key} outside this run's private test state.", returncode=4)
    if root.resolve() != root or any(folder.is_symlink() for folder in settings.values()):
        pytest.exit("Refusing linked test state directories.", returncode=4)

    for key, folder in settings.items():
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.environ[key] = str(folder)
    if sys.platform == "win32":
        os.environ["USERPROFILE"] = str(settings["HOME"])
    tempfile.tempdir = str(settings["TMPDIR"])
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "PULSE_SERVER", "DBUS_SESSION_BUS_ADDRESS"):
        os.environ.pop(key, None)


_configure_test_state(_test_root())

# Import only after setting both roots. Imports capture the paths, and CLI
# subprocesses and display keepers inherit the same isolated environment.
from chrome_agent import registry
from chrome_agent.launcher import launch_browser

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
