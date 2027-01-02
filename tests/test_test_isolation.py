"""Safety checks for the test harness itself."""

import os
import subprocess
import sys

import pytest

import isolation


@pytest.mark.parametrize("key", isolation.STATE_LEAVES)
def test_cli_module_refuses_state_outside_the_test_root(tmp_path, monkeypatch, key):
    root = tmp_path / "test"
    external = tmp_path / "external"
    external.mkdir()
    marker = external / "record.json"
    marker.write_text("{}")
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    monkeypatch.setattr(isolation, "linux_seal_root", lambda: root)
    for name, path in isolation.private_test_environment(root).items():
        monkeypatch.setenv(name, path)
    monkeypatch.setenv(key, str(external))

    with pytest.raises(pytest.exit.Exception, match=key):
        isolation.require_cli_seal()
    assert marker.read_text() == "{}"


def test_parent_markers_do_not_establish_isolation(monkeypatch):
    from pathlib import Path

    def mountinfo(_):
        return "1 0 0:1 / /tmp rw - tmpfs tmpfs rw\n"

    monkeypatch.setattr(Path, "read_text", mountinfo)
    monkeypatch.setenv("CHROME_AGENT_TEST_SEAL", "/tmp/chrome-agent-test-state")
    monkeypatch.setenv("CHROME_AGENT_TEST_PARENT_PIDNS", "caller supplied")
    monkeypatch.setenv("CHROME_AGENT_TEST_PARENT_NETNS", "caller supplied")
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux namespace identities")
    with pytest.raises(pytest.exit.Exception, match="isolated.sh"):
        isolation.linux_seal_root()


@pytest.mark.parametrize("caller", [
    ["pid:[4026531836]", "net:[4026531840]", "mnt:[4026531841]"],
    ["pid:[4026532890]", "net:[4026532891]", "mnt:[4026532892]"],
])
def test_seal_distinguishes_the_test_run_from_either_caller(caller):
    current = ["pid:[4026533000]", "net:[4026533001]", "mnt:[4026533002]"]
    isolation._check_namespaces(caller, current)
    current[1] = caller[1]
    with pytest.raises(pytest.exit.Exception, match="net namespace"):
        isolation._check_namespaces(caller, current)


def test_shadowed_mounts_are_not_children_of_the_active_test_tmp():
    mounts = {
        10: (1, "/", "tmpfs", ["rw"]),
        11: (10, "/", "tmpfs", ["rw"]),
        12: (10, "/", "tmpfs", ["rw"]),
        20: (1, "/", "tmpfs", ["rw"]),
        21: (1, "/origin", "ext4", ["ro"]),
    }
    isolation._check_mounts(mounts, 20, 21, 20, 8, 8, 9)
    mounts[11] = (20, "/", "tmpfs", ["rw"])
    with pytest.raises(pytest.exit.Exception, match="active /tmp"):
        isolation._check_mounts(mounts, 20, 21, 20, 8, 8, 9)


def test_cli_fixture_sets_private_roots_without_rewriting_the_caller(cli_env):
    before = os.environ.copy()
    assert all(cli_env[key] != before.get(key) for key in isolation.STATE_LEAVES)
    code = "from chrome_agent.registry import REGISTRY_PATH; print(REGISTRY_PATH)"
    out = subprocess.run([sys.executable, "-c", code], env=cli_env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == os.path.join(cli_env["CHROME_AGENT_DIR"], "registry.json")
    assert os.environ == before



@pytest.mark.skipif(sys.platform.startswith("linux"), reason="non-Linux collection keeps the parent environment")
def test_loading_non_linux_conftest_keeps_parent_environment(cli_env):
    from pathlib import Path

    tests = str(Path(__file__).resolve().parent)
    code = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); "
        "before = os.environ.copy(); import conftest; assert os.environ == before"
    )
    subprocess.run([sys.executable, "-c", code, tests], env=cli_env, check=True)
