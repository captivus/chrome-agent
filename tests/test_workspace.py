"""launch --display desktop --workspace N|spare: choosing, matching, placing, checking."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent import cli, launcher, workspace
from chrome_agent.registry import InstanceInfo
from chrome_agent.workspace import (STICKY, WorkspaceError, parse_workspace, pick_spare, profile_matches,
                                    resolve_workspace)


# -- choosing the workspace -------------------------------------------------------------

@pytest.mark.parametrize("count, desktops, spare", [
    (6, [0, 0, 1], 5),                     # the highest empty one
    (6, [0, 5, 3], 4),
    (6, [0, 1, 2, 3, 4, 5], None),          # none empty
    (6, [0, STICKY, STICKY], 5),            # sticky windows are on every workspace, occupy none
    (6, [0, 1, 2, 3, 4, STICKY], 5),
    (6, [], 5),
    (1, [0], None),
    (4, [0, 7], 3),                         # a stale out-of-range desktop occupies nothing
])
def test_pick_spare(count, desktops, spare):
    assert pick_spare(count, desktops) == spare


def test_resolve_workspace_number_and_spare():
    assert resolve_workspace(2, 6, [0, 2]) == 2      # a number is taken as given, occupied or not
    assert resolve_workspace("spare", 6, [0, 5]) == 4


@pytest.mark.parametrize("spec, count, desktops, message", [
    (6, 6, [], r"workspace 6 does not exist: there are 6 \(0-5\)"),
    (9, 2, [], "workspace 9 does not exist"),
    ("spare", 3, [0, 1, 2], "no spare workspace: all 3 have windows on them"),
    (0, 0, [], "reports no workspaces"),
])
def test_resolve_workspace_refuses(spec, count, desktops, message):
    with pytest.raises(WorkspaceError, match=message):
        resolve_workspace(spec, count, desktops)


@pytest.mark.parametrize("value, parsed", [("spare", "spare"), ("0", 0), ("5", 5)])
def test_parse_workspace(value, parsed):
    assert parse_workspace(value) == parsed


@pytest.mark.parametrize("value", ["-1", "two", "", "1.5", "Spare"])
def test_parse_workspace_refuses(value):
    with pytest.raises(WorkspaceError, match="workspace number"):
        parse_workspace(value)


# -- recognising this launch's window ------------------------------------------------------

def test_profile_matches_nul_separated_and_chrome_title(tmp_path):
    prof = str(tmp_path / "session-abc")
    nul = b"\0".join([b"/opt/google/chrome/chrome", b"--remote-debugging-port=9222",
                      b"--user-data-dir=" + prof.encode(), b"--no-first-run", b""])
    assert profile_matches(nul, prof)
    # Chrome rewrites its browser process title: one string, spaces between.
    title = b"/opt/google/chrome/chrome --user-data-dir=" + prof.encode() + b" --no-first-run\0"
    assert profile_matches(title, prof)
    assert profile_matches(b"chrome --user-data-dir=" + prof.encode(), prof)  # at the very end


def test_the_last_user_data_dir_is_the_one_that_counts(tmp_path):
    ours, callers = str(tmp_path / "session-ours"), str(tmp_path / "callers")
    for sep in (b"\0", b" "):  # NUL-separated, and Chrome's space-joined title
        both = sep.join([b"chrome", b"--user-data-dir=" + ours.encode(), b"--no-first-run",
                         b"--user-data-dir=" + callers.encode(), b"about:blank"])
        assert profile_matches(both, callers)
        assert not profile_matches(both, ours)


def test_effective_profile_is_the_last():
    from chrome_agent.workspace import effective_profile
    assert effective_profile(["chrome", "--user-data-dir=/a", "--x", "--user-data-dir=/b"]) == "/b"
    assert effective_profile(["chrome", "--user-data-dir=/a"]) == "/a"
    assert effective_profile(["chrome"]) is None


def test_profile_matches_a_path_with_spaces_in_both_forms(tmp_path):
    prof = str(tmp_path / "my profile")
    assert profile_matches(b"chrome\0--user-data-dir=" + prof.encode() + b"\0--x\0", prof)
    assert profile_matches(b"chrome --user-data-dir=" + prof.encode() + b" --x", prof)


def test_profile_matches_refuses_other_profiles(tmp_path):
    prof = str(tmp_path / "session-abc")
    assert not profile_matches(b"chrome\0--user-data-dir=" + prof.encode() + b"2\0", prof)   # a longer name
    assert not profile_matches(b"chrome\0--user-data-dir=/elsewhere\0", prof)
    assert not profile_matches(b"chrome\0--x--user-data-dir=" + prof.encode() + b"\0", prof)
    assert not profile_matches(b"chrome\0" + prof.encode() + b"\0", prof)                    # no switch
    assert not profile_matches(b"", prof)


def test_profile_matches_through_a_symlink(tmp_path):
    real = tmp_path / "real-profile"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert profile_matches(b"chrome\0--user-data-dir=" + str(link).encode() + b"\0", str(real))
    assert profile_matches(b"chrome\0--user-data-dir=" + str(real).encode() + b"\0", str(link))


# -- the command line ------------------------------------------------------------------------

def _fake_launch(seen, placement=None):
    async def fake_launch(**kwargs):
        seen.update(kwargs)
        info = InstanceInfo(name="n-01", port=9999, pid=1, browser_version="x", display=":1")
        info.placement = placement
        return info
    return fake_launch


def test_launch_passes_workspace_and_reports_placement(monkeypatch, capsys):
    seen = {}
    placement = {"workspace": 5, "requested": 5, "window": "0x400002", "lost_race": False, "flash": False,
                 "focus_unchanged": True, "pointer_unchanged": True}
    monkeypatch.setattr("chrome_agent.launcher.launch_browser", _fake_launch(seen, placement))
    asyncio.run(cli._run_launch(args=["--display", "desktop", "--workspace", "spare"]))
    assert seen["workspace"] == "spare" and seen["display"] == "desktop"
    assert json.loads(capsys.readouterr().out)["placement"] == placement

    seen.clear()
    monkeypatch.setattr("chrome_agent.launcher.launch_browser", _fake_launch(seen, {**placement, "requested": 3}))
    asyncio.run(cli._run_launch(args=["--display", "desktop", "--workspace", "3"]))
    assert seen["workspace"] == 3


def test_launch_without_workspace_is_unchanged(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr("chrome_agent.launcher.launch_browser", _fake_launch(seen))
    asyncio.run(cli._run_launch(args=["--display", "desktop"]))
    assert "workspace" not in seen
    assert "placement" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("args, message", [
    (["--workspace"], "--workspace takes a workspace number"),
    (["--workspace", "x"], "--workspace takes a workspace number"),
    (["--workspace", "-2"], "--workspace takes a workspace number"),
])
def test_launch_workspace_argument_errors(monkeypatch, capsys, args, message):
    monkeypatch.setattr("chrome_agent.launcher.launch_browser", _fake_launch({}))
    with pytest.raises(SystemExit):
        asyncio.run(cli._run_launch(args=["--display", "desktop", *args]))
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("kwargs, message", [
    ({"headless": True}, "needs --display desktop, not --headless"),
    ({"display": "virtual"}, "needs --display desktop, not a virtual display"),
])
def test_launch_browser_refuses_workspace_off_the_desktop(monkeypatch, kwargs, message):
    monkeypatch.setattr(launcher, "find_chrome_binary", lambda: "/bin/true")

    def no_display(*a, **k):
        raise AssertionError("nothing may start")
    monkeypatch.setattr("chrome_agent.virtual_display.acquire_display", no_display)
    with pytest.raises(WorkspaceError, match=message):
        asyncio.run(launcher.launch_browser(workspace=2, **kwargs))


# -- after the launch: checking, and the fallback ---------------------------------------------

class _Placer:
    def __init__(self, result):
        self._result = result
        self.stopped = False

    def result(self, timeout=None):
        return self._result

    def stop(self):
        self.stopped = True


@pytest.fixture
def x_stubs(monkeypatch):
    calls = {"moved": [], "pinned": [], "desktop": {}}
    monkeypatch.setattr(workspace, "window_desktop", lambda w, d=None: calls["desktop"].get(w))
    monkeypatch.setattr(workspace, "focus_and_pointer", lambda env=None: {"focus": "77", "pointer": (10, 20)})

    def move_now(window, desktop, env=None):
        calls["moved"].append((window, desktop))
        calls["desktop"][window] = desktop
    monkeypatch.setattr(workspace, "move_now", move_now)

    async def pin(pid, desktop=None):
        calls["pinned"].append((pid, desktop))
    monkeypatch.setattr(launcher, "_move_to_launching_desktop", pin)
    monkeypatch.setattr(launcher.asyncio, "sleep", _no_sleep)
    return calls


async def _no_sleep(*_):
    return None


BEFORE = {"focus": "77", "pointer": (10, 20)}


def test_placed_before_shown_is_not_moved(x_stubs):
    x_stubs["desktop"]["0x400002"] = 5
    placer = _Placer({"window": "0x400002", "pid": 1, "lost_race": False, "hinted": True})
    p = asyncio.run(launcher._check_placement(1, placer, BEFORE, 5, {}))
    assert p == {"workspace": 5, "requested": 5, "window": "0x400002", "lost_race": False, "flash": False,
                 "focus_unchanged": True, "pointer_unchanged": True}
    assert x_stubs["moved"] == [] and x_stubs["pinned"] == [] and placer.stopped


def test_lost_race_moves_at_once_and_says_flash(x_stubs):
    x_stubs["desktop"]["0x400002"] = 0
    placer = _Placer({"window": "0x400002", "pid": 1, "lost_race": True, "hinted": True})
    p = asyncio.run(launcher._check_placement(1, placer, BEFORE, 5, {}))
    assert x_stubs["moved"] == [("0x400002", 5)]
    assert p["flash"] is True and p["lost_race"] is True and p["workspace"] == 5


def test_hint_ignored_by_the_window_manager_moves_and_says_flash(x_stubs):
    x_stubs["desktop"]["0x400002"] = 0  # the window manager put it on the viewed workspace
    placer = _Placer({"window": "0x400002", "pid": 1, "lost_race": False, "hinted": True})
    p = asyncio.run(launcher._check_placement(1, placer, BEFORE, 5, {}))
    assert x_stubs["moved"] == [("0x400002", 5)] and p["flash"] is True and p["lost_race"] is False


def test_no_window_seen_falls_back_to_the_pin_step_on_the_target(x_stubs):
    p = asyncio.run(launcher._check_placement(42, _Placer(None), BEFORE, 5, {}))
    assert x_stubs["pinned"] == [(42, 5)]  # the target workspace, never the viewed one
    assert p["flash"] is True and p["window"] is None


def test_focus_or_pointer_change_is_reported(x_stubs, monkeypatch):
    x_stubs["desktop"]["0x400002"] = 5
    monkeypatch.setattr(workspace, "focus_and_pointer", lambda env=None: {"focus": "99", "pointer": (11, 20)})
    placer = _Placer({"window": "0x400002", "pid": 1, "lost_race": False, "hinted": True})
    p = asyncio.run(launcher._check_placement(1, placer, BEFORE, 5, {}))
    assert p["focus_unchanged"] is False and p["pointer_unchanged"] is False


def test_default_pin_step_is_unchanged(monkeypatch, tmp_path):
    """Without --workspace the launch pins to the launching/viewed desktop as before."""
    pinned = []

    async def pin(pid, desktop=None):
        pinned.append((pid, desktop))
    monkeypatch.setattr(launcher, "_move_to_launching_desktop", pin)
    monkeypatch.setattr(launcher, "register",
                        lambda **k: InstanceInfo(name="n-01", port=1, pid=k["pid"], browser_version="x"))
    monkeypatch.setattr("chrome_agent.supervisor.spawn_supervisor", lambda **k: None)

    class P:
        pid = 4321

    class S:
        browser_version = "x"
    env = {"DISPLAY": os.environ.get("DISPLAY", "")}
    info = asyncio.run(launcher._register_and_hand_over(
        process=P(), status=S(), port=1, session_dir=str(tmp_path), registry_path=str(tmp_path / "r.json"),
        pid_start=None, instance_name=None, launch_record={}, owner=None, working_dir=str(tmp_path), env=env,
        headless=False, pin_to_desktop=True, desktop=None, draw_border=False))
    assert pinned == [(4321, None)]
    assert info.placement is None


# -- live: on a private X server with no window manager ----------------------------------------

def _free_display() -> int:
    for n in range(170, 260):
        if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"):
            return n
    pytest.skip("no free X display number")


@pytest.fixture
def private_x():
    if not shutil.which("Xvfb") or not shutil.which("google-chrome"):
        pytest.skip("needs Xvfb and google-chrome")
    pytest.importorskip("Xlib")
    n = _free_display()
    server = subprocess.Popen(["Xvfb", f":{n}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while not os.path.exists(f"/tmp/.X11-unix/X{n}"):
        if time.monotonic() > deadline or server.poll() is not None:
            server.kill()
            pytest.skip("Xvfb did not start")
        time.sleep(0.05)
    try:
        yield f":{n}"
    finally:
        server.terminate()
        server.wait(10)


def _bystander(display):
    """A top-level window of another process (this test's), mapped after the watch starts."""
    from Xlib import X, Xatom
    from Xlib import display as xdisplay
    d = xdisplay.Display(display)
    w = d.screen().root.create_window(0, 0, 50, 50, 0, d.screen().root_depth)
    w.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
    w.map()
    d.sync()
    return d, w


def test_live_properties_are_set_before_the_window_is_mapped(private_x, tmp_path):
    from Xlib import Xatom
    from Xlib import display as xdisplay

    profile = tempfile.mkdtemp(prefix="ws-", dir=str(tmp_path))
    placer = workspace.Placer(private_x, profile, 3, timeout=30).start()
    bystander_d, bystander = _bystander(private_x)
    env = dict(os.environ, DISPLAY=private_x)
    env.pop("WAYLAND_DISPLAY", None)
    chrome = subprocess.Popen(
        ["google-chrome", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
         "--ozone-platform=x11", "--disable-audio-output", "--disable-audio-input", "about:blank"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        result = placer.result(30)
        assert result is not None, "no window of this profile was mapped"
        assert result["lost_race"] is False  # hinted while still unmapped
        assert result["pid"] == chrome.pid
        assert workspace.window_desktop(result["window"], private_x) == 3
        d = xdisplay.Display(private_x)
        w = d.create_resource_object("window", int(result["window"], 16))
        assert w.get_full_property(d.intern_atom("_NET_WM_USER_TIME"), Xatom.CARDINAL).value[0] == 0
        # Another process's window is left alone.
        assert bystander.get_full_property(bystander_d.intern_atom("_NET_WM_DESKTOP"), Xatom.CARDINAL) is None
        assert bystander.get_full_property(bystander_d.intern_atom("_NET_WM_USER_TIME"), Xatom.CARDINAL) is None
        d.close()
    finally:
        placer.stop()
        chrome.terminate()
        try:
            chrome.wait(15)
        except subprocess.TimeoutExpired:
            chrome.kill()
        bystander_d.close()
