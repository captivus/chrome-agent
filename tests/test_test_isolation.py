"""Safety checks for the test harness itself."""

import os

import pytest

from conftest import _configure_test_state


@pytest.mark.parametrize("key", ["CHROME_AGENT_DIR", "CHROME_AGENT_DISPLAY_DIR"])
def test_refuses_state_outside_the_test_root(tmp_path, monkeypatch, key):
    root = tmp_path / "test"
    external = tmp_path / "external"
    external.mkdir()
    marker = external / "record.json"
    marker.write_text("{}")
    other = "CHROME_AGENT_DISPLAY_DIR" if key == "CHROME_AGENT_DIR" else "CHROME_AGENT_DIR"
    monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(key, str(external))

    with pytest.raises(pytest.exit.Exception, match=key):
        _configure_test_state(root)

    assert marker.read_text() == "{}"
    assert not root.exists()


def test_cli_subprocess_inherits_private_roots():
    import subprocess
    import sys

    code = (
        "from chrome_agent.registry import REGISTRY_PATH\n"
        "from chrome_agent.virtual_display import STATE_DIR\n"
        "print(REGISTRY_PATH)\n"
        "print(STATE_DIR)\n"
    )
    if not sys.platform.startswith("linux"):
        pytest.skip("managed virtual displays are Linux-only")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.splitlines() == [
        os.path.join(os.environ["CHROME_AGENT_DIR"], "registry.json"),
        os.environ["CHROME_AGENT_DISPLAY_DIR"],
    ]
