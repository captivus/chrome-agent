"""One state folder per account (state_dir.py)."""

import os
import stat
import subprocess
import sys

import pytest

from chrome_agent import state_dir

ENV = "CHROME_AGENT_TEST_DIR"


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return str(tmp_path / "chrome-agent")


@pytest.fixture
def own(shared, tmp_path):
    return str(tmp_path / "state" / "chrome-agent")


def _not_ours(monkeypatch, path):
    """``path`` belongs to another account, as far as the check can see."""
    real = state_dir._mine
    monkeypatch.setattr(state_dir, "_mine", lambda p: p != path and real(p))


def test_nobody_has_it_yet(shared):
    assert state_dir.account_dir(shared, ENV) == shared


def test_our_own_shared_folder_is_kept(shared):
    os.mkdir(shared)
    assert state_dir.account_dir(shared, ENV) == shared


def test_another_accounts_folder_is_not_used(shared, own, monkeypatch):
    os.mkdir(shared)
    _not_ours(monkeypatch, shared)
    assert state_dir.account_dir(shared, ENV) == own
    assert stat.S_IMODE(os.stat(own).st_mode) == 0o700


def test_the_answer_does_not_change_when_the_other_folder_goes(shared, own, monkeypatch):
    os.mkdir(shared)
    _not_ours(monkeypatch, shared)
    first = state_dir.account_dir(shared, ENV)
    os.rmdir(shared)
    assert state_dir.account_dir(shared, ENV) == first == own


def test_a_link_planted_at_the_shared_name_is_not_followed(shared, own, tmp_path):
    (tmp_path / "mine").mkdir()
    os.symlink(tmp_path / "mine", shared)
    assert state_dir.account_dir(shared, ENV) == own


def test_the_setting_wins(shared, monkeypatch):
    os.mkdir(shared)
    monkeypatch.setenv(ENV, "/somewhere/else")
    assert state_dir.account_dir(shared, ENV) == "/somewhere/else"


def test_everything_that_keeps_state_follows_it(tmp_path):
    code = (
        "from chrome_agent import registry, launcher, unregistered, snapshot\n"
        "from chrome_agent.human import session\n"
        "print(registry.REGISTRY_PATH, launcher._SESSION_ROOT, unregistered.SESSION_ROOT,"
        " snapshot.STATE_DIR, session.PASTE_LOCK_DIR)\n"
    )
    d = str(tmp_path / "x")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "CHROME_AGENT_DIR": d},
                         capture_output=True, text=True, check=True).stdout.split()
    assert out == [f"{d}/registry.json", d, d, d, d]


def test_first_start_takes_the_shared_folder_at_once(tmp_path, monkeypatch):
    """Two accounts starting together must not both decide on the folder nobody has yet."""
    monkeypatch.delenv("X_DIR", raising=False)
    shared = tmp_path / "chrome-agent"
    assert state_dir.account_dir(str(shared), "X_DIR") == str(shared)
    assert shared.is_dir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "second"))
    monkeypatch.setattr(os, "getuid", lambda uid=os.getuid(): uid + 1)
    assert state_dir.account_dir(str(shared), "X_DIR") == str(tmp_path / "second" / "chrome-agent")


def test_chosen_folder_has_no_trailing_slash(tmp_path, monkeypatch):
    monkeypatch.setenv("X_DIR", f"{tmp_path}/")
    assert state_dir.account_dir("/unused", "X_DIR") == str(tmp_path)


def test_a_home_with_a_space_is_not_used(tmp_path, monkeypatch):
    monkeypatch.delenv("X_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "with space"))
    shared = tmp_path / "chrome-agent"
    shared.mkdir()
    monkeypatch.setattr(os, "getuid", lambda uid=os.getuid(): uid + 1)
    assert state_dir.account_dir(str(shared), "X_DIR") == str(shared)


def test_a_port_served_by_another_account_is_told_apart(monkeypatch):
    import socket

    from chrome_agent.registry import port_listener_is_foreign
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert not port_listener_is_foreign(port)
        monkeypatch.setattr(os, "getuid", lambda uid=os.getuid(): uid + 1)
        assert port_listener_is_foreign(port)
    assert not port_listener_is_foreign(port)
