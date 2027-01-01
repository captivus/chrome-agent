"""A launched browser outlives the command that launched it.

Codex ends every command it runs by killing the command's process group,
sandboxed or not. Before 2026-12-07 Chrome stayed in the launching command's
process group, so a Codex agent's `chrome-agent launch` returned an instance
whose browser was already gone ("No browser listening on port ..."). The
launch here runs in a child process in a group of its own, as Codex runs a
command; the group is killed the moment launch returns, and the browser must
still answer.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent.registry import stop
from test_occlusion import display_dir, stand_in_desktop  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("Xvfb") is None
    or shutil.which("google-chrome") is None and shutil.which("chromium") is None,
    reason="needs Linux with Xvfb and Chrome",
)

CHILD = """
import asyncio, json, sys
import chrome_agent.launcher as launcher
from chrome_agent import registry
registry.BASE_PORT, registry.MAX_PORT = 9600, 9700  # as in conftest.py: not real browsers' ports
info = asyncio.run(launcher.launch_browser(registry_path=sys.argv[1], instance_name="own-session-01",
    working_dir=sys.argv[2], display="virtual", profile_dir=sys.argv[3]))
print(json.dumps({"port": getattr(info, "port", None) or info["port"]}), flush=True)
"""


def test_the_browser_survives_its_launchers_process_group_being_killed(tmp_path, display_dir, stand_in_desktop):
    registry = str(tmp_path / "registry.json")
    profile = tempfile.mkdtemp(prefix="own-session-test-", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
    child = subprocess.Popen([sys.executable, "-c", CHILD, registry, str(tmp_path), profile],
                             stdout=subprocess.PIPE, text=True, start_new_session=True, env=dict(os.environ))
    try:
        port = json.loads(child.stdout.readline())["port"]
        child.wait(timeout=30)
        try:
            os.killpg(child.pid, signal.SIGKILL)  # as Codex does when the command ends
        except ProcessLookupError:
            pass
        time.sleep(1.5)
        out = subprocess.run(["curl", "-s", "-m", "5", f"http://127.0.0.1:{port}/json/version"],
                             capture_output=True, text=True)
        assert "Browser" in out.stdout, out
    finally:
        try:
            stop(instance_name="own-session-01", registry_path=registry)
        except Exception:
            pass
        shutil.rmtree(profile, ignore_errors=True)


# ---- the startup guard (review of 8255123: an interrupted launch left a browser nothing would end) ----

def _stand_in(tmp_path):
    import os, sys, subprocess
    p = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
    from chrome_agent.utils import process_start_time
    import time
    for _ in range(50):
        start = process_start_time(pid=p.pid)
        if start:
            return p, start
        time.sleep(0.02)
    raise AssertionError("no start time")


def _gone(p, seconds=10.0):
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if p.poll() is not None:
            return True
        time.sleep(0.05)
    return False


def test_a_released_guard_leaves_the_browser_running(tmp_path):
    from chrome_agent.startup_guard import StartupGuard
    p, start = _stand_in(tmp_path)
    try:
        g = StartupGuard.start(p.pid, start)
        guard = g.proc
        g.release()
        assert guard.wait(timeout=10) == 0
        assert not _gone(p, 1.0)
    finally:
        p.kill(); p.wait()


def test_an_abandoned_guard_ends_the_browser(tmp_path):
    from chrome_agent.startup_guard import StartupGuard
    p, start = _stand_in(tmp_path)
    try:
        StartupGuard.start(p.pid, start).abandon()
        assert _gone(p)
    finally:
        if p.poll() is None:
            p.kill(); p.wait()


def test_a_launcher_killed_with_its_group_has_its_browser_ended(tmp_path):
    """The launcher holds the guard's input; killed (group and all) before the handoff, the guard ends the browser."""
    import os, signal, subprocess, sys
    p, start = _stand_in(tmp_path)
    src = os.path.join(os.path.dirname(__file__), "..", "src")
    launcher = subprocess.Popen([sys.executable, "-c",
                                 "import sys, signal; sys.path.insert(0, sys.argv[1]);"
                                 "from chrome_agent.startup_guard import StartupGuard;"
                                 "g = StartupGuard.start(int(sys.argv[2]), sys.argv[3]); print('ready', flush=True); signal.pause()",
                                 src, str(p.pid), start], stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert launcher.stdout.readline().strip() == b"ready"
        os.killpg(launcher.pid, signal.SIGKILL)
        launcher.wait(timeout=10)
        assert _gone(p)
    finally:
        if p.poll() is None:
            p.kill(); p.wait()


def test_a_guard_never_ends_another_process_on_a_reused_pid(tmp_path):
    from chrome_agent.startup_guard import end_browser
    p, start = _stand_in(tmp_path)
    try:
        end_browser(p.pid, start + "0")  # another start time: not the browser it guarded
        assert not _gone(p, 0.5)
    finally:
        p.kill(); p.wait()
