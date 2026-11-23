"""A slow or stuck launch holds up nobody, and a window's name is its instance's.

Live tests use real Chrome on an isolated virtual display; the stuck DevTools
endpoint is a local WebSocket that accepts everything and answers nothing.
"""

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest
import websockets

import chrome_agent.gpu as gpu
import chrome_agent.launcher as launcher
import chrome_agent.registry as registry_mod
import chrome_agent.virtual_display as vd
from chrome_agent.launcher import launch_browser
from chrome_agent.registry import stop

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None
    or shutil.which("xdotool") is None or shutil.which("xprop") is None,
    reason="needs Linux with Xvfb, xdotool and xprop",
)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    state = tmp_path / "displays"
    monkeypatch.setenv("CHROME_AGENT_DISPLAY_DIR", str(state))
    monkeypatch.setattr(vd, "STATE_DIR", str(state))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(registry_mod, "BASE_PORT", 9720)
    monkeypatch.setattr(registry_mod, "MAX_PORT", 9780)
    yield tmp_path
    path = str(tmp_path / "registry.json")
    for name in registry_mod._load_registry(path):
        stop(name, registry_path=path)
    for name in os.listdir(state) if state.exists() else []:
        if name.endswith(".json"):
            vd.stop_display(f":{name[:-5]}")


@pytest.fixture
def silent_devtools():
    """A WebSocket that accepts commands and never answers; its URL."""
    ready, box = threading.Event(), {}

    async def serve():
        async def ignore(ws):
            async for _ in ws:
                box["asked"] = box.get("asked", 0) + 1

        box["stop"] = asyncio.Event()
        box["loop"] = asyncio.get_running_loop()
        async with websockets.serve(ignore, "127.0.0.1", 0, close_timeout=0.1) as server:
            box["url"] = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
            ready.set()
            await box["stop"].wait()

    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    ready.wait(5)
    yield box
    box["loop"].call_soon_threadsafe(box["stop"].set)
    thread.join(5)


def _launch(isolated, **kwargs):
    return launch_browser(
        display="virtual", registry_path=str(isolated / "registry.json"),
        working_dir=str(isolated / "project"), **kwargs,
    )


def _window_title(info):
    env = {**os.environ, "DISPLAY": info.display}
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for window in subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--pid", str(info.pid)],
            capture_output=True, text=True, env=env,
        ).stdout.split():
            out = subprocess.run(
                ["xprop", "-id", window, "-notype", "_NET_WM_NAME"],
                capture_output=True, text=True, env=env,
            ).stdout
            if "\U0001F916" in out:
                return out
        time.sleep(0.2)
    return ""


def _cmdline(info):
    with open(f"/proc/{info.pid}/cmdline") as f:
        return f.read().replace("\0", " ")


def test_stuck_probe_times_out_and_the_launch_falls_back(isolated, silent_devtools, monkeypatch):
    monkeypatch.setattr(gpu, "has_render_node", lambda: True)
    monkeypatch.setattr(gpu, "get_ws_url", lambda **_: silent_devtools["url"])

    async def run():
        started = time.monotonic()
        info = await asyncio.wait_for(_launch(isolated), timeout=30)
        return info, time.monotonic() - started

    info, took = asyncio.run(run())
    assert silent_devtools.get("asked")
    assert took < 15
    assert "--use-angle" not in _cmdline(info)
    assert gpu.recall(launcher.find_chrome_binary()) is None


def test_a_stuck_probe_does_not_hold_up_another_launch(isolated, silent_devtools, monkeypatch):
    monkeypatch.setattr(gpu, "has_render_node", lambda: True)
    monkeypatch.setattr(gpu, "get_ws_url", lambda **_: silent_devtools["url"])

    async def run():
        first = asyncio.create_task(_launch(isolated))
        while not silent_devtools.get("asked"):
            assert not first.done()
            await asyncio.sleep(0.05)
        started = time.monotonic()
        # Picks its own renderer, so it has nothing to probe.
        second = await asyncio.wait_for(_launch(isolated, extra_args=["--use-angle=default"]), timeout=20)
        took = time.monotonic() - started
        pending = not first.done()
        return await asyncio.wait_for(first, timeout=30), second, took, pending

    first, second, took, pending = asyncio.run(run())
    assert pending and took < 4
    assert first.port != second.port and first.name != second.name
    assert first.name in _window_title(first) and second.name in _window_title(second)


def test_name_is_bound_when_another_browser_closes_mid_launch(isolated, monkeypatch):
    path = str(isolated / "registry.json")
    real = launcher._start_chrome
    to_close = []

    async def start(*args, **kwargs):
        if to_close:
            await asyncio.to_thread(stop, to_close.pop(), registry_path=path)
        return await real(*args, **kwargs)

    monkeypatch.setattr(launcher, "_start_chrome", start)

    async def run():
        one = await _launch(isolated)
        to_close.append(one.name)
        two = await _launch(isolated)
        three = await _launch(isolated)
        return two, three

    two, three = asyncio.run(run())
    titles = [_window_title(two), _window_title(three)]
    assert two.name in titles[0] and three.name in titles[1]
    assert two.name != three.name and titles[0] != titles[1]


def test_concurrent_launches_without_the_lock_do_not_collide(isolated, monkeypatch):
    async def no_lock():
        return None

    monkeypatch.setattr(launcher, "_acquire_launch_lock", no_lock)

    async def run():
        return await asyncio.gather(*(_launch(isolated) for _ in range(3)))

    infos = asyncio.run(run())
    assert len({i.port for i in infos}) == len({i.name for i in infos}) == 3
    for info in infos:
        assert info.name in _window_title(info)


def test_sweep_spares_a_profile_being_launched(isolated, monkeypatch):
    """Another launch's cleanup runs before this one's Chrome has made its lock."""
    real = launcher._start_chrome
    seen = []

    async def start(args, *rest, **kwargs):
        launcher.cleanup_sessions(registry_path=str(isolated / "other.json"))
        profile = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
        seen.append(os.path.exists(os.path.join(profile, "Default", "Preferences")))
        return await real(args, *rest, **kwargs)

    monkeypatch.setattr(launcher, "_start_chrome", start)
    asyncio.run(_launch(isolated))
    assert seen and all(seen)


def test_a_port_being_launched_on_is_refused(isolated, monkeypatch):
    from chrome_agent import claims

    held = claims.take_port(9775)
    try:
        with pytest.raises(RuntimeError, match="another launch"):
            asyncio.run(_launch(isolated, port_override=9775))
    finally:
        claims.release(held)


def test_claims_end_with_their_holder_and_profiles_are_spared_for_a_while(tmp_path, monkeypatch):
    from chrome_agent import claims

    monkeypatch.setattr(claims, "ROOT", str(tmp_path))
    held = claims.take_port(9776, "/x/session-a")
    with pytest.raises(claims.Taken):
        claims.take_port(9776, "/x/session-b")
    assert claims.claimed_profiles() == {"/x/session-a"}
    claims.release(held)
    claims.release(claims.take_port(9776, "/x/session-b"))
    assert claims.claimed_profiles() == {"/x/session-b"}
    old = time.time() - claims.SPARE - 1
    os.utime(tmp_path / "claim-port-9776.lock", (old, old))
    assert claims.claimed_profiles() == set()
    # The same name in another registry is another name.
    a = claims.take_name("/r/one.json", "n-01")
    b = claims.take_name("/r/two.json", "n-01")
    with pytest.raises(claims.Taken):
        claims.take_name("/r/one.json", "n-01")
    claims.release(a)
    claims.release(b)
