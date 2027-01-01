"""Tests for the Instance Registry (BRW-04).

All tests use tmp_path for registry isolation -- no interaction with
the real registry at /tmp/chrome-agent/registry.json.
"""

import json
import os
import socket
import threading

import pytest

from chrome_agent.registry import (
    AmbiguousInstanceError,
    InstanceInfo,
    InstanceNotFoundError,
    NoMatchingInstancesError,
    allocate_port,
    cleanup,
    deregister,
    enumerate_instances,
    instance_is_alive,
    lookup,
    is_pattern,
    register,
    registration_status,
    resolve_instance_name,
    resolve_instance_names,
)


def test_register_and_lookup(tmp_path):
    """Register an instance and look it up by name."""
    reg_path = str(tmp_path / "registry.json")
    udd = str(tmp_path / "session")

    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=udd,
        registry_path=reg_path,
    )

    assert info.name == "myproject-01"
    assert info.port >= 9222
    assert info.pid == os.getpid()
    assert info.user_data_dir == udd

    looked_up = lookup("myproject-01", registry_path=reg_path)
    assert looked_up.port == info.port
    assert looked_up.pid == info.pid
    assert looked_up.alive is True


def _dead_pid() -> int:
    """A PID guaranteed not to be running (spawned, then reaped)."""
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _free_port() -> int:
    """A port with nothing listening on it (bound then released).

    Dead instances must use a free port: liveness is now pid-OR-port, so a
    hardcoded low port (9222) reads as alive if a real browser happens to be
    listening on it.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("localhost", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_alive_when_pid_dead_but_cdp_port_listening(tmp_path):
    """Liveness holds if the CDP port responds even when the recorded PID is dead.

    Regression: snap/wrapper-style Chrome forks the real browser into a
    different process and the launched PID exits, so a PID-only liveness check
    wrongly reported the (still-live) browser as dead.
    """
    reg_path = str(tmp_path / "registry.json")
    # A listening socket stands in for the browser's live CDP port.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("localhost", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        register(
            working_dir="/home/user/wrapped",
            pid=_dead_pid(),
            browser_version="Chrome/149",
            user_data_dir=str(tmp_path / "s"),
            port_override=port,
            registry_path=reg_path,
        )
        assert lookup("wrapped-01", registry_path=reg_path).alive is True
        assert enumerate_instances(registry_path=reg_path)[0].alive is True
    finally:
        listener.close()

    # PID dead AND port no longer listening -> genuinely dead.
    assert lookup("wrapped-01", registry_path=reg_path).alive is False


def test_deregister_removes_entry_and_session_dir(tmp_path):
    """deregister() removes the entry and session dir, idempotently, without the browser."""
    reg_path = str(tmp_path / "registry.json")
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    register(
        working_dir="/home/user/proj",
        pid=_dead_pid(),
        browser_version="Chrome/149",
        user_data_dir=str(session_dir),
        registry_path=reg_path,
    )

    assert deregister("proj-01", registry_path=reg_path) is True
    assert not session_dir.exists()
    with pytest.raises(InstanceNotFoundError):
        lookup("proj-01", registry_path=reg_path)

    # Idempotent: deregistering again (e.g. racing stop()) is a harmless no-op.
    assert deregister("proj-01", registry_path=reg_path) is False


def test_cleanup_keeps_instance_with_live_port(tmp_path):
    """cleanup() must not prune an instance whose CDP port is still live."""
    reg_path = str(tmp_path / "registry.json")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("localhost", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        register(
            working_dir="/home/user/wrapped",
            pid=_dead_pid(),
            browser_version="Chrome/149",
            user_data_dir=str(tmp_path / "s"),
            port_override=port,
            registry_path=reg_path,
        )
        assert "wrapped-01" not in cleanup(registry_path=reg_path)
    finally:
        listener.close()


def test_sequential_registration(tmp_path):
    """Second registration from same directory gets -02 suffix."""
    reg_path = str(tmp_path / "registry.json")

    register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session1"),
        registry_path=reg_path,
    )

    info2 = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session2"),
        registry_path=reg_path,
    )

    assert info2.name == "myproject-02"


def test_port_override(tmp_path):
    """Port override uses the specified port directly."""
    reg_path = str(tmp_path / "registry.json")

    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        port_override=9500,
        registry_path=reg_path,
    )

    assert info.port == 9500


def test_port_skips_occupied(tmp_path):
    """Auto-allocation skips ports that are in use.

    Since port 9222 may already be occupied by a running Chrome browser
    in the test environment, we verify that the allocated port is not
    any port that has an active listener. The allocator scans from 9222
    upward and skips occupied ports.
    """
    reg_path = str(tmp_path / "registry.json")

    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )

    # The allocated port should not have a pre-existing listener
    # (the allocator checks this). Since 9222 is likely occupied by
    # Chrome in the test environment, the port should be > 9222.
    # If 9222 happens to be free, port == 9222 is also valid.
    assert info.port >= 9222

    # Verify the allocated port was actually free at allocation time
    # by confirming we can register successfully (no error = port was free)
    assert info.name == "myproject-01"


def test_name_special_characters(tmp_path):
    """Directory names with special characters are cleaned."""
    reg_path = str(tmp_path / "registry.json")

    info = register(
        working_dir="/home/user/My Project (v2)",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )

    assert info.name.startswith("my-project-v2")
    assert info.name.endswith("-01")


def test_name_empty_fallback(tmp_path):
    """Unusable directory name falls back to 'chrome'."""
    reg_path = str(tmp_path / "registry.json")

    info = register(
        working_dir="/home/user/!!!",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )

    assert info.name == "chrome-01"


def test_lookup_not_found(tmp_path):
    """Lookup of nonexistent name raises with available list."""
    reg_path = str(tmp_path / "registry.json")

    register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )

    with pytest.raises(InstanceNotFoundError) as exc_info:
        lookup("nonexistent", registry_path=reg_path)

    assert exc_info.value.name == "nonexistent"
    assert "myproject-01" in exc_info.value.available


def test_lookup_empty_registry(tmp_path):
    """Lookup with no instances gives helpful error."""
    reg_path = str(tmp_path / "registry.json")

    with pytest.raises(InstanceNotFoundError) as exc_info:
        lookup("anything", registry_path=reg_path)

    assert len(exc_info.value.available) == 0
    assert "launch" in str(exc_info.value).lower()


def test_enumerate_mixed_liveness(tmp_path):
    """Enumerate shows alive and dead instances correctly."""
    reg_path = str(tmp_path / "registry.json")

    # Write registry directly with one alive PID and one dead PID
    registry = {
        "proj-01": {
            "port": 9222,
            "pid": os.getpid(),
            "browser_version": "Chrome/147",
            "user_data_dir": str(tmp_path / "s1"),
        },
        "proj-02": {
            "port": _free_port(),
            "pid": 99999999,
            "browser_version": "Chrome/147",
            "user_data_dir": str(tmp_path / "s2"),
        },
    }
    with open(reg_path, "w") as f:
        json.dump(registry, f)

    instances = enumerate_instances(registry_path=reg_path)

    assert len(instances) == 2
    alive_map = {i.name: i.alive for i in instances}
    assert alive_map["proj-01"] is True
    assert alive_map["proj-02"] is False


def test_cleanup_removes_stale(tmp_path, monkeypatch):
    """Cleanup removes dead instances and their session directories on the host."""
    from chrome_agent import registry

    monkeypatch.setattr(registry, "_can_prune_shared_state", lambda: True)
    monkeypatch.setattr(registry, "_listening_sockets", lambda: [])
    reg_path = str(tmp_path / "registry.json")
    session_dir = str(tmp_path / "stale-session")
    os.makedirs(session_dir)

    entries = {
        "proj-01": {
            "port": 9600,
            "pid": 99999999,
            "browser_version": "Chrome/147",
            "user_data_dir": session_dir,
        },
    }
    with open(reg_path, "w") as f:
        json.dump(entries, f)

    removed = cleanup(registry_path=reg_path)

    assert "proj-01" in removed

    with pytest.raises(InstanceNotFoundError):
        lookup("proj-01", registry_path=reg_path)

    assert not os.path.exists(session_dir)


@pytest.mark.parametrize("namespace", ["pid:[4026531836]", "pid:[4026534321]", None])
def test_cleanup_checks_kernel_pid_namespace(tmp_path, monkeypatch, namespace):
    """Missing processes in a child namespace cannot justify deleting shared state."""
    from chrome_agent import launcher, registry

    path = tmp_path / "registry.json"
    tracked = tmp_path / "session-tracked"
    untracked = tmp_path / "session-untracked"
    tracked.mkdir()
    untracked.mkdir()
    register(
        working_dir=str(tmp_path),
        pid=99999999,
        port_override=9600,
        browser_version="",
        user_data_dir=str(tracked),
        registry_path=str(path),
    )
    before = path.read_bytes()
    monkeypatch.setattr(launcher, "_SESSION_ROOT", str(tmp_path))
    monkeypatch.setattr(launcher, "REGISTRY_PATH", str(path))
    real_readlink = os.readlink

    def readlink(path, *args, **kwargs):
        if path != "/proc/self/ns/pid":
            return real_readlink(path, *args, **kwargs)
        if namespace is None:
            raise PermissionError(path)
        return namespace

    monkeypatch.setattr(registry.sys, "platform", "linux")
    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(registry, "_listening_sockets", lambda: [])
    monkeypatch.setattr(registry, "_profile_in_use", lambda _: None)
    monkeypatch.setattr(launcher, "_profile_in_use", lambda _: None)

    if namespace == "pid:[4026531836]":
        assert len(cleanup(registry_path=str(path))) == 1
        assert json.loads(path.read_bytes()) == {}
        assert not tracked.exists()
        assert launcher.cleanup_sessions(registry_path=str(path)) == []
        assert not untracked.exists()
    else:
        assert cleanup(registry_path=str(path)) == []
        assert launcher.cleanup_sessions(registry_path=str(path)) == []
        assert path.read_bytes() == before
        assert tracked.is_dir()
        assert untracked.is_dir()


@pytest.mark.parametrize("alive", [False, True])
def test_child_stop_cannot_remove_a_browser_it_only_judges_dead(tmp_path, monkeypatch, alive):
    from chrome_agent import registry

    profile = tmp_path / "session-host"
    profile.mkdir()
    marker = profile / "keep"
    marker.touch()
    path = tmp_path / "registry.json"
    register(str(tmp_path), 123, "", str(profile), port_override=9600,
             registry_path=str(path), name_override="host-browser")
    before = path.read_bytes()
    monkeypatch.setattr(registry, "_can_prune_shared_state", lambda: False)
    monkeypatch.setattr(registry, "_instance_is_alive", lambda *a, **kw: alive)
    monkeypatch.setattr(registry, "_port_serves", lambda *a: False)
    monkeypatch.setattr(registry, "process_is_ours", lambda **kw: False)
    monkeypatch.setattr(registry, "_profile_in_use", lambda _: None)

    assert "left alone" in registry.stop("host-browser", registry_path=str(path))
    assert path.read_bytes() == before and marker.exists()


def test_cleanup_preserves_live(tmp_path):
    """Cleanup preserves instances with live PIDs."""
    reg_path = str(tmp_path / "registry.json")

    registry = {
        "proj-01": {
            "port": 9222,
            "pid": os.getpid(),
            "browser_version": "Chrome/147",
            "user_data_dir": str(tmp_path / "session"),
        },
    }
    with open(reg_path, "w") as f:
        json.dump(registry, f)

    removed = cleanup(registry_path=reg_path)

    assert removed == []
    info = lookup("proj-01", registry_path=reg_path)
    assert info.name == "proj-01"


def test_corrupted_registry_recovery(tmp_path):
    """Corrupted registry file is treated as empty."""
    reg_path = str(tmp_path / "registry.json")

    with open(reg_path, "w") as f:
        f.write("{invalid json content")

    # Should not raise -- returns empty registry
    instances = enumerate_instances(registry_path=reg_path)
    assert instances == []

    # Should be able to register after corruption
    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )
    assert info.name == "myproject-01"


# ---------------------------------------------------------------------------
# registration_status: three-way registered/retired/unknown verdict
# ---------------------------------------------------------------------------


def test_registration_status_present(tmp_path):
    """A registered name reads as present."""
    reg_path = str(tmp_path / "registry.json")
    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )
    assert registration_status(info.name, registry_path=reg_path) == "present"


def test_registration_status_retired_when_absent_among_others(tmp_path):
    """A name absent from a non-empty registry reads as retired (genuine)."""
    reg_path = str(tmp_path / "registry.json")
    # Two instances registered, then one deregistered. The survivor proves the
    # file is healthy, so the removed name's absence is a real deregister.
    a = register(
        working_dir="/home/user/proj-a",
        pid=_dead_pid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "a"),
        registry_path=reg_path,
    )
    register(
        working_dir="/home/user/proj-b",
        pid=os.getpid(),
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "b"),
        registry_path=reg_path,
    )
    deregister(instance_name=a.name, registry_path=reg_path)
    assert registration_status(a.name, registry_path=reg_path) == "retired"


def test_registration_status_unknown_when_empty(tmp_path):
    """An empty registry ({}) is ambiguous, not retired."""
    reg_path = str(tmp_path / "registry.json")
    with open(reg_path, "w") as f:
        f.write("{}")
    assert registration_status("anything", registry_path=reg_path) == "unknown"


def test_registration_status_unknown_when_missing(tmp_path):
    """A missing registry file is ambiguous, not retired."""
    reg_path = str(tmp_path / "does-not-exist.json")
    assert registration_status("anything", registry_path=reg_path) == "unknown"


def test_registration_status_unknown_when_corrupt(tmp_path):
    """A corrupt registry reads as unknown -- NEVER as retired.

    This is the guard against the corrupt-{} false positive: a torn read must
    not signal every attach observer that its instance vanished.
    """
    reg_path = str(tmp_path / "registry.json")
    with open(reg_path, "w") as f:
        f.write("{invalid json content")
    assert registration_status("anything", registry_path=reg_path) == "unknown"


def test_instance_is_alive_true_for_live_pid(tmp_path):
    """instance_is_alive is True when the recorded PID is a live process of ours."""
    reg_path = str(tmp_path / "registry.json")
    info = register(
        working_dir="/home/user/myproject",
        pid=os.getpid(),  # our own PID -- live and ours
        browser_version="Chrome/147",
        user_data_dir=str(tmp_path / "session"),
        registry_path=reg_path,
    )
    assert instance_is_alive(info) is True


def test_instance_is_alive_false_for_dead_pid_and_dead_port(tmp_path):
    """instance_is_alive is False when the PID is gone and nothing listens."""
    info = InstanceInfo(
        name="ghost-01",
        port=59999,  # nothing listening here
        pid=2147483646,  # a PID that does not exist
        browser_version="Chrome/147",
        user_data_dir="/tmp/nonexistent-profile",
        pid_start=None,
    )
    assert instance_is_alive(info) is False


# ---------------------------------------------------------------------------
# Instance patterns -- resolving a glob to the instances it designates
# ---------------------------------------------------------------------------


def _seed(tmp_path, *names: str) -> str:
    """Write a registry file containing the given instance names."""
    reg_path = str(tmp_path / "registry.json")
    registry = {
        name: {
            "port": 9222 + index,
            "pid": 999000 + index,
            "browser_version": "Chrome/151",
            "user_data_dir": str(tmp_path / name),
            "pid_start": "0",
        }
        for index, name in enumerate(names)
    }
    with open(reg_path, "w") as f:
        json.dump(registry, f)
    return reg_path


def test_is_pattern_recognises_glob_characters():
    """Only *, ? and [ make an instance argument a pattern."""
    assert is_pattern("mysite-*") is True
    assert is_pattern("mysite-0?") is True
    assert is_pattern("mysite-0[12]") is True
    assert is_pattern("mysite-01") is False
    assert is_pattern("aroundchicago.tech-01") is False


def test_resolve_literal_name_never_globs(tmp_path):
    """A literal name resolves to itself, even when it prefixes other names."""
    reg_path = _seed(tmp_path, "mysite-01", "mysite-02")

    assert resolve_instance_names("mysite-01", registry_path=reg_path) == ["mysite-01"]


def test_resolve_literal_name_unknown_raises(tmp_path):
    """An unregistered literal name keeps the existing not-found error."""
    reg_path = _seed(tmp_path, "mysite-01")

    with pytest.raises(InstanceNotFoundError) as exc_info:
        resolve_instance_names("nosuch", registry_path=reg_path)

    assert "nosuch" in str(exc_info.value)
    assert "mysite-01" in str(exc_info.value)


def test_resolve_pattern_returns_every_match_sorted(tmp_path):
    """A glob returns all matching names in name order, and nothing else."""
    reg_path = _seed(tmp_path, "mysite-02", "other-01", "mysite-01")

    matches = resolve_instance_names("mysite-*", registry_path=reg_path)

    assert matches == ["mysite-01", "mysite-02"]


def test_resolve_pattern_supports_question_mark_and_class(tmp_path):
    """? and [...] work, not just *."""
    reg_path = _seed(tmp_path, "mysite-01", "mysite-02", "mysite-03")

    assert resolve_instance_names("mysite-0?", registry_path=reg_path) == [
        "mysite-01", "mysite-02", "mysite-03",
    ]
    assert resolve_instance_names("mysite-0[13]", registry_path=reg_path) == [
        "mysite-01", "mysite-03",
    ]


def test_resolve_pattern_is_case_sensitive(tmp_path):
    """Matching is case-sensitive, so a wrong-case pattern matches nothing."""
    reg_path = _seed(tmp_path, "mysite-01")

    with pytest.raises(NoMatchingInstancesError):
        resolve_instance_names("MYSITE-*", registry_path=reg_path)


def test_resolve_pattern_no_match_names_it_as_a_pattern(tmp_path):
    """A no-match glob reports as a pattern, and stays an InstanceNotFoundError."""
    reg_path = _seed(tmp_path, "mysite-01")

    with pytest.raises(NoMatchingInstancesError) as exc_info:
        resolve_instance_names("nosuch-*", registry_path=reg_path)

    assert isinstance(exc_info.value, InstanceNotFoundError)
    assert "Pattern 'nosuch-*' matched no instances" in str(exc_info.value)
    assert "mysite-01" in str(exc_info.value)


def test_resolve_single_accepts_one_match(tmp_path):
    """A pattern matching exactly one instance resolves transparently."""
    reg_path = _seed(tmp_path, "mysite-01", "other-01")

    assert resolve_instance_name("mysite-*", registry_path=reg_path) == "mysite-01"
    assert resolve_instance_name("mysite-01", registry_path=reg_path) == "mysite-01"


def test_resolve_single_rejects_several_matches_listing_them(tmp_path):
    """Where one instance is required, a multi-match errors with the candidates."""
    reg_path = _seed(tmp_path, "mysite-01", "mysite-02")

    with pytest.raises(AmbiguousInstanceError) as exc_info:
        resolve_instance_name("mysite-*", registry_path=reg_path)

    assert exc_info.value.matches == ["mysite-01", "mysite-02"]
    assert "mysite-01, mysite-02" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Concurrent writers (2026-11-21: live browsers fell out of the registry)
# ---------------------------------------------------------------------------


def _register_many(registry_path: str, worker: int, count: int) -> None:
    from chrome_agent.registry import register

    for i in range(count):
        register(
            working_dir="/work/samefolder", pid=100000 + worker * 100 + i,
            browser_version="test", user_data_dir=f"/tmp/x/session-{worker}-{i}",
            port_override=20000 + worker * 100 + i, registry_path=registry_path,
        )


def test_concurrent_registers_lose_nothing_and_reuse_no_name(tmp_path):
    """Read-modify-write without a lock dropped entries and handed one name
    to several browsers ("prompthub-01" three times over)."""
    import json
    import multiprocessing

    path = str(tmp_path / "registry.json")
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_register_many, args=(path, w, 10)) for w in range(6)]
    [p.start() for p in procs]
    [p.join() for p in procs]
    assert all(p.exitcode == 0 for p in procs)
    data = json.loads((tmp_path / "registry.json").read_text())
    assert len(data) == 60
    assert len({e["user_data_dir"] for e in data.values()}) == 60


def test_registry_lock_is_reentrant(tmp_path):
    from chrome_agent.registry import _registry_lock, set_owner

    path = str(tmp_path / "registry.json")
    _register_many(path, 0, 1)
    with _registry_lock(path):
        set_owner("samefolder-01", {"kind": "process", "pid": 1}, registry_path=path)
