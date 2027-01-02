"""Tests for managed virtual displays: where an agent's browser goes.

The live tests launch real headed Chrome on real Xvfb servers and check the X
servers themselves (with xdotool) for the window. They never touch the user's
display: the "desktop" is a second Xvfb started here under another name
(``Xdesk``, a symlink), which chrome-agent cannot tell from a real desktop --
exactly the property the desktop path relies on. Display state is kept in a
temporary directory, so a run never reuses or removes a real managed display.
"""

import asyncio
import importlib.util
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from isolation import require_cli_seal

require_cli_seal()

import chrome_agent.virtual_display as vd
from chrome_agent.desktop import browser_placements, display_running
from chrome_agent.launcher import launch_browser
from chrome_agent.registry import lookup, stop

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None
    or shutil.which("xdotool") is None,
    reason="needs Linux with Xvfb and xdotool",
)


@pytest.fixture
def display_dir(tmp_path, monkeypatch):
    """Isolate managed-display state (the keeper inherits the env var)."""
    state = tmp_path / "displays"
    monkeypatch.setenv("CHROME_AGENT_DISPLAY_DIR", str(state))
    monkeypatch.setattr(vd, "STATE_DIR", str(state))
    yield state
    for name in os.listdir(state) if state.exists() else []:
        if name.endswith(".json"):
            vd.stop_display(f":{name[:-5]}")


@pytest.fixture
def stand_in_desktop(tmp_path, monkeypatch):
    """A second X server standing in for the user's desktop, as DISPLAY."""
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


def _visible_windows(display: str, pid: int) -> int:
    result = subprocess.run(
        ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
        capture_output=True, text=True, env={**os.environ, "DISPLAY": display},
    )
    return len(result.stdout.split())


def _wait_for_window(display: str, pid: int, timeout: float = 15) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        count = _visible_windows(display, pid)
        if count:
            return count
        time.sleep(0.2)
    return 0


def _expire_claim(display: str) -> None:
    """Age the launch claim past its grace period, as time would."""
    path = vd._claim_path(display)
    past = time.time() - vd.CLAIM_GRACE - 1
    os.utime(path, (past, past))


def _launch(tmp_path, name: str, **kwargs):
    return asyncio.run(launch_browser(
        registry_path=str(tmp_path / "registry.json"), instance_name=name,
        working_dir=str(tmp_path), **kwargs,
    ))


def test_virtual_launch_is_off_the_desktop_reused_and_removed(tmp_path, display_dir, stand_in_desktop):
    """Two virtual launches share one managed Xvfb; their windows are on it and
    not on the desktop; it survives the first stop and goes with the last."""
    registry = str(tmp_path / "registry.json")
    first = _launch(tmp_path, "vd-test-01", display="virtual")
    second = _launch(tmp_path, "vd-test-02", display="virtual")
    try:
        display = first.display
        assert display != stand_in_desktop
        assert second.display == display, "the second launch must reuse the managed display"
        assert list(vd.managed_displays()) == [display]

        for info in (first, second):
            assert _wait_for_window(display, info.pid) >= 1
            assert _visible_windows(stand_in_desktop, info.pid) == 0

        placements = browser_placements([first.port, second.port])
        for info in (first, second):
            assert placements[info.port] == {
                "kind": "virtual", "display": display, "server": "Xvfb", "managed": True,
                "occlusion_fix": True,
            }

        _expire_claim(display)
        stop(instance_name="vd-test-01", registry_path=registry)
        time.sleep(vd.CHECK_INTERVAL * 3)
        assert display_running(display), "a display still in use must stay up"

        stop(instance_name="vd-test-02", registry_path=registry)
        deadline = time.monotonic() + vd.CHECK_INTERVAL * 6
        while display_running(display) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not display_running(display), "the display must go with its last browser"
        # Its keeper removes the record after the server has ended: up to 5 s later (stop_display).
        deadline = time.monotonic() + 8
        while os.path.exists(vd._record_path(display)) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert vd.managed_displays() == {}
        assert not os.path.exists(vd._record_path(display))
    finally:
        for name in ("vd-test-01", "vd-test-02"):
            try:
                stop(instance_name=name, registry_path=registry)
            except Exception:
                pass


def test_desktop_launch_uses_the_inherited_display(tmp_path, display_dir, stand_in_desktop):
    """display="desktop" puts the window on DISPLAY and starts no Xvfb."""
    registry = str(tmp_path / "registry.json")
    info = _launch(tmp_path, "vd-desk-01", display="desktop", pin_to_desktop=False)
    try:
        assert info.display == stand_in_desktop
        assert _wait_for_window(stand_in_desktop, info.pid) >= 1
        assert browser_placements([info.port])[info.port] == {
            "kind": "desktop", "display": stand_in_desktop,
        }
        assert vd.managed_displays() == {}
    finally:
        stop(instance_name="vd-desk-01", registry_path=registry)


def test_missing_xvfb_is_a_clear_error(monkeypatch, display_dir):
    real_which = shutil.which
    monkeypatch.setattr(vd.shutil, "which", lambda name: None if name == "Xvfb" else real_which(name))
    with pytest.raises(vd.VirtualDisplayError) as exc_info:
        vd.acquire_display()
    message = str(exc_info.value)
    assert "Xvfb is not installed" in message
    assert "apt install xvfb" in message
    assert "--display desktop" in message


def test_cleanup_and_keeper_adoption_refuse_an_incomplete_process_view(display_dir, monkeypatch):
    display = ":151"
    record = {"display": display, "pid": 123, "start": "456"}
    vd._write_record(display, record)
    vd.claim(display)
    with monkeypatch.context() as m:
        m.setattr(vd, "_can_prune_shared_state", lambda: False)
        m.setattr(vd, "_server_alive", lambda _: pytest.fail("shared Xvfb must not be judged"))
        m.setattr(vd, "_forget", lambda _: pytest.fail("shared record must not be removed"))

        assert vd.rearm_keepers() == []
        vd.keep(display)
        assert vd._read_record(display) == record
        assert os.path.exists(vd._claim_path(display))


def test_host_cleanup_rearms_a_live_display_without_a_keeper(display_dir, monkeypatch):
    display = ":151"
    vd._write_record(display, {"display": display, "pid": 123, "start": "456"})
    spawned = []
    with monkeypatch.context() as m:
        m.setattr(vd, "_can_prune_shared_state", lambda: True)
        m.setattr(vd, "_server_alive", lambda _: True)
        m.setattr(vd, "_keeper_pids", lambda _: [])
        m.setattr(vd, "_spawn_keeper", spawned.append)
        assert vd.rearm_keepers() == spawned == [display]


@pytest.mark.parametrize("host", [True, False])
def test_cleanup_only_removes_numbered_leftovers_for_a_free_display(display_dir, monkeypatch, host):
    display_dir.mkdir()
    for number in (151, 152):
        for kind in ("claim", "key", "log"):
            (display_dir / f"{number}.{kind}").touch()
    checked = []

    def listening(display):
        checked.append(display)
        return display == ":152"

    monkeypatch.setattr(vd, "_can_prune_shared_state", lambda: host)
    monkeypatch.setattr("chrome_agent.desktop.display_running", listening)
    assert vd.rearm_keepers() == []
    assert set(checked) == ({":151", ":152"} if host else set())
    for kind in ("claim", "key", "log"):
        assert (display_dir / f"151.{kind}").exists() == (not host)
        assert (display_dir / f"152.{kind}").exists()


def test_virtual_launch_can_start_when_all_numbers_have_old_logs(tmp_path, display_dir):
    display_dir.mkdir()
    first = vd.FIRST_DISPLAY
    for number in range(first, vd.LAST_DISPLAY + 1):
        (display_dir / f"{number}.log").write_text("old log\n")
    browser = _launch(tmp_path, "old-display-logs", display="virtual")
    try:
        assert browser.display == f":{first}"
        assert _wait_for_window(browser.display, browser.pid)
        assert (display_dir / f"{first}.log").read_text().startswith("old log\n")
        for number in range(first + 1, vd.LAST_DISPLAY + 1):
            assert (display_dir / f"{number}.log").read_text() == "old log\n"
    finally:
        stop(instance_name=browser.name, registry_path=str(tmp_path / "registry.json"))


def test_display_with_only_an_abstract_listener_is_not_started(display_dir, monkeypatch):
    display_dir.mkdir()
    number = vd.FIRST_DISPLAY
    log = display_dir / f"{number}.log"
    log.write_text("live display log")
    path = f"/tmp/.X11-unix/X{number}"
    assert not os.path.lexists(path)
    monkeypatch.setattr(vd.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn Xvfb"))
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(f"\0{path}")
        listener.listen()
        assert not vd._number_free(number)
        vd.start_and_keep(f":{number}")
        assert log.read_text() == "live display log"


def test_virtual_launch_leaves_stale_record_and_its_files_alone(tmp_path, display_dir):
    display_dir.mkdir()
    first = vd.FIRST_DISPLAY
    record = {"display": f":{first}", "pid": 2**30, "start": "1"}
    vd._write_record(f":{first}", record)
    for suffix in ("claim", "key", "log"):
        (display_dir / f"{first}.{suffix}").write_text("old metadata")
    browser = _launch(tmp_path, "old-display-record", display="virtual")
    try:
        assert browser.display == f":{first + 1}"
        assert vd._read_record(f":{first}") == record
        for suffix in ("claim", "key", "log"):
            assert (display_dir / f"{first}.{suffix}").read_text() == "old metadata"
    finally:
        stop(instance_name=browser.name, registry_path=str(tmp_path / "registry.json"))


def test_headless_and_other_display_entries_do_not_block_idle_fallback(tmp_path, monkeypatch):
    from chrome_agent import registry

    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "REGISTRY_PATH", str(path))
    entries = {"headless": {"pid": 123}, "elsewhere": {"display": ":152"}}
    path.write_text(json.dumps(entries))
    assert vd._no_registered_browser(":151")

    entries["here"] = {"display": ":151"}
    path.write_text(json.dumps(entries))
    assert not vd._no_registered_browser(":151")


def test_default_display_follows_the_caller(monkeypatch):
    """Agent sessions default to a virtual display; the user's terminal to
    the desktop; CHROME_AGENT_DISPLAY overrides; an agent already on a
    virtual DISPLAY keeps it."""
    from chrome_agent import cli

    monkeypatch.delenv("CHROME_AGENT_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: None)

    monkeypatch.setattr("chrome_agent.owner.is_agent_session", lambda: True)
    assert cli._default_display() == "virtual"
    monkeypatch.setenv("CHROME_AGENT_DISPLAY", "desktop")
    assert cli._default_display() == "desktop"
    monkeypatch.delenv("CHROME_AGENT_DISPLAY")
    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: ["Xvfb", d])
    assert cli._default_display() == "desktop"  # i.e. the inherited, virtual, DISPLAY

    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: None)
    monkeypatch.setattr("chrome_agent.owner.is_agent_session", lambda: False)
    monkeypatch.setattr("chrome_agent.owner.has_terminal", lambda: True)
    assert cli._default_display() == "desktop"
    monkeypatch.setattr("chrome_agent.owner.has_terminal", lambda: False)
    assert cli._default_display() == "virtual"  # a service: nobody typed it
    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: ["Xvfb", d])
    assert cli._default_display() == "desktop"  # a script on a virtual display of its own keeps it
    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: None)
    monkeypatch.setenv("CHROME_AGENT_DISPLAY", "virtual")
    assert cli._default_display() == "virtual"


def test_move_between_virtual_display_and_desktop(tmp_path, monkeypatch, display_dir, stand_in_desktop):
    """move takes a running browser onto the desktop and back, keeping its
    name, port, cookies and owner, and leaves no snapshot behind."""
    import base64

    import chrome_agent.registry as registry
    from chrome_agent import snapshot
    from chrome_agent.cdp_client import CDPClient, get_ws_url

    monkeypatch.setattr(registry, "REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CHROME_AGENT_SNAPSHOT_KEY", base64.b64encode(os.urandom(32)).decode())
    owner = {"kind": "process", "pid": os.getpid(), "start": None, "pidns": None}

    info = asyncio.run(launch_browser(
        display="virtual", owner=owner, instance_name="vd-move-01", working_dir=str(tmp_path),
    ))
    try:
        async def set_cookie():
            async with CDPClient(ws_url=get_ws_url(port=info.port, target_type="browser")) as cdp:
                await cdp.send(method="Storage.setCookies", params={"cookies": [
                    {"name": "sid", "value": "kept", "domain": "example.test", "path": "/"},
                ]})

        async def cookies():
            async with CDPClient(ws_url=get_ws_url(port=info.port, target_type="browser")) as cdp:
                return {c["name"]: c["value"] for c in (await cdp.send(method="Storage.getCookies"))["cookies"]}

        asyncio.run(set_cookie())

        report = snapshot.move_instance("vd-move-01", "desktop")
        assert (report["name"], report["port"]) == ("vd-move-01", info.port)
        assert _wait_for_window(stand_in_desktop, report["pid"]) >= 1
        assert browser_placements([info.port])[info.port]["kind"] == "desktop"
        assert asyncio.run(cookies())["sid"] == "kept"
        assert lookup(instance_name="vd-move-01").owner == owner
        assert snapshot.list_versions() == []

        report = snapshot.move_instance("vd-move-01", "virtual")
        assert report["display"] and report["display"] != stand_in_desktop
        assert _wait_for_window(report["display"], report["pid"]) >= 1
        assert _visible_windows(stand_in_desktop, report["pid"]) == 0
        assert lookup(instance_name="vd-move-01").owner == owner

        with pytest.raises(snapshot.SnapshotError, match="already on"):
            snapshot.move_instance("vd-move-01", "virtual")
    finally:
        stop(instance_name="vd-move-01")


# -- restore: the same placement and ownership rule as launch ----------------

@pytest.fixture
def snapshots(tmp_path, monkeypatch, display_dir, stand_in_desktop):
    """A private registry, snapshot store and key; DISPLAY is the stand-in."""
    import base64

    import chrome_agent.registry as registry

    monkeypatch.setattr(registry, "REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CHROME_AGENT_SNAPSHOT_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.delenv("CHROME_AGENT_DISPLAY", raising=False)
    names = []
    yield names
    for name in names:
        try:
            stop(instance_name=name)
        except Exception:
            pass


def _as_caller(monkeypatch, owner):
    """Make the CLI see an agent session owned by ``owner`` (a record), or,
    with None, a person at their own terminal."""
    monkeypatch.setattr("chrome_agent.owner.is_agent_session", lambda: owner is not None)
    monkeypatch.setattr("chrome_agent.owner.has_terminal", lambda: owner is None)
    monkeypatch.setattr("chrome_agent.owner.find_owner", lambda: owner)


def _saved(tmp_path, names, name, **launch):
    """Launch ``name``, save it with --stop, and return nothing: the snapshot
    is filed under its name in the private store."""
    from chrome_agent import snapshot

    workdir = tmp_path / name
    workdir.mkdir(exist_ok=True)
    asyncio.run(launch_browser(instance_name=name, working_dir=str(workdir), **launch))
    names.append(name)
    snapshot.save_instance(snapshot.plan_save(name), stop=True)


def _restore(*args):
    from chrome_agent import cli

    cli._run_restore(args=list(args))


def _pid_of(port: int) -> int:
    import chrome_agent.registry as registry

    for entry in registry._load_registry(registry.REGISTRY_PATH).values():
        if entry["port"] == port:
            return entry["pid"]
    raise AssertionError(f"nothing registered on port {port}")


def test_agent_restore_of_a_desktop_snapshot_goes_virtual_and_ends_with_the_agent(
    tmp_path, monkeypatch, snapshots, stand_in_desktop,
):
    """A snapshot saved on the desktop, restored by an agent, comes back on
    the managed virtual display -- not the desktop -- owned by the agent's
    session, and is stopped when that session ends."""
    from chrome_agent import owner as owner_mod

    _saved(tmp_path, snapshots, "rs-desk-01", display="desktop")
    agent = subprocess.Popen(["sleep", "600"])
    try:
        _as_caller(monkeypatch, owner_mod._record(agent.pid, "claude-code"))
        _restore("rs-desk-01")

        info = lookup(instance_name="rs-desk-01")
        placement = browser_placements([info.port])[info.port]
        assert placement["kind"] == "virtual" and placement.get("managed")
        pid = _pid_of(info.port)
        assert _wait_for_window(placement["display"], pid) >= 1
        assert _visible_windows(stand_in_desktop, pid) == 0
        assert info.owner["pid"] == agent.pid
    finally:
        agent.terminate()
        agent.wait()
    from chrome_agent.registry import _port_is_listening
    from chrome_agent.supervisor import OWNER_CHECK_INTERVAL

    deadline = time.monotonic() + OWNER_CHECK_INTERVAL * 4
    while _port_is_listening(info.port) and time.monotonic() < deadline:
        time.sleep(0.25)
    assert not _port_is_listening(info.port), "an agent's restored browser ends with the agent"


def test_agent_restore_display_desktop_keep(tmp_path, monkeypatch, snapshots, stand_in_desktop):
    """--display desktop puts an agent's restore on the screen; --keep leaves
    it without an owner."""
    from chrome_agent import owner as owner_mod

    _saved(tmp_path, snapshots, "rs-keep-01", display="desktop")
    _as_caller(monkeypatch, owner_mod._record(os.getpid(), "claude-code"))
    _restore("rs-keep-01", "--display", "desktop", "--keep")

    info = lookup(instance_name="rs-keep-01")
    assert browser_placements([info.port])[info.port]["kind"] == "desktop"
    assert _wait_for_window(stand_in_desktop, _pid_of(info.port)) >= 1
    assert info.owner is None


def test_person_restores_where_saved_and_agent_restores_virtual(
    tmp_path, monkeypatch, snapshots, stand_in_desktop,
):
    """A person gets a desktop snapshot back on the desktop and a snapshot of
    a particular Xvfb back on that Xvfb, with no owner. An agent restoring the
    same Xvfb snapshot gets the managed display; the recorded number plays no
    part."""
    from chrome_agent import owner as owner_mod

    _saved(tmp_path, snapshots, "rs-person-01", display="desktop")

    # A virtual display chrome-agent does not manage, as someone started by hand.
    number = next(n for n in range(150, 170) if vd._number_free(n))
    hand = subprocess.Popen(["Xvfb", f":{number}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not display_running(f":{number}") and time.monotonic() < deadline:
            time.sleep(0.05)
        monkeypatch.setenv("DISPLAY", f":{number}")
        _saved(tmp_path, snapshots, "rs-hand-01", display="desktop")  # i.e. the inherited :number
        monkeypatch.setenv("DISPLAY", stand_in_desktop)

        _as_caller(monkeypatch, None)
        _restore("rs-person-01")
        _restore("rs-hand-01", "--any-port")  # both were saved on the first free port
        person = lookup(instance_name="rs-person-01")
        hand_info = lookup(instance_name="rs-hand-01")
        placements = browser_placements([person.port, hand_info.port])
        assert placements[person.port] == {"kind": "desktop", "display": stand_in_desktop}
        assert placements[hand_info.port]["display"] == f":{number}"
        assert person.owner is None and hand_info.owner is None

        stop(instance_name="rs-hand-01")
        _as_caller(monkeypatch, owner_mod._record(os.getpid(), "claude-code"))
        _restore("rs-hand-01", "--any-port")
        again = lookup(instance_name="rs-hand-01")
        placement = browser_placements([again.port])[again.port]
        assert placement.get("managed") and placement["display"] != f":{number}"
        assert again.owner["pid"] == os.getpid()
    finally:
        for name in ("rs-hand-01",):
            try:
                stop(instance_name=name)
            except Exception:
                pass
        hand.terminate()
        hand.wait(timeout=10)


def test_agent_restore_all_and_here(tmp_path, monkeypatch, snapshots, stand_in_desktop):
    """restore --all and bare restore (--here) follow the same rule; a
    headless snapshot stays headless but is owned all the same."""
    from chrome_agent import cli
    from chrome_agent import owner as owner_mod

    for name, launch in (("rs-all-01", {"display": "desktop"}), ("rs-all-02", {"headless": True})):
        workdir = tmp_path / "batch"
        workdir.mkdir(exist_ok=True)
        asyncio.run(launch_browser(instance_name=name, working_dir=str(workdir), **launch))
        snapshots.append(name)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    cli._run_save(args=["--all", "--stop"])

    record = owner_mod._record(os.getpid(), "claude-code")
    _as_caller(monkeypatch, record)
    _restore("--all")
    first, second = lookup(instance_name="rs-all-01"), lookup(instance_name="rs-all-02")
    placements = browser_placements([first.port, second.port])
    assert placements[first.port].get("managed")
    assert placements[second.port] == {"kind": "headless"}
    assert first.owner == record and second.owner == record
    assert _visible_windows(stand_in_desktop, _pid_of(first.port)) == 0

    stop(instance_name="rs-all-01")
    stop(instance_name="rs-all-02")
    monkeypatch.chdir(tmp_path / "batch")
    _restore()  # bare: everything launched from here
    first = lookup(instance_name="rs-all-01")
    assert browser_placements([first.port])[first.port].get("managed")
    assert first.owner == record


def test_restore_display_default_follows_the_caller(monkeypatch):
    from chrome_agent import cli

    monkeypatch.delenv("CHROME_AGENT_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr("chrome_agent.desktop.virtual_display_server", lambda d: None)
    monkeypatch.setattr("chrome_agent.owner.is_agent_session", lambda: True)
    assert cli._restore_display() == "virtual"
    monkeypatch.setattr("chrome_agent.owner.is_agent_session", lambda: False)
    monkeypatch.setattr("chrome_agent.owner.has_terminal", lambda: False)
    assert cli._restore_display() == "virtual"
    monkeypatch.setattr("chrome_agent.owner.has_terminal", lambda: True)
    assert cli._restore_display() is None  # where it was saved
    monkeypatch.setenv("CHROME_AGENT_DISPLAY", "virtual")
    assert cli._restore_display() == "virtual"


ACQUIRE_AND_HANG = """
import sys, chrome_agent.virtual_display as vd
vd.STATE_DIR = sys.argv[1]
vd._read_record = lambda display: None  # the launch never sees its display ready: it waits in _start (the keeper, its own process, does)
vd.FIRST_DISPLAY = vd.LAST_DISPLAY = int(sys.argv[2])
vd.acquire_display()
"""


def test_a_launcher_killed_while_xvfb_starts_leaves_a_display_its_keeper_removes(display_dir):
    """Before: the record and the keeper came only once the server answered, so a launcher killed in between (its
    group killed, as Codex ends a command) left a detached Xvfb that nothing recorded or would ever stop."""
    number = next(n for n in range(150, 170) if vd._number_free(n))
    display = f":{number}"
    child = subprocess.Popen([sys.executable, "-c", ACQUIRE_AND_HANG, str(display_dir), str(number)],
                             start_new_session=True, env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (os.path.exists(vd._record_path(display)) and display_running(display)):
            time.sleep(0.05)
        assert os.path.exists(vd._record_path(display)) and display_running(display)
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=10)
    assert vd.is_managed(display) and vd._keeper_pids(display)  # recorded, with its keeper, after the launcher died
    _expire_claim(display)
    deadline = time.monotonic() + vd.CHECK_INTERVAL * 6
    while display_running(display) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not display_running(display)


# ---- A keeper owns one server; startup publishes only a ready display ----

def _sleeper():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    from chrome_agent.utils import process_start_time
    for _ in range(50):
        if process_start_time(pid=p.pid):
            break
        time.sleep(0.02)
    return p, {"display": ":151", "pid": p.pid, "start": process_start_time(pid=p.pid), "argv": ["Xvfb"], "ready": True}


def test_a_keeper_never_touches_a_server_that_took_its_number_later(display_dir, monkeypatch):
    import threading
    monkeypatch.setattr(vd, "CHECK_INTERVAL", 0.1)
    old, mine = _sleeper()
    new, theirs = _sleeper()
    try:
        vd._write_record(":151", mine)
        t = threading.Thread(target=vd.keep, args=(":151", mine), daemon=True)
        t.start()
        vd._write_record(":151", theirs)  # another server took :151, recorded, claimed, with its log
        vd.claim(":151")
        log = os.path.join(str(display_dir), "151.log")
        open(log, "w").close()
        t.join(timeout=5)
        assert not t.is_alive()
        assert vd._read_record(":151")["pid"] == new.pid and os.path.exists(vd._claim_path(":151")) and os.path.exists(log)
        assert new.poll() is None
    finally:
        for p in (old, new):
            p.kill(); p.wait()


def test_a_pending_display_is_never_handed_out(display_dir, monkeypatch):
    p, rec = _sleeper()
    try:
        vd._write_record(":151", dict(rec, ready=False))
        monkeypatch.setattr(vd, "_server_alive", lambda r: True)
        monkeypatch.setattr(vd, "_start", lambda n: None)
        monkeypatch.setattr(vd, "_number_free", lambda n: True)
        with pytest.raises(vd.VirtualDisplayError):
            vd.acquire_display()
    finally:
        os.remove(vd._record_path(":151"))
        p.kill(); p.wait()


def test_a_failed_xvfb_start_publishes_no_numbered_files(display_dir, monkeypatch):
    monkeypatch.setattr(vd.shutil, "which", lambda name: "/bin/false")
    vd.start_and_keep(":152")
    assert list(display_dir.iterdir()) == []


def test_keeper_waits_until_it_has_entered_its_own_systemd_scope(monkeypatch):
    pid = os.getpid()
    unit = f"chrome-agent-display-152-{pid}.scope"
    checks = iter(["0::/app.slice/launching.service\n", f"0::/app.slice/{unit}\n"])
    requests = []
    with monkeypatch.context() as m:
        m.setattr(vd, "_keeper_scope_skip_reason", lambda: None)
        m.setattr(Path, "read_text", lambda _: next(checks))
        m.setattr(vd.subprocess, "run", lambda argv, **kwargs: requests.append(argv))
        assert vd._scope_keeper(":152") is None
    request, = requests
    assert request[7:13] == ["StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", "3", "PIDs"]
    assert request[13:16] == ["au", "1", str(pid)]
    assert next(checks, None) is None


@pytest.mark.parametrize(("command", "reason"), [
    (None, "busctl is unavailable"),
    ("exit 1", "systemd scope request failed"),
    ("printf 'request refused: \\377\\n' >&2; exit 1", "systemd scope request failed"),
    ("exec /bin/sleep 10", "systemd scope request timed out"),
])
def test_scope_keeper_falls_back_when_scope_command_fails(tmp_path, monkeypatch, command, reason):
    if command:
        script = tmp_path / "busctl"
        script.write_text(f"#!/bin/sh\n{command}\n")
        script.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(vd, "_keeper_scope_skip_reason", lambda: None)
    monkeypatch.setattr(vd, "SCOPE_TIMEOUT", 0.1)
    assert vd._scope_keeper(":152") == reason


def test_keeper_scope_falls_back_after_unexpected_preflight_exception(monkeypatch):
    def broken_preflight():
        raise RuntimeError("unexpected preflight error")

    monkeypatch.setattr(vd, "_keeper_scope_skip_reason", broken_preflight)
    assert vd._scope_keeper(":152") == "unexpected systemd scope setup error (RuntimeError)"


@pytest.mark.parametrize(("same_namespace", "unit", "has_bus", "reason"), [
    (False, "job.service", True, "host mount or network namespace unavailable"),
    (True, "terminal.scope", True, "the launcher is outside a systemd user service"),
    (True, "job.service", False, "systemd user bus unavailable"),
    (True, "job.service", True, None),
])
def test_keeper_scope_eligibility(monkeypatch, same_namespace, unit, has_bus, reason):
    monkeypatch.setattr(vd, "_can_prune_shared_state", lambda: True)
    host = {"mnt": "mnt:[4026531832]", "net": "net:[4026531833]"}
    monkeypatch.setattr(vd.os, "readlink", lambda path: host[path.rsplit("/", 1)[-1]] if same_namespace else "isolated")
    monkeypatch.setattr(Path, "is_socket", lambda path: path.name != "bus" or has_bus)
    monkeypatch.setattr(Path, "read_text", lambda _: f"0::/user@{os.getuid()}.service/app.slice/{unit}\n")
    assert vd._keeper_scope_skip_reason() == reason


@pytest.mark.parametrize("damaged", [None, b"{broken", b"\xff"])
@pytest.mark.parametrize("peer_repaired", [False, True])
def test_keeper_repairs_missing_or_unreadable_metadata(display_dir, monkeypatch, damaged, peer_repaired):
    display = ":151"
    mine = {"display": display, "pid": 123, "start": "456", "ready": True}
    display_dir.mkdir(exist_ok=True)
    path = display_dir / "151.json"
    if damaged is not None:
        path.write_bytes(damaged)
    read_record = vd._read_record
    reads = 0

    def read(display):
        nonlocal reads
        reads += 1
        if reads == 2 and peer_repaired:
            vd._write_record(display, mine)
        return read_record(display)

    class EndOfPoll(Exception):
        pass

    def end_of_poll(seconds):
        raise EndOfPoll

    with monkeypatch.context() as m:
        m.setattr(vd, "_read_record", read)
        m.setattr(vd, "_server_alive", lambda record: record == mine)
        m.setattr(vd.os, "kill", lambda *args: pytest.fail("metadata recovery must not signal Xvfb"))
        m.setattr(vd.time, "sleep", end_of_poll)
        with pytest.raises(EndOfPoll):
            vd.keep(display, mine)
    assert vd._read_record(display) == mine


def test_keeper_requires_two_zero_client_counts(display_dir, monkeypatch):
    display = ":151"
    mine = {"display": display, "pid": 123, "start": "456"}
    vd._write_record(display, mine)
    answers = iter([0, 1, None, 0, 0])
    observed = []

    def count(display):
        observed.append(next(answers))
        return observed[-1]

    stopped = []
    with monkeypatch.context() as m:
        m.setattr(vd, "_server_alive", lambda record: record == mine)
        m.setattr(vd, "_serves_display", lambda *args: True)
        m.setattr(vd, "_client_count", count)
        m.setattr(vd.time, "sleep", lambda seconds: None)
        m.setattr(vd, "stop_display", lambda display, *, expected: stopped.append(expected))
        vd.keep(display, mine)
    assert observed == [0, 1, None, 0, 0]
    assert stopped == [mine]
    audit = (display_dir / "keeper-stops.log").read_text()
    assert "display=:151 xvfb=123 idle shutdown, no recent claim, listener verified" in audit
    assert audit.count("X-Resource reported zero clients") == 2


@pytest.mark.parametrize("registered", [False, True])
def test_keeper_fallback_has_a_grace_period_and_protects_registered_browsers(
    display_dir, monkeypatch, registered,
):
    display = ":151"
    mine = {"display": display, "pid": 123, "start": "456"}
    vd._write_record(display, mine)
    elapsed = 0
    stopped = []

    class EndOfPoll(Exception):
        pass

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed > vd.CLIENT_QUERY_GRACE + 2 * vd.CHECK_INTERVAL:
            raise EndOfPoll

    with monkeypatch.context() as m:
        m.setattr(vd, "_server_alive", lambda record: record == mine)
        m.setattr(vd, "_serves_display", lambda *args: True)
        m.setattr(vd, "_client_count", lambda display: None)
        m.setattr(vd, "_no_registered_browser", lambda display: not registered)
        m.setattr(vd, "display_users", lambda *args, **kwargs: [])
        m.setattr(vd.time, "monotonic", lambda: elapsed)
        m.setattr(vd.time, "sleep", advance)
        m.setattr(vd, "stop_display", lambda display, *, expected: stopped.append(elapsed))
        if registered:
            with pytest.raises(EndOfPoll):
                vd.keep(display, mine)
        else:
            vd.keep(display, mine)
    assert stopped == ([] if registered else [vd.CLIENT_QUERY_GRACE + vd.CHECK_INTERVAL])
    audit = display_dir / "keeper-stops.log"
    if registered:
        assert not audit.exists()
    else:
        assert audit.read_text().count("X-Resource inconclusive for 120s, no registry entry or DISPLAY process") == 2


def _legacy_idle_control(source, display, record, claimed_at, assert_live):
    """Run the 0.10.4 decision on the live fixture display without its stop action."""
    spec = importlib.util.spec_from_file_location("chrome_agent.legacy_virtual_display", source)
    assert spec is not None and spec.loader is not None
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    legacy.STATE_DIR = vd.STATE_DIR
    assert legacy._claimed_recently(display)
    assert legacy.CLAIM_GRACE == vd.CLAIM_GRACE
    scan = legacy.display_users
    read_record = legacy._read_record
    samples = []
    stops = []

    def scan_display(number, exclude):
        users = scan(number, exclude)
        samples.append((time.monotonic() - claimed_at, users))
        return users

    def sleep_between_checks(seconds):
        assert_live()
        assert time.monotonic() - claimed_at < legacy.CLAIM_GRACE + 4 * legacy.CHECK_INTERVAL
        time.sleep(seconds)

    def read_unchanged_record(number):
        current = read_record(number)
        assert current == record  # Never enter the old keeper's missing-record signal path.
        return current

    legacy.display_users = scan_display
    legacy.time = SimpleNamespace(time=time.time, sleep=sleep_between_checks)
    legacy._read_record = read_unchanged_record
    legacy.stop_display = stops.append
    legacy.keep(display, record)
    assert stops == [display]
    assert [users for _, users in samples] == [[], []]
    print(f"0.10.4 requested shutdown of {display} after two empty environment scans: {samples}")


@pytest.mark.skipif(os.environ.get("CHROME_AGENT_CHECK_ENVLESS_X_CLIENT") != "1",
                    reason="manual sealed check covering the full display claim grace")
def test_keeper_retains_x_client_without_display_environment(display_dir):
    display = vd.acquire_display()
    claimed_at = time.monotonic()
    record = vd._read_record(display)
    assert record is not None
    audit = display_dir / "keeper-stops.log"
    env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
    script = """
import sys
from Xlib.display import Display

connection = Display(sys.argv[1])
connection.sync()
print("connected", flush=True)
sys.stdin.read()
connection.close()
"""
    with subprocess.Popen([sys.executable, "-c", script, display], env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        assert select.select([client.stdout], [], [], 10)[0], "X client did not connect"
        assert client.stdout.readline().strip() == "connected"
        assert not any(value.startswith(b"DISPLAY=") for value in
                       Path(f"/proc/{client.pid}/environ").read_bytes().split(b"\0"))

        def assert_live():
            assert client.poll() is None
            assert vd._read_record(display) == record
            assert vd._serves_display(display, record["pid"])
            assert vd._query_client_count(display) > 0
            assert not vd.display_users(display)
            assert not audit.exists() or not audit.read_text()

        assert_live()
        if source := os.environ.get("CHROME_AGENT_0_10_4_DISPLAY_SOURCE"):
            _legacy_idle_control(source, display, record, claimed_at, assert_live)

        deadline = claimed_at + vd.CLAIM_GRACE + 35
        while time.monotonic() < deadline:
            assert_live()
            time.sleep(1)
        assert_live()
        assert not vd._claimed_recently(display)
        print(f"New keeper retained Xvfb {record['pid']} and client {client.pid} on {display} "
              "for 35 seconds past claim grace with no shutdown audit")
        client.stdin.close()
        assert client.wait(timeout=5) == 0

    deadline = time.monotonic() + 12
    while vd._server_alive(record) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not vd._server_alive(record)
    assert not display_running(display)
    line, = audit.read_text().splitlines()
    assert f"display={display} xvfb={record['pid']} idle shutdown" in line
    assert line.count("X-Resource reported zero clients") == 2
    print(line)


# ---- 21 Dec 2026: a screen started without a key let every account of the computer see and operate the browsers on it ----

def _greeting(display: str) -> str:
    """What the X server answers a caller who shows no key."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(f"/tmp/.X11-unix/X{vd._number(display)}")
        s.sendall(struct.pack("<BxHHHHxx", 0x6C, 11, 0, 0, 0))
        return "in" if s.recv(8)[:1] == b"\x01" else "refused"


def _who_may_enter(display: str) -> tuple:
    from Xlib.display import Display
    server = Display(display)
    try:
        answer = server.list_hosts()
        return bool(answer.mode), [(h.family, bytes(h.name)) for h in answer.hosts]
    finally:
        server.close()


def test_a_new_screen_admits_its_own_account_and_nobody_else(display_dir):
    display = vd.acquire_display()
    only_me = (True, [(5, f"localuser\0#{os.getuid()}".encode())])
    for _ in range(3):  # each look is a last visitor leaving: a server that resets then forgets the rule
        assert _who_may_enter(display) == only_me
        time.sleep(0.3)
    assert _greeting(display) == "in"
    key = os.path.join(str(display_dir), f"{vd._number(display)}.key")
    assert os.stat(key).st_mode & 0o777 == 0o600
    vd.stop_display(display)
    assert not os.path.exists(key)


def test_without_the_rule_the_key_alone_keeps_everyone_out(display_dir, monkeypatch):
    """So another account, whom the rule does not name, is refused; and a screen that cannot be set is not handed out."""
    seen = []
    monkeypatch.setattr(vd, "START_TIMEOUT", 1.0)
    monkeypatch.setattr(vd, "admit_own_account", lambda display, key: seen.append(_greeting(display)))
    vd.start_and_keep(":153")
    assert seen and set(seen) == {"refused"}
    assert vd._read_record(":153") is None and not display_running(":153")


def test_an_open_screen_of_an_older_version_is_not_handed_out(display_dir, monkeypatch):
    p, rec = _sleeper()
    try:
        vd._write_record(":151", rec)
        monkeypatch.setattr(vd, "_server_alive", lambda r: True)
        monkeypatch.setattr(vd, "_start", lambda n: None)
        with pytest.raises(vd.VirtualDisplayError):
            vd.acquire_display()
    finally:
        os.remove(vd._record_path(":151"))
        p.kill(); p.wait()


# ---- review of ca97559 ----

def test_an_agent_on_an_open_screen_of_an_older_version_gets_a_new_one(display_dir, monkeypatch):
    from chrome_agent import cli, desktop, owner

    p, rec = _sleeper()
    monkeypatch.setattr(owner, "is_agent_session", lambda: True)
    monkeypatch.setattr(desktop, "virtual_display_server", lambda display: ["Xvfb", display])
    monkeypatch.delenv("CHROME_AGENT_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":151")
    try:
        os.makedirs(display_dir, exist_ok=True)
        assert cli._default_display() == "desktop"  # a screen the agent brought itself: kept
        vd._write_record(":151", rec)
        assert cli._default_display() == "virtual" and cli._restore_display() == "virtual"
        vd._write_record(":151", dict(rec, argv=["Xvfb", ":151", "-auth", "k"]))
        assert cli._default_display() == "desktop"
    finally:
        os.remove(vd._record_path(":151"))
        p.kill(); p.wait()


def test_a_server_that_takes_no_notice_of_the_key_or_the_rule_is_not_handed_out(display_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(vd, "START_TIMEOUT", 1.0)
    real = shutil.which("Xvfb")
    keyless = tmp_path / "Xvfb"  # the key left out: it lets everybody in
    keyless.write_text(f'#!/bin/bash\na=()\nwhile [ $# -gt 0 ]; do if [ "$1" = -auth ]; then shift 2; else a+=("$1"); shift; fi; done\nexec {real} "${{a[@]}}"\n')
    keyless.chmod(0o755)
    asked, enters = [], vd._enters_without_key
    monkeypatch.setattr(vd, "_enters_without_key", lambda display: asked.append((display, enters(display))) or asked[-1][1])
    which = shutil.which
    monkeypatch.setattr(vd.shutil, "which", lambda name: str(keyless) if name == "Xvfb" else which(name))
    vd.start_and_keep(":154")
    assert vd._read_record(":154") is None and not display_running(":154")
    monkeypatch.setattr(vd.shutil, "which", which)
    from Xlib.display import Display
    monkeypatch.setattr(Display, "change_hosts", lambda self, *a, **k: None)  # the rule is not taken, and no error is seen
    vd.start_and_keep(":155")
    assert vd._read_record(":155") is None and not display_running(":155")
    assert (":154", True) in asked and (":154", False) not in asked  # it answered, and let everybody in
    assert (":155", False) in asked and (":155", True) not in asked  # it answered, and kept us out


def test_a_screen_that_ends_while_one_is_looked_for_does_not_stop_the_launch(display_dir, monkeypatch):
    p, rec = _sleeper()
    try:
        vd._write_record(":151", dict(rec, argv=["Xvfb", ":151", "-auth", "k"]))
        looks, all_of_them = [], vd.managed_displays
        monkeypatch.setattr(vd, "managed_displays", lambda: looks.append(1) or (all_of_them() if len(looks) == 1 else {}))
        monkeypatch.setattr(vd, "_keeper_pids", lambda display: [1])
        assert vd.acquire_display() == ":151" and len(looks) == 1
    finally:
        vd._forget(":151")
        p.kill(); p.wait()


def test_a_saved_command_of_ours_is_never_started_again(tmp_path):
    import json
    from types import SimpleNamespace

    from chrome_agent import snapshot

    ours = ["/usr/bin/Xvfb", *vd._options(":101", "1x1x24", "/elsewhere/101.key")]
    theirs = ["/usr/bin/Xvfb", ":95", "-auth", "/home/me/95.key"]
    key = os.urandom(32)
    for server, managed in ((ours, True), (theirs, None)):
        state = {"launch": {"virtual_display": {"display": server[1], "server": server}}}
        (tmp_path / "state.enc").write_bytes(snapshot.encrypt_bytes(json.dumps(state).encode(), key))
        got = snapshot.read_state(SimpleNamespace(path=str(tmp_path)), key)
        assert got["launch"]["virtual_display"].get("managed") is managed


def test_a_browser_of_another_account_on_the_same_port_is_not_taken_for_ours(monkeypatch):
    from chrome_agent import desktop, snapshot

    monkeypatch.setattr(desktop.os, "listdir", lambda path: ["41", "42"])
    monkeypatch.setattr(desktop, "_read_argv", lambda pid: ["chrome", "--remote-debugging-port=9222"])
    monkeypatch.setattr(desktop, "runs_beside_us", lambda pid: pid == "42")
    monkeypatch.setattr(desktop, "process_display", lambda pid: {42: ":7"}.get(pid))
    monkeypatch.setattr(snapshot, "runs_beside_us", lambda pid: pid == "42")
    monkeypatch.setattr(snapshot, "_chrome_tokens", lambda pid: ["chrome", "--remote-debugging-port=9222"])
    assert desktop.browser_placements([9222]) == {9222: {"kind": "desktop", "display": ":7"}}
    assert snapshot._chrome_main_pid(9222) == 42


def test_the_launch_default_and_a_snapshot_need_nothing_of_linux(tmp_path, monkeypatch):
    import json
    import sys
    from types import SimpleNamespace

    from chrome_agent import cli, snapshot

    monkeypatch.setitem(sys.modules, "chrome_agent.virtual_display", None)  # its import fails, as on Windows
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("CHROME_AGENT_DISPLAY", raising=False)
    assert cli._default_display() == "desktop"
    key = os.urandom(32)
    (tmp_path / "state.enc").write_bytes(snapshot.encrypt_bytes(json.dumps({"launch": {"headless": True}}).encode(), key))
    assert snapshot.read_state(SimpleNamespace(path=str(tmp_path)), key)["launch"] == {"headless": True}


def test_a_browser_in_a_container_with_the_same_port_is_not_taken_for_ours(tmp_path):
    """A real process of this account on a network of its own, as in a container, and one beside us, both naming one port."""
    from chrome_agent import desktop, snapshot

    port = 59222
    stand_in = tmp_path / "browser"  # a script, so that only the stand-in itself names the port
    stand_in.write_text(f"#!/bin/bash\nexec -a 'chrome --remote-debugging-port={port}' sleep 60\n")
    stand_in.chmod(0o755)
    ways = (["unshare", "-Urn"], ["bwrap", "--dev-bind", "/", "/", "--unshare-net", "--die-with-parent"])
    own_network = next((w for w in ways if shutil.which(w[0]) and subprocess.run([*w, "true"], capture_output=True).returncode == 0), None)
    if own_network is None:
        pytest.skip("this computer does not let an account make a network of its own")

    def listed():
        return [e for e in os.listdir("/proc") if e.isdigit()
                and f"--remote-debugging-port={port}" in " ".join(desktop._read_argv(e)).split()]

    inside = subprocess.Popen([*own_network, str(stand_in)], env={**os.environ, "DISPLAY": ":7"})
    beside = None
    try:
        deadline = time.monotonic() + 10
        while not listed() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert listed()
        assert snapshot._chrome_main_pid(port) is None and desktop.browser_placements([port]) == {}
        beside = subprocess.Popen([str(stand_in)], env={**os.environ, "DISPLAY": ":8"})
        while str(beside.pid) not in listed() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert snapshot._chrome_main_pid(port) == beside.pid
        assert desktop.browser_placements([port])[port]["display"] == ":8"
    finally:
        for process in filter(None, (inside, beside)):
            process.kill()
            process.wait()


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_nothing_that_runs_in_a_container_is_counted_watched_or_ended_as_ours(tmp_path, monkeypatch):
    """Real processes of this account on a network of their own: a browser on the profile of an entry of ours whose port another
    browser here now holds, its supervisor and an observer. Only the browser here counts."""
    import json
    import shlex

    from chrome_agent import cdp_client, desktop, registry, snapshot, unregistered

    port, profile = 59223, str(tmp_path / "session-old")
    ways = (["unshare", "-Urn"], ["bwrap", "--dev-bind", "/", "/", "--unshare-net", "--die-with-parent"])
    own_network = next((w for w in ways if shutil.which(w[0]) and subprocess.run([*w, "true"], capture_output=True).returncode == 0), None)
    if own_network is None:
        pytest.skip("this computer does not let an account make a network of its own")
    wait = [sys.executable, "-c", "import time; time.sleep(60)"]
    browser = [*wait, f"--remote-debugging-port={port}", f"--user-data-dir={profile}"]
    supervisor = [*wait, "chrome_agent.supervisor", str(port), "old", str(tmp_path / "r.json"), "0", profile]
    observer = [*wait, "attach", "old", "+Page.loadEventFired"]
    here = [*wait, f"--remote-debugging-port={port}", f"--user-data-dir={tmp_path / 'session-new'}"]
    monkeypatch.setattr(snapshot, "_is_attach_argv", lambda argv: argv.index("attach") if "attach" in argv else None)
    listed = lambda argv: [e for e in os.listdir("/proc") if e.isdigit() and desktop._read_argv(e) == argv]  # noqa: E731
    running = []
    for n, argv in enumerate((browser, supervisor, observer)):  # each from a script, so that the sandbox around it does not name them too
        (tmp_path / f"start{n}").write_text("#!/bin/sh\nexec " + shlex.join(argv) + "\n")
        (tmp_path / f"start{n}").chmod(0o755)
        running.append(subprocess.Popen([*own_network, str(tmp_path / f"start{n}")]))
    try:
        deadline = time.monotonic() + 10
        while not all(map(listed, (browser, supervisor, observer))) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert all(map(listed, (browser, supervisor, observer)))
        found = lambda: unregistered.find_unregistered([str(tmp_path / "none.json")], session_root=str(tmp_path), min_age=0)  # noqa: E731
        assert found() == [] and not {s["pid"] for s in unregistered._supervisor_processes()} & set(map(int, listed(supervisor)))
        assert registry._cdp_port_claimants(port) == set()
        assert not snapshot._attach_running(observer[observer.index("attach"):]) and not snapshot._process_running(observer)

        running.append(subprocess.Popen(here))
        while not listed(here) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert registry._cdp_port_claimants(port) == {str(tmp_path / "session-new")}
        entry = tmp_path / "registry.json"
        entry.write_text(json.dumps({"old": {"pid": 2 ** 22 - 1, "port": port, "user_data_dir": profile}}))
        monkeypatch.setattr(registry, "_port_is_listening", lambda port: True)
        monkeypatch.setattr(cdp_client, "get_ws_url", lambda **k: pytest.fail("it speaks to the browser here"))
        assert "already dead" in registry.stop("old", registry_path=str(entry))
        assert [b.pid for b in found()] == [running[-1].pid]
    finally:
        for process in running:
            process.kill()
            process.wait()


def test_a_screen_in_a_container_is_not_the_screen_of_that_number_here(monkeypatch):
    from chrome_agent import desktop

    monkeypatch.setattr(desktop.os, "listdir", lambda path: ["41", "42"])
    monkeypatch.setattr(desktop, "_read_argv", lambda pid: ["Xvfb", ":95"] if pid == "42" else ["chrome", "--remote-debugging-port=59224"])
    monkeypatch.setattr(desktop, "process_display", lambda pid: ":95")
    for beside, kind in (({"41"}, "desktop"), ({"41", "42"}, "virtual")):
        monkeypatch.setattr(desktop, "runs_beside_us", lambda pid, beside=beside: pid in beside)
        assert desktop.browser_placements([59224])[59224]["kind"] == kind
        assert (desktop.virtual_display_server(":95") is not None) == (kind == "virtual")


def test_a_snapshot_with_a_screen_is_read_where_there_are_no_file_locks(tmp_path, monkeypatch):
    """As on Windows, which has no fcntl: `restore --display desktop` of a session saved on Linux."""
    import json
    from types import SimpleNamespace

    from chrome_agent import snapshot

    state, key = {"launch": {"virtual_display": {"display": ":95", "server": ["Xvfb", ":95"]}}}, os.urandom(32)
    (tmp_path / "state.enc").write_bytes(snapshot.encrypt_bytes(json.dumps(state).encode(), key))
    monkeypatch.delitem(sys.modules, "chrome_agent.virtual_display")
    monkeypatch.setitem(sys.modules, "fcntl", None)
    assert snapshot.read_state(SimpleNamespace(path=str(tmp_path)), key) == state


def test_our_own_browser_that_hides_its_network_is_kept(tmp_path):
    """A process of this account may hide itself in /proc (it is then root's there). It may be our browser: stop must ask it
    to close, not call it dead."""
    from chrome_agent import registry
    child_code = ("import ctypes, socket, sys\n"
                  "with socket.socket(fileno=int(sys.argv[1])):\n"
                  "    assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0\n"
                  "    print('ready', flush=True); input()\n")
    profile = tmp_path / "profile"
    profile.mkdir()
    gone = subprocess.Popen(["true"])
    gone.wait()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port, fd = listener.getsockname()[1], listener.fileno()
        child = subprocess.Popen([sys.executable, "-c", child_code, str(fd), f"--remote-debugging-port={port}", f"--user-data-dir={profile}"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, pass_fds=(fd,))
    try:
        assert child.stdout.readline().strip() == "ready"
        try:
            os.readlink(f"/proc/{child.pid}/ns/net")
            pytest.skip("this account may look into every process")
        except PermissionError:
            pass
        entry = tmp_path / "registry.json"
        entry.write_text(json.dumps({"demo": {"port": port, "pid": gone.pid, "user_data_dir": str(profile)}}))
        assert registry._cdp_port_claimants(port) == {str(profile)}
        assert registry.lookup("demo", registry_path=str(entry)).alive
        assert "already dead" not in registry.stop("demo", registry_path=str(entry))  # it asked it to close
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)


def _systemd_user() -> bool:
    return shutil.which("systemd-run") is not None and subprocess.run(
        ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _systemd_user(), reason="needs a systemd user manager")
@pytest.mark.parametrize("terminal", [False, True])
def test_a_service_stays_off_the_desktop_and_a_terminal_does_not(cli_env, tmp_path, display_dir, stand_in_desktop, terminal):
    """A user service inherits the DISPLAY of the desktop. Launched there, by nobody, a browser goes on a virtual
    display; the same command under a terminal opens on the desktop. A service has no agent above it, so this is
    the real command, asked in full."""
    command = [os.path.join(os.path.dirname(sys.executable), "chrome-agent"), "launch"]
    if terminal:
        command = ["script", "-qec", " ".join(command), "/dev/null"]
    settings = {**cli_env, "DISPLAY": stand_in_desktop,
                "CHROME_AGENT_DISPLAY_DIR": str(display_dir)}
    # KillMode: the browser outlives the command, as from a real detached script.
    subprocess.run(["systemd-run", "--user", "--wait", "--collect", "--quiet", "-p", "KillMode=process",
                    "-p", f"WorkingDirectory={tmp_path}", *(f"--setenv={k}={v}" for k, v in settings.items()), *command],
                   check=True, timeout=90)
    path = os.path.join(cli_env["CHROME_AGENT_DIR"], "registry.json")
    with open(path) as f:
        (name, entry), = json.load(f).items()
    try:
        assert (entry["display"] == stand_in_desktop) == terminal
        assert _visible_windows(stand_in_desktop, entry["pid"]) == (1 if terminal else 0)
        assert not entry.get("owner")
    finally:
        stop(instance_name=name, registry_path=path)
