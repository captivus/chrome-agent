"""Tests for PID identity and ghost-entry handling.

Covers the namespace-PID ghost scenario: a browser launched from inside a
PID-namespaced sandbox (e.g. an agent CLI's bwrap with --unshare-pid and a
shared /tmp) records a namespace-local PID in the registry. On the host that
PID aliases to an unrelated process -- observed in practice as root kernel
threads -- which the old bare-existence check treated as a live browser
forever: status showed the instance alive, cleanup never reaped it, and
stop's SIGTERM fallback fired at the foreign PID.

All tests use tmp_path registry isolation and monkeypatched os.kill where a
foreign-PID response must be deterministic -- no dependence on host PID layout.
"""

import json
import os
import socket
import subprocess
import sys
import time

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent import registry as reg
from chrome_agent.registry import (
    InstanceNotFoundError,
    allocate_port,
    cleanup,
    enumerate_instances,
    lookup,
    register,
    stop,
)
from chrome_agent.utils import process_is_ours, process_start_time

GHOST_PID = 999999901  # never a real PID in these tests; os.kill is faked for it


def _dead_pid() -> int:
    """A PID guaranteed not to be running (spawned, then reaped)."""
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _free_port() -> int:
    """A port with nothing listening on it (bound then released)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("localhost", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def foreign_pid(monkeypatch):
    """Make GHOST_PID behave like another user's process: unsignalable.

    Mimics what a namespace-local PID aliasing to a root kernel thread does on
    the host. Records every non-zero signal fired at it -- the fix's contract
    is that this list stays empty.
    """
    real_kill = os.kill
    fired: list[tuple[int, int]] = []

    def fake_kill(pid, sig):
        if pid == GHOST_PID:
            if sig != 0:
                fired.append((pid, sig))
            raise PermissionError(1, "Operation not permitted")
        return real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", fake_kill)
    return fired


# --- process identity primitives ---


def test_unsignalable_pid_is_not_ours(foreign_pid):
    """PermissionError means another user's process -- never our browser."""
    assert process_is_ours(pid=GHOST_PID) is False


def test_dead_pid_is_not_ours():
    assert process_is_ours(pid=_dead_pid()) is False


def test_own_pid_is_ours_and_start_token_matches():
    token = process_start_time(pid=os.getpid())
    assert token is not None
    assert process_is_ours(pid=os.getpid()) is True
    assert process_is_ours(pid=os.getpid(), expected_start=token) is True


def test_start_token_mismatch_means_recycled_pid():
    """A live PID with a different start time is a later occupant, not ours."""
    assert process_is_ours(pid=os.getpid(), expected_start="not-the-real-token") is False


def test_start_time_of_dead_pid_is_none():
    assert process_start_time(pid=_dead_pid()) is None


# --- ghost entries in the registry ---


def _write_entry(reg_path, name, *, pid, port, user_data_dir, pid_start=None):
    registry = {}
    if os.path.exists(reg_path):
        with open(reg_path) as f:
            registry = json.load(f)
    registry[name] = {
        "port": port,
        "pid": pid,
        "browser_version": "Chrome/150",
        "user_data_dir": user_data_dir,
        "pid_start": pid_start,
    }
    with open(reg_path, "w") as f:
        json.dump(registry, f)


def test_ghost_entry_reads_dead(tmp_path, foreign_pid):
    """Foreign PID + dead port = dead, not immortal."""
    reg_path = str(tmp_path / "registry.json")
    _write_entry(
        reg_path, "ghost-01",
        pid=GHOST_PID, port=_free_port(), user_data_dir=str(tmp_path / "s"),
    )
    assert lookup("ghost-01", registry_path=reg_path).alive is False
    assert enumerate_instances(registry_path=reg_path)[0].alive is False


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_cleanup_reaps_ghost_entry_and_session_dir(tmp_path, foreign_pid):
    reg_path = str(tmp_path / "registry.json")
    session_dir = tmp_path / "ghost-session"
    session_dir.mkdir()
    _write_entry(
        reg_path, "ghost-01",
        pid=GHOST_PID, port=_free_port(), user_data_dir=str(session_dir),
    )

    assert cleanup(registry_path=reg_path) == ["ghost-01"]
    assert not session_dir.exists()
    with pytest.raises(InstanceNotFoundError):
        lookup("ghost-01", registry_path=reg_path)


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_stop_ghost_cleans_up_without_signalling_foreign_pid(tmp_path, foreign_pid):
    """stop() must never fire a signal at a PID that is not our browser.

    Pre-fix behavior: Browser.close failed (dead port), then the SIGTERM
    fallback fired os.kill(pid, 15) at the foreign PID and stop() died with
    PermissionError, leaving the entry in place.
    """
    reg_path = str(tmp_path / "registry.json")
    session_dir = tmp_path / "ghost-session"
    session_dir.mkdir()
    _write_entry(
        reg_path, "ghost-01",
        pid=GHOST_PID, port=_free_port(), user_data_dir=str(session_dir),
    )

    result = stop(instance_name="ghost-01", registry_path=reg_path)

    assert "cleaned up" in result
    assert foreign_pid == []  # no signal ever fired at the foreign PID
    assert not session_dir.exists()
    with pytest.raises(InstanceNotFoundError):
        lookup("ghost-01", registry_path=reg_path)


def test_recycled_pid_entry_reads_dead(tmp_path):
    """A live PID with a mismatched start token is a recycled PID, not the browser."""
    reg_path = str(tmp_path / "registry.json")
    _write_entry(
        reg_path, "recycled-01",
        pid=os.getpid(), port=_free_port(),
        user_data_dir=str(tmp_path / "s"), pid_start="0",
    )
    assert lookup("recycled-01", registry_path=reg_path).alive is False


def test_launch_records_pid_start_token(tmp_path):
    """register() persists the start token so later checks can detect recycling."""
    reg_path = str(tmp_path / "registry.json")
    token = process_start_time(pid=os.getpid())
    info = register(
        working_dir="/home/user/proj",
        pid=os.getpid(),
        browser_version="Chrome/150",
        user_data_dir=str(tmp_path / "s"),
        registry_path=reg_path,
        pid_start=token,
    )
    assert info.pid_start == token
    assert lookup(info.name, registry_path=reg_path).pid_start == token
    assert lookup(info.name, registry_path=reg_path).alive is True


# --- port attribution ---


@pytest.fixture
def port_with_decoy_owner(tmp_path):
    """A listening port whose 'serving' process advertises another profile dir.

    Models the observed production collision: a ghost entry's recorded port
    claimed since by a different instance's browser. The decoy process carries
    --remote-debugging-port / --user-data-dir in its argv (visible via /proc),
    and a plain socket keeps the port listening.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("localhost", 0))
    listener.listen()
    port = listener.getsockname()[1]
    other_dir = str(tmp_path / "other-profile")
    decoy = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(60)",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={other_dir}",
    ])
    # Wait until /proc shows the decoy's argv
    deadline_pid = decoy.pid
    for _ in range(50):
        if other_dir in reg._cdp_port_claimants(port=port):
            break
    yield port, other_dir
    decoy.kill()
    decoy.wait()
    listener.close()


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_port_claimed_by_other_browser_means_dead(tmp_path, foreign_pid, port_with_decoy_owner):
    """A listener attributed to a different profile dir does not vouch for a ghost."""
    port, other_dir = port_with_decoy_owner
    reg_path = str(tmp_path / "registry.json")
    _write_entry(
        reg_path, "ghost-01",
        pid=GHOST_PID, port=port, user_data_dir=str(tmp_path / "mine"),
    )
    assert lookup("ghost-01", registry_path=reg_path).alive is False


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_stop_never_closes_another_browsers_port(tmp_path, foreign_pid, port_with_decoy_owner):
    """stop() on a collision ghost cleans the entry without touching the port.

    Firing Browser.close at the listener would kill the OTHER instance's
    browser. The fix routes this through ghost cleanup instead.
    """
    port, other_dir = port_with_decoy_owner
    reg_path = str(tmp_path / "registry.json")
    session_dir = tmp_path / "mine"
    session_dir.mkdir()
    _write_entry(
        reg_path, "ghost-01",
        pid=GHOST_PID, port=port, user_data_dir=str(session_dir),
    )

    result = stop(instance_name="ghost-01", registry_path=reg_path)

    assert "cleaned up" in result
    assert foreign_pid == []
    with pytest.raises(InstanceNotFoundError):
        lookup("ghost-01", registry_path=reg_path)


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_port_serving_our_profile_dir_means_alive(tmp_path, foreign_pid):
    """The wrapper-fork case via attribution: dead recorded PID, but the port's
    serving process advertises OUR profile dir -> alive."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("localhost", 0))
    listener.listen()
    port = listener.getsockname()[1]
    my_dir = str(tmp_path / "mine")
    server = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(60)",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={my_dir}",
    ])
    try:
        for _ in range(50):
            if my_dir in reg._cdp_port_claimants(port=port):
                break
        reg_path = str(tmp_path / "registry.json")
        _write_entry(
            reg_path, "forked-01",
            pid=_dead_pid(), port=port, user_data_dir=my_dir,
        )
        assert lookup("forked-01", registry_path=reg_path).alive is True
    finally:
        server.kill()
        server.wait()
        listener.close()


# --- port allocation ---


def test_ghost_entry_does_not_reserve_its_port(monkeypatch, foreign_pid):
    """Pre-fix, a ghost's foreign 'live' PID reserved its port forever."""
    free = _free_port()
    monkeypatch.setattr(reg, "BASE_PORT", free)
    monkeypatch.setattr(reg, "MAX_PORT", free + 5)
    registry = {
        "ghost-01": {
            "port": free,
            "pid": GHOST_PID,
            "browser_version": "Chrome/150",
            "user_data_dir": "/nonexistent",
            "pid_start": None,
        },
    }
    assert allocate_port(registry) == free


# --- session-dir sweep (cleanup_sessions) ---


@pytest.fixture
def session_root(tmp_path, monkeypatch):
    """Redirect the launcher's session root to an isolated directory."""
    from chrome_agent import launcher
    root = tmp_path / "chrome-agent-root"
    root.mkdir()
    monkeypatch.setattr(launcher, "_SESSION_ROOT", str(root))
    return root


def _make_session_dir(root, name, lock_target_pid=None):
    d = root / name
    d.mkdir()
    if lock_target_pid is not None:
        os.symlink(f"testhost-{lock_target_pid}", d / "SingletonLock")
    return d


def test_sweep_keeps_registered_dir_even_with_dead_lock_pid(tmp_path, session_root):
    """A live instance's dir must survive the sweep regardless of its lock PID.

    A sandbox-launched browser's SingletonLock records a namespace-local PID;
    if that aliases to a dead host PID, the pre-fix sweep deleted the profile
    out from under the running browser.
    """
    from chrome_agent.launcher import cleanup_sessions

    reg_path = str(tmp_path / "registry.json")
    live_dir = _make_session_dir(session_root, "session-live", lock_target_pid=_dead_pid())
    _write_entry(
        reg_path, "live-01",
        pid=os.getpid(), port=_free_port(), user_data_dir=str(live_dir),
    )

    cleanup_sessions(registry_path=reg_path)

    assert live_dir.exists()


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_sweep_removes_untracked_dir_with_foreign_lock_pid(tmp_path, session_root, foreign_pid):
    """An untracked dir whose lock PID is not ours is a ghost leftover.

    Pre-fix, the unsignalable foreign PID read as 'running' and the dir was
    kept forever.
    """
    from chrome_agent.launcher import cleanup_sessions

    reg_path = str(tmp_path / "registry.json")
    ghost_dir = _make_session_dir(session_root, "session-ghost", lock_target_pid=GHOST_PID)

    cleanup_sessions(registry_path=reg_path)

    assert not ghost_dir.exists()


def test_sweep_keeps_untracked_dir_with_our_live_lock_pid(tmp_path, session_root):
    from chrome_agent.launcher import cleanup_sessions

    reg_path = str(tmp_path / "registry.json")
    ours_dir = _make_session_dir(session_root, "session-ours", lock_target_pid=os.getpid())

    cleanup_sessions(registry_path=reg_path)

    assert ours_dir.exists()


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_sweep_honors_default_registry_from_isolated_invocation(tmp_path, session_root, monkeypatch):
    """An isolated-registry sweep must not delete default-registry instances' dirs.

    _SESSION_ROOT is shared by all registries. Pre-fix, a cleanup_sessions()
    call with an isolated registry path (tests, tools) treated dirs tracked by
    the DEFAULT registry as untracked and deleted them -- including lock-less
    recreated dirs belonging to live registered browsers.
    """
    from chrome_agent import launcher
    from chrome_agent.launcher import cleanup_sessions

    # A "default" registry tracking a live instance whose dir has no lock
    default_reg = str(tmp_path / "default-registry.json")
    monkeypatch.setattr(launcher, "REGISTRY_PATH", default_reg)
    tracked_dir = _make_session_dir(session_root, "session-tracked")  # no lock
    _write_entry(
        default_reg, "live-01",
        pid=os.getpid(), port=_free_port(), user_data_dir=str(tracked_dir),
    )

    # A dir tracked by NO registry, also lock-less: a genuine orphan
    orphan_dir = _make_session_dir(session_root, "session-orphan")  # no lock

    isolated_reg = str(tmp_path / "isolated-registry.json")
    cleanup_sessions(registry_path=isolated_reg)

    assert tracked_dir.exists()      # protected by the default registry
    assert not orphan_dir.exists()   # genuine orphans still reaped


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_attribution_works_against_a_real_chrome(browser_session):
    """Port attribution must recognize a REAL Chrome's port -> profile dir claim.

    Regression: real Chrome rewrites its argv into a single space-joined
    string in /proc/<pid>/cmdline (one trailing NUL), which a NUL-split
    element match never sees. Decoy processes with well-formed argv passed
    while every actual browser failed attribution.
    """
    assert browser_session.user_data_dir in reg._cdp_port_claimants(port=browser_session.port)


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_our_dir_among_multiple_claimants_means_alive(tmp_path, foreign_pid):
    """Two processes claiming the same port must not mask our own claim.

    Observed in production: two browsers launched with the same
    --remote-debugging-port; attribution must ask 'is OUR dir among the
    claimants', not 'who is THE owner'.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("localhost", 0))
    listener.listen()
    port = listener.getsockname()[1]
    my_dir = str(tmp_path / "mine")
    other_dir = str(tmp_path / "other")
    procs = [
        subprocess.Popen([
            sys.executable, "-c", "import time; time.sleep(60)",
            f"--remote-debugging-port={port}", f"--user-data-dir={d}",
        ])
        for d in (other_dir, my_dir)
    ]
    try:
        for _ in range(50):
            if {my_dir, other_dir} <= reg._cdp_port_claimants(port=port):
                break
        reg_path = str(tmp_path / "registry.json")
        _write_entry(
            reg_path, "contested-01",
            pid=_dead_pid(), port=port, user_data_dir=my_dir,
        )
        assert lookup("contested-01", registry_path=reg_path).alive is True
    finally:
        for p in procs:
            p.kill()
            p.wait()
        listener.close()


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_stop_bind_race_loser_terminates_by_pid_not_by_port(tmp_path, port_with_decoy_owner):
    """A live browser that lost the bind race must be stopped by ITS PID.

    Observed in production: instance B launched with instance A's port; A's
    browser holds the listener, B's runs CDP-less. Pre-fix, stop(B) fired
    Browser.close at the port -- killing A's browser. Post-fix it terminates
    B's own (verified) process and never touches the port.
    """
    port, other_dir = port_with_decoy_owner
    # A live own-user process standing in for the CDP-less browser
    zombie = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        reg_path = str(tmp_path / "registry.json")
        session_dir = tmp_path / "mine"
        session_dir.mkdir()
        _write_entry(
            reg_path, "raceloser-01",
            pid=zombie.pid, port=port, user_data_dir=str(session_dir),
        )

        result = stop(instance_name="raceloser-01", registry_path=reg_path)

        assert "terminated by PID" in result
        zombie.wait(timeout=5)  # SIGTERM landed on the right process
        with pytest.raises(InstanceNotFoundError):
            lookup("raceloser-01", registry_path=reg_path)
    finally:
        if zombie.poll() is None:
            zombie.kill()
            zombie.wait()


@pytest.fixture
def stuck_browser(tmp_path, monkeypatch):
    """A live process of ours that ignores SIGTERM, registered with a profile that holds a sign-in."""
    monkeypatch.setattr(reg, "_CLOSE_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(reg, "_TERM_SECONDS", 0.3, raising=False)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import signal,time; signal.signal(15, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE,
    )
    proc.stdout.readline()
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "Cookies").write_text("signed in")
    reg_path = str(tmp_path / "registry.json")
    yield proc, profile, reg_path
    proc.kill()
    proc.wait()


def _register_stuck(proc, profile, reg_path, port):
    _write_entry(reg_path, "stuck-01", pid=proc.pid, port=port, user_data_dir=str(profile))


def test_stop_keeps_the_profile_of_a_browser_that_does_not_close(stuck_browser, monkeypatch):
    proc, profile, reg_path = stuck_browser
    with socket.socket() as listener:  # answers nothing: the browser hangs
        listener.bind(("localhost", 0))
        port = listener.getsockname()[1]
    _register_stuck(proc, profile, reg_path, port)
    monkeypatch.setattr(reg, "_instance_is_alive", lambda *a, **k: True)
    with pytest.raises(RuntimeError, match=str(proc.pid)):
        stop(instance_name="stuck-01", registry_path=reg_path)
    assert (profile / "Cookies").read_text() == "signed in"
    assert lookup("stuck-01", registry_path=reg_path).pid == proc.pid
    proc.kill()
    proc.wait()
    assert "Stopped" in stop(instance_name="stuck-01", registry_path=reg_path)
    assert not profile.exists()


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")
def test_stop_keeps_the_profile_when_the_port_belongs_to_another_browser(stuck_browser, port_with_decoy_owner):
    proc, profile, reg_path = stuck_browser
    _register_stuck(proc, profile, reg_path, port_with_decoy_owner[0])
    with pytest.raises(RuntimeError):
        stop(instance_name="stuck-01", registry_path=reg_path)
    assert (profile / "Cookies").exists()


def test_the_supervisor_leaves_a_browser_that_closed_its_port_but_still_runs(stuck_browser):
    proc, profile, reg_path = stuck_browser
    _register_stuck(proc, profile, reg_path, 1)
    assert reg.deregister("stuck-01", registry_path=reg_path) is False
    assert (profile / "Cookies").exists()
    proc.kill()
    proc.wait()
    assert reg.deregister("stuck-01", registry_path=reg_path) is True
    assert not profile.exists()


# --- a browser that is not the recorded process, a contested port, a name used again ---

_SERVES = """
import asyncio, json, os, sys, websockets
port, mark, answer = int(sys.argv[1]), sys.argv[2], sys.argv[3]
def version(connection, request):
    if request.path == "/json/version":
        return connection.respond(200, json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/cdp"}))
async def cdp(ws):
    async for raw in ws:
        open(mark, "w").write(json.loads(raw)["method"])
        if answer == "yes":
            await ws.send(json.dumps({"id": json.loads(raw)["id"], "result": {}}))
async def main():
    async with websockets.serve(cdp, "127.0.0.1", port, process_request=version):
        print("up", flush=True)
        await asyncio.Future()
asyncio.run(main())
"""


@pytest.fixture
def stand_in(tmp_path):
    """Start stand-ins for browsers that name a port and a profile; ``answer`` makes one serve the port, and note what it is asked."""
    started = []

    def start(port, profile, answer=None, names_port=None):
        profile.mkdir(exist_ok=True)
        (profile / "Cookies").write_text("signed in")
        code = ["-c", _SERVES, str(port), str(tmp_path / f"asked-{profile.name}"), answer] if answer else [
            "-c", "import time; print('up', flush=True); time.sleep(60)"]
        proc = subprocess.Popen(
            [sys.executable, *code, f"--remote-debugging-port={port if names_port is None else names_port}",
             f"--user-data-dir={profile}"], stdout=subprocess.PIPE)
        started.append(proc)
        proc.stdout.readline()
        return proc

    yield start
    for proc in started:
        proc.kill()
        proc.wait()


@pytest.fixture
def quick(monkeypatch):
    for name in ("_CLOSE_SECONDS", "_TERM_SECONDS", "_ANSWER_SECONDS"):
        monkeypatch.setattr(reg, name, 0.4)


needs_proc = pytest.mark.skipif(not os.path.isdir("/proc"), reason="requires /proc for attribution")


@needs_proc
@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_a_browser_started_through_a_wrapper_keeps_its_profile_until_it_is_gone(tmp_path, stand_in, quick):
    port, mine, reg_path = _free_port(), tmp_path / "mine", str(tmp_path / "registry.json")
    browser = stand_in(port, mine, "yes")
    _write_entry(reg_path, "b-01", pid=_dead_pid(), port=port, user_data_dir=str(mine))
    with pytest.raises(reg.StillRunningError, match=str(browser.pid)):
        stop("b-01", registry_path=reg_path)
    assert (tmp_path / "asked-mine").read_text() == "Browser.close"
    assert browser.poll() is None and (mine / "Cookies").exists()
    browser.kill()
    browser.wait()
    stop("b-01", registry_path=reg_path)
    assert not mine.exists()


@needs_proc
def test_a_browser_that_closed_its_port_but_still_runs_is_not_cleaned_up(tmp_path, stand_in, quick):
    port, mine, reg_path = _free_port(), tmp_path / "mine", str(tmp_path / "registry.json")
    stand_in(port, mine)
    _write_entry(reg_path, "b-01", pid=_dead_pid(), port=port, user_data_dir=str(mine))
    assert reg.cleanup(registry_path=reg_path) == []
    assert reg.deregister("b-01", registry_path=reg_path) is False
    assert (mine / "Cookies").exists()


@needs_proc
def test_a_command_that_only_mentions_a_profile_does_not_use_it(tmp_path):
    shell = subprocess.Popen(["bash", "-c", f"sleep 60; : --user-data-dir={tmp_path} "])
    try:
        assert reg._profile_in_use(str(tmp_path)) is None
    finally:
        shell.kill()
        shell.wait()


@needs_proc
@pytest.mark.parametrize("names_port", [None, 0])  # 0: Chrome chose the port itself, so its command line does not tell
def test_stop_asks_only_the_browser_that_holds_the_port(tmp_path, stand_in, quick, names_port):
    port, reg_path = _free_port(), str(tmp_path / "registry.json")
    other = stand_in(port, tmp_path / "other", "yes", names_port)
    mine = stand_in(port, tmp_path / "mine")
    _write_entry(reg_path, "b-01", pid=mine.pid, port=port, user_data_dir=str(tmp_path / "mine"))
    assert "terminated by PID" in stop("b-01", registry_path=reg_path)
    assert mine.wait(timeout=5) is not None
    assert other.poll() is None and not (tmp_path / "asked-other").exists()


@needs_proc
def test_save_refuses_a_browser_whose_port_another_one_holds(tmp_path, stand_in, monkeypatch):
    from chrome_agent import snapshot

    port, reg_path = _free_port(), str(tmp_path / "registry.json")
    other = stand_in(port, tmp_path / "other", "yes")
    mine = stand_in(port, tmp_path / "mine")
    _write_entry(reg_path, "b-01", pid=mine.pid, port=port, user_data_dir=str(tmp_path / "mine"))
    monkeypatch.setattr(reg, "REGISTRY_PATH", reg_path)
    with pytest.raises(snapshot.SnapshotError, match="another browser"):
        snapshot.plan_save("b-01")
    assert snapshot._chrome_main_pid(port, str(tmp_path / "mine")) == mine.pid
    plan = snapshot.SavePlan("b-01", {}, port, mine.pid, str(tmp_path / "mine"), str(tmp_path / "mine"), None, {})
    with pytest.raises(snapshot.SnapshotError, match="not stopped"):
        snapshot._stop_for_save(plan)
    assert mine.poll() is None and other.poll() is None and not (tmp_path / "asked-other").exists()


@pytest.mark.parametrize("way", ["stop", "deregister"])
def test_a_name_used_again_while_waiting_keeps_the_newer_browsers_profile(tmp_path, monkeypatch, way):
    reg_path, old, new = str(tmp_path / "registry.json"), tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    _write_entry(reg_path, "b-01", pid=_dead_pid(), port=_free_port(), user_data_dir=str(old))

    def meanwhile(*args):  # another command frees the name, and a new browser takes it
        _write_entry(reg_path, "b-01", pid=os.getpid(), port=1, user_data_dir=str(new))
        return True

    monkeypatch.setattr(reg, "_gone_within", meanwhile)
    if way == "stop":
        monkeypatch.setattr(reg, "_instance_is_alive", lambda *a, **k: True)
        monkeypatch.setattr(reg, "process_is_ours", lambda **k: False)
    getattr(reg, way)("b-01", registry_path=reg_path)
    assert new.exists() and reg._load_registry(reg_path)["b-01"]["user_data_dir"] == str(new)


@needs_proc
def test_a_browser_that_never_answers_does_not_hold_up_stop(tmp_path, stand_in, quick):
    port, mine, reg_path = _free_port(), tmp_path / "mine", str(tmp_path / "registry.json")
    browser = stand_in(port, mine, "no")
    _write_entry(reg_path, "b-01", pid=browser.pid, port=port, user_data_dir=str(mine))
    began = time.monotonic()
    assert "Stopped" in stop("b-01", registry_path=reg_path)
    assert time.monotonic() - began < 15 and browser.wait(timeout=5) is not None


@needs_proc
@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_a_profile_in_use_is_kept_when_another_browser_took_the_port(tmp_path, stand_in, quick):
    port, mine, reg_path = _free_port(), tmp_path / "mine", str(tmp_path / "registry.json")
    other = stand_in(port, tmp_path / "other", "yes")
    helper = stand_in(1, mine)
    _write_entry(reg_path, "b-01", pid=_dead_pid(), port=port, user_data_dir=str(mine))
    assert reg.cleanup(registry_path=reg_path) == []
    with pytest.raises(reg.StillRunningError, match=str(helper.pid)):
        stop("b-01", registry_path=reg_path)
    assert (mine / "Cookies").exists() and other.poll() is None and not (tmp_path / "asked-other").exists()
    helper.kill()
    helper.wait()
    assert reg.cleanup(registry_path=reg_path) == ["b-01"] and not mine.exists()


@needs_proc
@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_sweep_keeps_an_unlisted_profile_without_a_lock_while_a_browser_runs_on_it(tmp_path, session_root, stand_in):
    from chrome_agent.launcher import cleanup_sessions

    reg_path, profile = str(tmp_path / "registry.json"), session_root / "session-unlisted"
    browser = stand_in(_free_port(), profile)
    cleanup_sessions(registry_path=reg_path)
    assert (profile / "Cookies").exists()
    browser.kill()
    browser.wait()
    cleanup_sessions(registry_path=reg_path)
    assert not profile.exists()


@pytest.mark.usefixtures("initial_pid_namespace_registry")
def test_an_old_entry_without_a_profile_can_be_forgotten(tmp_path):
    reg_path = str(tmp_path / "registry.json")
    with open(reg_path, "w") as f:
        json.dump({"b-01": {"port": _free_port(), "pid": _dead_pid()}}, f)
    assert "already dead" in stop("b-01", registry_path=reg_path)
    assert reg._load_registry(reg_path) == {}
