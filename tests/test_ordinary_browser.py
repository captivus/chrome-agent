"""What a web page can read about a default agent launch.

Live: a real Chrome on a managed Xvfb opens a page served from this process
(nothing leaves the machine), the page reports its own fingerprint points, and
they are recorded (``record_property``; ``-rA`` or a junit file shows them).
Fails if anything that marks the browser is readable by the page again, or if a
machine with a GPU has no hardware WebGL on the virtual display.

On a machine whose GPU cannot be reached over Vulkan, set
CHROME_AGENT_TEST_NO_GPU=1 to check the fallback instead.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import chrome_agent.cli as cli
import chrome_agent.gpu as gpu
import chrome_agent.launcher as launcher
import chrome_agent.virtual_display as vd
from chrome_agent.cdp_client import CDPClient, get_ws_url
from chrome_agent.launcher import launch_browser
from chrome_agent.registry import stop

needs_x = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None
    or shutil.which("xdotool") is None or shutil.which("xprop") is None,
    reason="needs Linux with Xvfb, xdotool and xprop",
)
EXPECT_GPU = gpu.has_render_node() and os.environ.get("CHROME_AGENT_TEST_NO_GPU") != "1"

PAGE = """<!doctype html><html><head><title>Plain title</title></head><body>hello<script>
const seen = new Set(), titles = new Set([document.title]);
new MutationObserver(() => { titles.add(document.title);
  for (const e of document.documentElement.children) seen.add(e.nodeName + '#' + e.id); })
  .observe(document, {childList: true, subtree: true, characterData: true});
setTimeout(() => { document.title = 'Second title'; }, 400);
setTimeout(() => {
  const g = document.createElement('canvas').getContext('webgl');
  const d = g && g.getExtension('WEBGL_debug_renderer_info');
  for (const e of document.documentElement.children) seen.add(e.nodeName + '#' + e.id);
  titles.add(document.title);
  fetch('/report', {method: 'POST', body: JSON.stringify({
    webgl: g ? g.getParameter(d ? d.UNMASKED_RENDERER_WEBGL : g.RENDERER) : null,
    screen: [screen.width, screen.height], window: [outerWidth, outerHeight],
    titles: [...titles], rootElements: [...seen].sort(), windowName: window.name,
    webdriver: navigator.webdriver, userAgent: navigator.userAgent,
    globals: Object.getOwnPropertyNames(window).filter(k => /^_ca|chrome_?agent/i.test(k)),
    html: document.documentElement.outerHTML.replace(/<script>[^]*<\\/script>/, '') })});
}, 1500);
</script></body></html>"""


@pytest.fixture
def site():
    reports = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200 if self.path == "/" else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if self.path == "/":
                self.wfile.write(PAGE.encode())

        def do_POST(self):
            reports.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", reports
    server.shutdown()
    server.server_close()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Own displays, own renderer cache, own registry."""
    state = tmp_path / "displays"
    monkeypatch.setenv("CHROME_AGENT_DISPLAY_DIR", str(state))
    monkeypatch.setattr(vd, "STATE_DIR", str(state))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    yield tmp_path
    for name in os.listdir(state) if state.exists() else []:
        if name.endswith(".json"):
            vd.stop_display(f":{name[:-5]}")


def _visit(isolated, site, name="ordinary-01", **kwargs):
    """Launch, open the page, return (what the page read, window title, info)."""
    url, reports = site
    registry = str(isolated / "registry.json")

    async def run():
        info = await launch_browser(
            display="virtual", registry_path=registry, working_dir=str(isolated),
            instance_name=name, **kwargs,
        )
        try:
            async with CDPClient(ws_url=get_ws_url(port=info.port, target_type="page")) as cdp:
                await cdp.send(method="Page.enable")
                await asyncio.sleep(1)  # the supervisor has connected
                await cdp.send(method="Page.navigate", params={"url": url})
                for _ in range(150):
                    if reports:
                        break
                    await asyncio.sleep(0.1)
            env = {**os.environ, "DISPLAY": info.display}
            title = ""
            for window in subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--pid", str(info.pid)],
                capture_output=True, text=True, env=env,
            ).stdout.split():
                title += subprocess.run(
                    ["xprop", "-id", window, "-notype", "_NET_WM_NAME"],
                    capture_output=True, text=True, env=env,
                ).stdout
            with open(f"/proc/{info.pid}/cmdline") as f:
                cmdline = f.read().replace("\0", " ")
            return title, info, cmdline
        finally:
            await asyncio.to_thread(stop, name, registry_path=registry)

    title, info, cmdline = asyncio.run(run())
    assert reports, "the page never reported"
    return reports[0], title, info, cmdline


@needs_x
def test_default_virtual_launch_reads_as_an_ordinary_browser(isolated, site, record_property):
    page, wm_title, _info, cmdline = _visit(isolated, site)
    for key, value in page.items():
        record_property(key, value)
    print(json.dumps({**page, "wm_title": wm_title}, ensure_ascii=False))

    # Nothing chrome-agent adds is readable by the page.
    assert set(page["titles"]) <= {"", "Plain title", "Second title"}
    assert page["rootElements"] == ["BODY#", "HEAD#"]
    assert page["windowName"] == "" and page["globals"] == []
    assert "\U0001F916" not in page["html"] and "ordinary-01" not in page["html"]
    assert page["webdriver"] is False
    assert "Headless" not in page["userAgent"] and "--headless" not in cmdline
    # ... while the window manager still sees which browser it is.
    assert "ordinary-01" in wm_title

    # A desktop-sized screen and window.
    assert page["screen"][0] >= 1920 and page["screen"][1] >= 1080
    assert page["window"][0] >= 1600 and page["window"][1] >= 900

    if EXPECT_GPU:
        assert page["webgl"] and gpu.is_hardware(page["webgl"]), page["webgl"]


@needs_x
def test_without_a_usable_gpu_the_launch_is_as_it_was(isolated, site, monkeypatch):
    """Vulkan that yields no hardware is dropped, remembered, and not retried."""
    asked = []

    async def software(port):
        asked.append(port)
        return False

    monkeypatch.setattr(gpu, "has_render_node", lambda: True)
    monkeypatch.setattr(gpu, "renders_on_hardware", software)
    _page, _title, info, cmdline = _visit(isolated, site)
    assert asked == [info.port]
    assert "--use-angle" not in cmdline
    assert gpu.recall(launcher.find_chrome_binary()) is False
    assert gpu.wanted(launcher.find_chrome_binary(), None) is False


@needs_x
def test_a_chrome_that_dies_with_vulkan_is_started_without(isolated, site, monkeypatch):
    monkeypatch.setattr(gpu, "has_render_node", lambda: True)
    real = launcher._start_chrome

    async def dies(args, env, port, *limit):
        if "--use-angle=vulkan" in args:
            raise RuntimeError("Chrome exited immediately")
        return await real(args, env, port, *limit)

    monkeypatch.setattr(launcher, "_start_chrome", dies)
    _page, _title, _info, cmdline = _visit(isolated, site)
    assert "--use-angle" not in cmdline
    assert gpu.recall(launcher.find_chrome_binary()) is None  # not blamed on Vulkan


@needs_x
def test_page_marker_is_drawn_only_when_asked_for(isolated, site):
    page, _title, _info, _cmdline = _visit(isolated, site, page_marker=True)
    assert any(t.startswith("\U0001F916 ordinary-01") for t in page["titles"])
    assert any(e.startswith("DIV#_ca") for e in page["rootElements"])


def test_caller_flags_win():
    assert gpu.caller_chose_renderer(["--use-angle=gl"])
    assert gpu.caller_chose_renderer(["--disable-gpu"])
    assert not gpu.caller_chose_renderer(["--lang=en"]) and not gpu.caller_chose_renderer(None)


@pytest.mark.parametrize("renderer,hardware", [
    ("ANGLE (NVIDIA, Vulkan 1.4.329 (NVIDIA GeForce RTX 4080), NVIDIA)", True),
    ("ANGLE (Mesa, llvmpipe (LLVM 20.1.2 256 bits), OpenGL 4.5)", False),
    ("ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)), SwiftShader driver)", False),
    ("", False),
])
def test_is_hardware(renderer, hardware):
    assert gpu.is_hardware(renderer) is hardware


def test_no_render_node_never_tries_vulkan(monkeypatch):
    monkeypatch.setattr(gpu, "has_render_node", lambda: False)
    assert gpu.wanted("/usr/bin/google-chrome", None) is False


def test_renderer_memory_follows_chrome_and_survives_damage(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    binary = tmp_path / "chrome"
    binary.write_text("v1")
    assert gpu.recall(str(binary)) is None
    gpu.remember(str(binary), False)
    assert gpu.recall(str(binary)) is False
    binary.write_text("version 2")
    assert gpu.recall(str(binary)) is None
    (tmp_path / "chrome-agent" / "vulkan.json").write_text("not json")
    assert gpu.recall(str(binary)) is None


@pytest.mark.parametrize("args,label,marker", [
    ([], True, False), (["--no-window-border"], False, False),
    (["--no-window-label"], False, False), (["--page-marker"], True, True),
])
def test_cli_launch_options(monkeypatch, args, label, marker):
    got = {}

    async def fake(**kwargs):
        got.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(launcher, "launch_browser", fake)
    with pytest.raises(SystemExit):
        asyncio.run(cli._run_launch(args))
    assert got["window_label"] is label and got["page_marker"] is marker
