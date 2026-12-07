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
