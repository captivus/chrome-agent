"""`launch --webgl`: pages get WebGL on a virtual display when asked, and only then."""
import json
import subprocess
import sys

import pytest

from chrome_agent.launcher import WEBGL_ARGS
from chrome_agent.registry import _load_registry, _resolve_path

ASK = json.dumps({"expression": "!!document.createElement('canvas').getContext('webgl')", "returnByValue": True})


def agent(*args):
    return subprocess.run([sys.executable, "-m", "chrome_agent", *args], capture_output=True, text=True, timeout=90)


def webgl_of(*options):
    launched = agent("launch", "--display", "virtual", *options)
    if launched.returncode:
        pytest.skip("no browser or virtual display here: " + launched.stderr[-200:])
    name = json.loads(launched.stdout)["name"]
    try:
        answer = json.loads(agent(name, "Runtime.evaluate", ASK).stdout)
        return answer["result"]["value"]
    finally:
        agent("stop", name)


@pytest.mark.skipif(sys.platform != "linux", reason="virtual displays are Linux only")
def test_software_webgl_only_when_asked():
    assert webgl_of("--webgl", "software") is True
    assert webgl_of() is False


def test_unknown_choice_is_refused():
    refused = agent("launch", "--webgl", "fast")
    assert refused.returncode == 1 and "--webgl takes software or card" in refused.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="virtual displays are Linux only")
def test_a_saved_session_would_not_bring_it_back():
    launched = agent("launch", "--display", "virtual", "--webgl", "software")
    if launched.returncode:
        pytest.skip("no browser or virtual display here: " + launched.stderr[-200:])
    name = json.loads(launched.stdout)["name"]
    try:
        entry = json.dumps(_load_registry(_resolve_path(None)))
        assert name in entry and "swiftshader" not in entry
    finally:
        agent("stop", name)


def test_choices():
    assert WEBGL_ARGS["software"] == ("--enable-unsafe-swiftshader",)
    # A second --enable-features would be dropped by Chrome when the caller gives one too.
    assert not any("features" in arg for args in WEBGL_ARGS.values() for arg in args)
