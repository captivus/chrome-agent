"""Test fixtures for chrome-agent.

Launches a real headless Chrome browser with CDP enabled for integration
tests. Uses the subprocess-based launcher (no Playwright dependency).
"""

import asyncio
import os
import shutil
import signal
from pathlib import Path

import pytest

from chrome_agent.launcher import launch_browser

FIXTURE_PATH = Path(__file__).parent / "fixture.html"
# CHROME_AGENT_TEST_PORT moves it off a port something else holds: on a busy workstation
# 9333 can be another browser, and the tests would then drive THAT browser (2026-12-20).
CDP_PORT = int(os.environ.get("CHROME_AGENT_TEST_PORT", "9333"))


@pytest.fixture(scope="session")
def event_loop():
    """Create a session-scoped event loop for async fixtures."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session")
def browser_session(event_loop, tmp_path_factory):
    """Launch a headless browser with CDP for the entire test session.

    Uses an isolated registry so test runs never touch the real registry at
    /tmp/chrome-agent/registry.json. Provides a browser running on CDP_PORT;
    tests that need CDP access use CDPClient or get_ws_url directly.
    """
    import socket
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", CDP_PORT)) == 0:
            pytest.exit(f"port {CDP_PORT} is already in use; set CHROME_AGENT_TEST_PORT", returncode=3)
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
