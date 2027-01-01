"""HumanSession and --quiet-page against a real headed Chrome on a virtual display.

Everything runs on a local file:// page (tests/human_page.html) that records
every input event it receives, every node added to it and every title it has.
The browsers are launched on an isolated managed virtual display with an
isolated registry, and stopped at the end.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from isolation import require_cli_seal

require_cli_seal()

import chrome_agent.launcher as launcher
import chrome_agent.virtual_display as vd
from chrome_agent.cdp_client import CDPClient, get_ws_url
from chrome_agent.desktop import display_running
from chrome_agent.human import HumanError, HumanSession
from chrome_agent.human.session import load_pointer
from chrome_agent.quiet import QuietPageRefusal
from chrome_agent.registry import lookup, stop

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None or shutil.which("xclip") is None
    or (shutil.which("google-chrome") is None and shutil.which("chromium") is None),
    reason="needs Linux with Xvfb, xclip and Chrome",
)

PAGE = Path(__file__).parent / "human_page.html"
PAGE_URL = PAGE.resolve().as_uri()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    """An isolated registry and managed-display directory, and a stand-in DISPLAY."""
    base = tmp_path_factory.mktemp("human")
    state = base / "displays"
    saved = {k: os.environ.get(k) for k in ("CHROME_AGENT_DISPLAY_DIR", "DISPLAY", "WAYLAND_DISPLAY")}
    saved_state_dir = vd.STATE_DIR
    os.environ["CHROME_AGENT_DISPLAY_DIR"] = str(state)
    vd.STATE_DIR = str(state)
    # A throwaway X server as DISPLAY, so nothing can reach the user's screen.
    binary = base / "Xdesk"
    binary.symlink_to(shutil.which("Xvfb"))
    number = next(n for n in range(150, 199) if vd._number_free(n))
    desk = subprocess.Popen([str(binary), f":{number}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while not display_running(f":{number}") and time.monotonic() < deadline:
        time.sleep(0.05)
    os.environ["DISPLAY"] = f":{number}"
    os.environ.pop("WAYLAND_DISPLAY", None)
    registry = str(base / "registry" / "registry.json")
    launched = []

    def launch(name: str, quiet: bool):
        profile = base / f"profile-{name}"
        profile.mkdir()
        info = asyncio.run(launcher.launch_browser(
            registry_path=registry, instance_name=name, working_dir=str(base),
            display="virtual", profile_dir=str(profile), quiet_page=quiet,
        ))
        launched.append(name)
        return info

    yield {"launch": launch, "registry": registry, "base": base}
    for name in launched:
        try:
            stop(instance_name=name, registry_path=registry)
        except Exception:
            pass
    for name in os.listdir(state) if state.exists() else []:
        if name.endswith(".json"):
            vd.stop_display(f":{name[:-5]}")
    desk.terminate()
    desk.wait(timeout=10)
    vd.STATE_DIR = saved_state_dir
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(scope="module")
def quiet(env):
    info = env["launch"]("human-quiet", quiet=True)
    return info


def run(coro):
    return asyncio.run(coro)


async def _page_session(port: int):
    """A plain CDP connection the TEST uses to load the page and read its recording."""
    cdp = CDPClient(ws_url=get_ws_url(port=port))
    await cdp.connect()
    return cdp


async def load_page(port: int) -> None:
    cdp = await _page_session(port)
    try:
        await cdp.send(method="Page.enable")
        loaded = asyncio.get_running_loop().create_future()
        cdp.on(event="Page.loadEventFired", callback=lambda p: loaded.done() or loaded.set_result(True))
        await cdp.send(method="Page.navigate", params={"url": PAGE_URL})
        await asyncio.wait_for(loaded, 15)
    finally:
        await cdp.close()


async def report(port: int) -> dict:
    cdp = await _page_session(port)
    try:
        result = await cdp.send(method="Runtime.evaluate",
                                params={"expression": "window.__report()", "returnByValue": True})
        return json.loads(result["result"]["value"])
    finally:
        await cdp.close()


def h(info, env, **kw) -> HumanSession:
    return HumanSession(info.name, registry_path=env["registry"], **kw)


# -- trusted input ---------------------------------------------------------------

def test_every_event_is_trusted_and_paste_carries_clipboard_data(quiet, env):
    run(load_page(quiet.port))

    async def act():
        async with h(quiet, env, seed=1) as s:
            await s.click((40, 40, 320, 90))
            await s.type_text("Hi, Bob! café \U0001F600\nok", typo_rate=0.05)
            await s.paste(" pasted text")
            await s.key("Backspace")
            await s.scroll(300, at=(600, 400))
            await s.pause(1.0)
            await s.scroll(-300)
    run(act())
    rec = run(report(quiet.port))
    log = rec["log"]
    assert len(log) > 100
    untrusted = [e for e in log if not e["trusted"]]
    assert untrusted == []
    types = {e["type"] for e in log}
    assert {"mousemove", "pointermove", "mousedown", "mouseup", "click", "keydown", "keyup",
            "input", "paste", "wheel"} <= types
    pastes = [e for e in log if e["type"] == "paste"]
    assert len(pastes) == 1 and pastes[0]["clip"] == " pasted text"
    assert rec["value"] == "Hi, Bob! café \U0001F600\nok pasted tex"
    moves_before_click = 0
    for e in log:
        if e["type"] == "mousedown":
            break
        moves_before_click += e["type"] == "mousemove"
    assert moves_before_click >= 5


def test_choose_file_fires_change_and_refuses_when_no_chooser(quiet, env, tmp_path):
    run(load_page(quiet.port))
    picked = tmp_path / "report.txt"
    picked.write_text("quarterly figures\n")

    async def act():
        async with h(quiet, env, seed=2) as s:
            await s.choose_file((40, 230, 260, 36), [str(picked)])
            with pytest.raises(HumanError, match="no file chooser opened"):
                await s.choose_file((420, 230, 160, 60), [str(picked)], timeout=1.5)
    run(act())
    log = run(report(quiet.port))["log"]
    assert all(e["trusted"] for e in log)
    changes = [e for e in log if e["type"] == "change"]
    assert len(changes) == 1 and changes[0]["files"] == ["report.txt"]
    clicks = [e for e in log if e["type"] == "click"]
    assert len(clicks) == 2  # the click on the control, and the one that missed


def test_pointer_persists_between_sessions(quiet, env):
    run(load_page(quiet.port))

    async def first():
        async with h(quiet, env, seed=3) as s:
            await s.move_to(500, 333)
    run(first())
    assert load_pointer(quiet.name, quiet.user_data_dir, env["registry"]) == (500, 333)

    async def second():
        async with h(quiet, env, seed=4) as s:
            assert s.pos == (500, 333)
            await s.move_to(200, 150)
    run(second())
    moves = [e for e in run(report(quiet.port))["log"] if e["type"] == "mousemove"]
    # The second session's path starts next to where the first one ended.
    second_start = next(i for i, e in enumerate(moves) if (e["x"], e["y"]) == (500, 333)) + 1
    first_of_second = moves[second_start]
    assert abs(first_of_second["x"] - 500) < 25 and abs(first_of_second["y"] - 333) < 25
    assert (moves[-1]["x"], moves[-1]["y"]) == (200, 150)


def test_ax_find_viewport_and_address(quiet, env):
    run(load_page(quiet.port))

    async def act():
        async with h(quiet, env, seed=5) as s:
            vp = await s.viewport()
            save = await s.ax_find(role="button", name="Save")
            notes = await s.ax_find(role="textbox", name_re="^Not")
            far = await s.ax_find(name="Far away")
            await s.scroll(200, at=(600, 400))
            await asyncio.sleep(0.3)
            save_after = await s.ax_find(role="button", name="Save")
            url = await s.address()
            shot = await s.screenshot()
            return vp, save, notes, far, save_after, url, shot
    vp, save, notes, far, save_after, url, shot = run(act())
    assert vp["w"] > 300 and vp["h"] > 300
    assert len(save) == 1 and save[0]["visible"]
    box = save[0]["box"]  # the content box: inside the 120x36 button at (40, 160), padding excluded
    assert 40 <= box["x"] and box["x"] + box["w"] <= 160 and 160 <= box["y"] and box["y"] + box["h"] <= 196
    assert box["w"] > 80 and box["h"] > 20
    assert notes and notes[0]["role"] == "textbox"
    assert far and far[0]["visible"] is False
    assert abs(save_after[0]["box"]["y"] - (save[0]["box"]["y"] - 200)) < 1
    assert url == PAGE_URL
    assert shot.startswith(b"\x89PNG")
    # Sensing sent nothing to the page.
    assert not [e for e in run(report(quiet.port))["log"] if e["type"] in ("keydown", "click")]


def test_send_applies_quiet_refusals(quiet, env):
    async def act():
        async with h(quiet, env) as s:
            for method in ("Runtime.evaluate", "Debugger.enable", "Page.addScriptToEvaluateOnNewDocument",
                           "Emulation.setUserAgentOverride", "Emulation.setDeviceMetricsOverride",
                           "DOM.setFileInputFiles"):
                with pytest.raises(QuietPageRefusal):
                    await s.send(method, {})
            assert "id" in await s.send("Runtime.getIsolateId")
            assert "nodes" in await s.send("Accessibility.getFullAXTree")
    run(act())


def test_record_writes_every_command(quiet, env, tmp_path):
    record = tmp_path / "cmds.jsonl"

    async def act():
        async with h(quiet, env, seed=6, record=record) as s:
            await s.click((40, 160, 120, 36))
    run(act())
    lines = [json.loads(line) for line in record.read_text().splitlines()]
    methods = {line["method"] for line in lines}
    assert "Input.dispatchMouseEvent" in methods
    assert not any(m.startswith("Runtime.") for m in methods)
    assert all(isinstance(line["t"], float) for line in lines)


# -- quiet page: nothing injected -------------------------------------------------

def _wait_report(port: int, settle: float) -> dict:
    time.sleep(settle)  # give a supervisor time to do whatever it does
    return run(report(port))


def test_quiet_page_supervisor_injects_nothing(quiet, env):
    assert lookup(instance_name=quiet.name, registry_path=env["registry"]).quiet_page
    entry = json.loads(Path(env["registry"]).read_text())[quiet.name]
    assert entry["quiet_page"] is True and entry["launch"]["quiet_page"] is True
    assert entry["launch"]["window_border"] is False
    run(load_page(quiet.port))
    rec = _wait_report(quiet.port, 3.0)
    assert rec["title"] == "Human test page"
    assert rec["titles"] == ["Human test page"]
    assert rec["added"] == []
    assert rec["shadowHosts"] == []
    assert rec["children"] == ["HEAD", "BODY"]


def test_default_instance_is_still_marked(env):
    """The control: a default launch's supervisor does mark the page."""
    info = env["launch"]("human-default", quiet=False)
    try:
        assert lookup(instance_name=info.name, registry_path=env["registry"]).quiet_page is False
        run(load_page(info.port))
        deadline = time.monotonic() + 15
        rec = run(report(info.port))
        while time.monotonic() < deadline and not rec["title"].startswith("\U0001F916"):
            time.sleep(0.3)
            rec = run(report(info.port))
        assert rec["title"].startswith("\U0001F916 human-default")
        assert rec["added"] or len(rec["children"]) > 2
    finally:
        stop(instance_name=info.name, registry_path=env["registry"])


def test_status_reads_quiet_instance_without_extension_or_script(quiet, env, monkeypatch):
    import chrome_agent.instance_status as status_mod

    async def new_tab():
        async with CDPClient(ws_url=get_ws_url(port=quiet.port, target_type="browser")) as cdp:
            return (await cdp.send(method="Target.createTarget", params={"url": "about:blank"}))["targetId"]
    tab = run(new_tab())
    seen = {}
    monkeypatch.setattr(status_mod, "order_targets", lambda by_port: seen.setdefault("order", set(by_port)) and set())
    monkeypatch.setattr(status_mod, "check_visibility", lambda by_port: seen.setdefault("vis", set(by_port)))
    try:
        statuses = status_mod.get_instance_status(instance_name=quiet.name, registry_path=env["registry"],
                                                  order_tabs=True, visibility=True)
        assert statuses[0].quiet_page and len(statuses[0].targets) == 2
        assert quiet.port not in seen.get("order", set())
        assert quiet.port not in seen.get("vis", set())
        assert '"quiet_page": true' in status_mod.format_status_json(statuses)
    finally:
        stop(instance_name=quiet.name, target_id=tab, registry_path=env["registry"])


def test_cli_one_shot_and_human_on_quiet_instance(quiet, env, monkeypatch, capsys):
    """The CLI end to end, against the isolated registry."""
    import chrome_agent.registry as registry
    from chrome_agent import cli

    monkeypatch.setattr(registry, "REGISTRY_PATH", env["registry"])
    run(load_page(quiet.port))

    def main(*argv):
        monkeypatch.setattr(sys, "argv", ["chrome-agent", *argv])
        try:
            cli.main()
            return 0
        except SystemExit as exc:
            return exc.code or 0

    assert main(quiet.name, "Runtime.evaluate", '{"expression":"1"}') == 1
    assert "--quiet-page" in capsys.readouterr().err
    assert main(quiet.name, "--target", "1", "Page.getLayoutMetrics") == 1
    assert "by number" in capsys.readouterr().err
    assert main(quiet.name, "Page.getLayoutMetrics") == 0
    capsys.readouterr()

    assert main("human", quiet.name, "click", "40", "40", "320", "90", "--seed", "7") == 0
    assert main("human", quiet.name, "type", "via cli", "--seed", "8", "--typo-rate", "0") == 0
    out = capsys.readouterr().out.strip().splitlines()
    first, second = json.loads(out[0]), json.loads(out[1])
    assert first["action"] == "click" and second["pointer"] == first["pointer"]
    assert main("human", quiet.name, "--target", "1", "move", "10", "10") == 1
    rec = run(report(quiet.port))
    assert rec["value"].endswith("via cli")
    assert all(e["trusted"] for e in rec["log"])


async def _in_target(port: int, target_id: str, method: str, params: dict | None = None) -> dict:
    async with CDPClient(ws_url=get_ws_url(port=port, target_type="browser")) as cdp:
        session = (await cdp.send(method="Target.attachToTarget",
                                  params={"targetId": target_id, "flatten": True}))["sessionId"]
        try:
            return await cdp.send(method=method, params=params, session_id=session)
        finally:
            await cdp.send(method="Target.detachFromTarget", params={"sessionId": session})


def test_concurrent_pastes_on_one_display_each_paste_their_own_text(quiet, env):
    """Two sessions pasting at once on the same X display: each page gets its own text."""
    async def windows():
        async with CDPClient(ws_url=get_ws_url(port=quiet.port, target_type="browser")) as cdp:
            ids = []
            for _ in range(2):
                ids.append((await cdp.send(method="Target.createTarget",
                                           params={"url": PAGE_URL, "newWindow": True}))["targetId"])
            return ids
    ids = run(windows())
    try:
        time.sleep(1.5)

        async def act():
            sessions = [h(quiet, env, target_id=t, seed=20 + n) for n, t in enumerate(ids)]
            for s in sessions:
                await s.__aenter__()
            try:
                for s in sessions:
                    await s.click((40, 40, 320, 90))
                await asyncio.gather(sessions[0].paste("First text"), sessions[1].paste("Second text"))
            finally:
                for s in sessions:
                    await s.__aexit__(None, None, None)
        run(act())
        for target, text in zip(ids, ("First text", "Second text")):
            rec = json.loads(run(_in_target(quiet.port, target, "Runtime.evaluate",
                                            {"expression": "window.__report()", "returnByValue": True}))
                             ["result"]["value"])
            assert [e["clip"] for e in rec["log"] if e["type"] == "paste"] == [text]
            assert rec["value"] == text
    finally:
        for t in ids:
            stop(instance_name=quiet.name, target_id=t, registry_path=env["registry"])
