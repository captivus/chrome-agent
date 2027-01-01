"""`launch --webgl`: pages get WebGL on a virtual display when asked, and only then."""
import json
import os
import subprocess
import sys

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent.launcher import WEBGL_ARGS
from chrome_agent.registry import _load_registry

ASK = json.dumps({"expression": "!!document.createElement('canvas').getContext('webgl')", "returnByValue": True})


def agent(cli_env, *args):
    return subprocess.run([sys.executable, "-m", "chrome_agent", *args], env=cli_env, capture_output=True, text=True, timeout=90)


def webgl_of(cli_env, *options):
    launched = agent(cli_env, "launch", "--display", "virtual", *options)
    if launched.returncode:
        pytest.skip("no browser or virtual display here: " + launched.stderr[-200:])
    name = json.loads(launched.stdout)["name"]
    try:
        answer = json.loads(agent(cli_env, name, "Runtime.evaluate", ASK).stdout)
        return answer["result"]["value"]
    finally:
        agent(cli_env, "stop", name)


@pytest.mark.skipif(sys.platform != "linux", reason="virtual displays are Linux only")
def test_software_webgl_only_when_asked(cli_env):
    assert webgl_of(cli_env, "--webgl", "software") is True
    assert webgl_of(cli_env) is False


def test_unknown_choice_is_refused(cli_env):
    refused = agent(cli_env, "launch", "--webgl", "fast")
    assert refused.returncode == 1 and "--webgl takes software or card" in refused.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="virtual displays are Linux only")
def test_a_saved_session_would_not_bring_it_back(cli_env):
    launched = agent(cli_env, "launch", "--display", "virtual", "--webgl", "software")
    if launched.returncode:
        pytest.skip("no browser or virtual display here: " + launched.stderr[-200:])
    name = json.loads(launched.stdout)["name"]
    try:
        entry = json.dumps(_load_registry(os.path.join(cli_env["CHROME_AGENT_DIR"], "registry.json")))
        assert name in entry and "swiftshader" not in entry
    finally:
        agent(cli_env, "stop", name)


def test_choices():
    assert WEBGL_ARGS["software"] == ("--enable-unsafe-swiftshader",)
    # A second --enable-features would be dropped by Chrome when the caller gives one too.
    assert not any("features" in arg for args in WEBGL_ARGS.values() for arg in args)
