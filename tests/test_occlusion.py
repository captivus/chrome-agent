"""Several agent browsers on one virtual display all stay visible.

Every agent browser on a shared Xvfb opens at the same place, and on an X
server without a compositor Chrome takes a fully covered window as hidden: no
frames, timers at 1/s, and each trusted Input.dispatchMouseEvent returns only
at Chrome's 5 s input timeout. launch_browser gives an off-screen browser
--disable-backgrounding-occluded-windows (launcher.OFFSCREEN_ARGS); these
tests launch real headed browsers on an isolated managed display and check the
page the way an agent meets it. The control launch without the flag shows the
test can see the fault, and that ``status`` reports it.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest

from isolation import require_cli_seal

require_cli_seal()

import chrome_agent.launcher as launcher
import chrome_agent.virtual_display as vd
from chrome_agent.cdp_client import CDPClient
from chrome_agent.desktop import browser_placements, display_running
from chrome_agent.instance_status import get_instance_status, hidden_windows, visibility_warnings
from chrome_agent.registry import stop

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None
    or shutil.which("google-chrome") is None and shutil.which("chromium") is None,
    reason="needs Linux with Xvfb and Chrome",
)

BROWSERS = 3
SETTLE = 6.0  # the measured fault hid a covered page within a few seconds


@pytest.fixture
def display_dir(tmp_path, monkeypatch):
    """Isolate managed-display state, so no real managed display is used."""
    state = tmp_path / "displays"
    monkeypatch.setenv("CHROME_AGENT_DISPLAY_DIR", str(state))
    monkeypatch.setattr(vd, "STATE_DIR", str(state))
    yield state
    for name in os.listdir(state) if state.exists() else []:
        if name.endswith(".json"):
            vd.stop_display(f":{name[:-5]}")


@pytest.fixture
def stand_in_desktop(tmp_path, monkeypatch):
    """A throwaway X server as DISPLAY, so nothing can reach the user's screen."""
    binary = tmp_path / "Xdesk"
    binary.symlink_to(shutil.which("Xvfb"))
    number = next(n for n in range(170, 199) if vd._number_free(n))
    process = subprocess.Popen(
        [str(binary), f":{number}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    while not display_running(f":{number}") and time.monotonic() < deadline:
        time.sleep(0.05)
    monkeypatch.setenv("DISPLAY", f":{number}")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    yield f":{number}"
    process.terminate()
    process.wait(timeout=10)


@pytest.fixture
def browsers(tmp_path, display_dir, stand_in_desktop):
    """Launch headed browsers on one managed virtual display; stop them after.

    Profiles go under $XDG_RUNTIME_DIR (or a temp dir), never /tmp/chrome-agent.
    """
    registry = str(tmp_path / "registry.json")
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    launched, profiles = [], []

    def launch(name: str, owner: dict | None = None):
        profile = tempfile.mkdtemp(prefix="occlusion-test-", dir=base)
        profiles.append(profile)
        info = asyncio.run(launcher.launch_browser(
            registry_path=registry, instance_name=name, working_dir=str(tmp_path),
            display="virtual", profile_dir=profile, owner=owner,
        ))
        launched.append(name)
        return info

    yield launch, registry
    for name in launched:
        try:
            stop(instance_name=name, registry_path=registry)
        except Exception:
            pass
    for profile in profiles:
        shutil.rmtree(profile, ignore_errors=True)


async def _probe(port: int) -> tuple[str, float]:
    """The page's visibilityState and how long a trusted mouseMoved takes."""
    from chrome_agent.cdp_client import get_ws_url

    async with CDPClient(ws_url=get_ws_url(port=port)) as cdp:
        result = await cdp.send(
            method="Runtime.evaluate",
            params={"expression": "document.visibilityState", "returnByValue": True},
        )
        state = result["result"]["value"]
        start = time.monotonic()
        await asyncio.wait_for(cdp.send(
            method="Input.dispatchMouseEvent",
            params={"type": "mouseMoved", "x": 120, "y": 140},
        ), timeout=15)
        return state, time.monotonic() - start


def test_bare_status_makes_no_connections_to_another_sessions_browser(browsers, monkeypatch, capsys):
    import json

    from chrome_agent import cli, owner, registry
    from chrome_agent.cdp_client import get_ws_url

    launch, registry_path = browsers
    monkeypatch.setenv("CHROME_AGENT_OWNER_PID", str(os.getpid()))
    own = launch("own-01", owner=owner.find_owner())
    other = launch("other-01", owner=owner._record(os.getppid(), "process"))

    async def add_tab():
        async with CDPClient(ws_url=get_ws_url(port=other.port, target_type="browser")) as cdp:
            await cdp.send(method="Target.createTarget", params={"url": "about:blank"})

    asyncio.run(add_tab())
    monkeypatch.setattr(registry, "REGISTRY_PATH", registry_path)
    # Exercise the port-based liveness fallback too, as with a PID from a
    # different namespace. The real Chrome still claims the listening port.
    process_is_ours = registry.process_is_ours
    monkeypatch.setattr(registry, "process_is_ours",
                        lambda **kw: kw["pid"] != other.pid and process_is_ours(**kw))

    connections = []

    def record_connect(connect):
        def recorded(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                connections.append(address[1])
            return connect(sock, address)
        return recorded

    monkeypatch.setattr(socket.socket, "connect", record_connect(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", record_connect(socket.socket.connect_ex))
    monkeypatch.setattr(sys, "argv", ["chrome-agent", "status"])
    cli.main()
    assert own.port in connections
    assert other.port not in connections
    data = {entry["name"]: entry for entry in json.loads(capsys.readouterr().out)}
    assert data[own.name]["targets"][0]["visibility"] == "visible"
    assert data[other.name]["alive"] is True
    assert data[other.name]["targets_skipped"] is True
    assert data[other.name]["targets"] == []

    monkeypatch.setattr(sys, "argv", ["chrome-agent", "status", other.name])
    cli.main()
    assert other.port in connections
    (detail,) = json.loads(capsys.readouterr().out)
    assert detail["targets_skipped"] is False
    assert len(detail["targets"]) == 2
    assert any(t["visibility"] == "visible" for t in detail["targets"])


def test_several_browsers_on_one_display_all_stay_visible(browsers):
    launch, registry = browsers
    infos = [launch(f"occl-test-{n:02d}") for n in range(1, BROWSERS + 1)]
    assert len({i.display for i in infos}) == 1, "all must share one display"
    time.sleep(SETTLE)

    placements = browser_placements([i.port for i in infos])
    for info in infos:
        assert placements[info.port]["kind"] == "virtual"
        assert placements[info.port]["occlusion_fix"] is True
        state, took = asyncio.run(_probe(info.port))
        assert state == "visible", f"{info.name} is {state} under the others"
        assert took < 1.0, f"{info.name}: a trusted mouseMoved took {took:.2f}s"

    statuses = get_instance_status(registry_path=registry, visibility=True)
    for status in statuses:
        assert hidden_windows(status) == [], status.name
        assert visibility_warnings(status) == []


def test_without_the_flag_a_covered_browser_is_hidden_and_reported(browsers, monkeypatch):
    """The control: the fault is real and the test (and status) can see it."""
    monkeypatch.setattr(launcher, "OFFSCREEN_ARGS", ())
    launch, registry = browsers
    first = launch("occl-ctl-01")
    for n in range(2, BROWSERS + 1):
        launch(f"occl-ctl-{n:02d}")
    time.sleep(SETTLE)

    assert browser_placements([first.port])[first.port]["occlusion_fix"] is False
    state, took = asyncio.run(_probe(first.port))
    assert state == "hidden"
    assert took > 3.0, f"a covered page's mouseMoved took only {took:.2f}s"

    status = next(s for s in get_instance_status(registry_path=registry, visibility=True)
                  if s.name == "occl-ctl-01")
    assert len(hidden_windows(status)) == 1
    (warning,) = visibility_warnings(status)
    assert "HIDDEN" in warning and "launched without --disable-backgrounding-occluded-windows" in warning
