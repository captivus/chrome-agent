"""Browser launch and session management.

Finds Chrome/Chromium on the system, launches it with CDP enabled,
waits for the port to become ready, and manages session directories.
No Playwright dependency -- uses subprocess directly.
"""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile

from . import state_dir
from .connection import check_cdp_port
from .registry import _profile_in_use, REGISTRY_PATH, InstanceInfo, allocate_port, register, cleanup
from .registry import _load_registry, _resolve_path
from .state_dir import STATE_DIR
from .processes import own_session
from .utils import process_is_ours, process_is_running, process_start_time, release_lock, take_lock

logger = logging.getLogger(__name__)

_SESSION_ROOT = STATE_DIR

# Seconds a launch waits for another launch to get its browser up before going
# ahead without the lock (a launch holds it for at most its 30 s start timeout).
_LAUNCH_LOCK_WAIT = 45.0


async def _acquire_launch_lock() -> int | None:
    """Take the launch lock (a lock file in the session root); None if it
    cannot be had (unwritable root, or the wait ran out)."""
    lock_path = os.path.join(_SESSION_ROOT, "launch.lock")
    if not state_dir.may_change_state(lock_path):
        raise PermissionError("Cannot lock browser profiles outside the visible chrome-agent state")
    try:
        os.makedirs(_SESSION_ROOT, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o664)
    except OSError:
        return None
    deadline = asyncio.get_event_loop().time() + _LAUNCH_LOCK_WAIT
    while True:
        taken = take_lock(fd, wait=False)
        if taken:
            return fd
        if taken is None:
            os.close(fd)
            return None
        if asyncio.get_event_loop().time() >= deadline:
            logger.warning("Launch lock still held after %.0fs; launching without it", _LAUNCH_LOCK_WAIT)
            os.close(fd)
            return None
        await asyncio.sleep(0.1)


def _release_launch_lock(fd: int | None) -> None:
    if fd is not None:
        release_lock(fd)


class BrowserNotFoundError(Exception):
    """Chrome/Chromium binary not found on the system."""

    def __init__(self, searched_paths: list[str]):
        self.searched_paths = searched_paths
        paths_str = "\n  ".join(searched_paths)
        super().__init__(
            f"Chrome/Chromium not found. Searched:\n  {paths_str}"
        )


def find_chrome_binary() -> str | None:
    """Search platform-specific paths for Chrome/Chromium.

    Returns the path to the first found executable, or None.
    """
    candidates = _platform_candidates()
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _platform_candidates() -> list[str]:
    """Return platform-specific Chrome/Chromium binary paths."""
    if sys.platform == "linux":
        return [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium-browser",
            "/usr/bin/chromium",
            "/snap/bin/chromium",
        ]
    elif sys.platform == "darwin":
        return [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            # where somebody who may not write to /Applications puts it
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
    elif sys.platform == "win32":
        return [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            # where Chrome's installer puts it for somebody without administrator rights
            os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
                         r"Google\Chrome\Application\chrome.exe"),
        ]
    return []


# Chrome flags every headed browser off the user's screen gets (see
# launch_browser). Background-tab throttling is left as ordinary Chrome has
# it: a hidden tab is brought to front before real input, as a person would.
OFFSCREEN_ARGS = ("--disable-backgrounding-occluded-windows",)


# An HTTP proxy carries no UDP, so WebRTC goes round it: straight from this
# computer to whatever STUN or TURN server a page names, showing the page the
# address the proxy was meant to hide. With this policy WebRTC may use the
# proxy only. Chrome still opens localhost and link-local (169.254.x.x)
# addresses without the proxy: those never leave the local network.
PROXIED_ARGS = ("--webrtc-ip-handling-policy=disable_non_proxied_udp",)
PROXY_SWITCHES = ("proxy-server", "proxy-pac-url", "proxy-auto-detect")


# On a virtual display Chrome gives pages no WebGL. Some sites refuse such a browser: measured
# 2026-12-23 on a full-page Cloudflare check, where four addresses that refused it let the same
# browser in once it had WebGL. Off by default, because Chromium calls software WebGL (SwiftShader)
# a high security risk, not meant for untrusted pages (its docs/gpu/swiftshader.md). "card" draws
# with the graphics card through Vulkan and overrides Chrome's list of blocked drivers.
WEBGL_ARGS = {
    "software": ("--enable-unsafe-swiftshader",),
    "card": ("--ignore-gpu-blocklist", "--use-angle=vulkan"),
}


def names_a_proxy(chrome_args: list[str] | None) -> bool:
    """Whether Chrome would take a proxy from these arguments. Read as Chrome reads them: outer
    whitespace trimmed, one dash or two, and nothing after a bare ``--`` is a switch."""
    for arg in chrome_args or []:
        arg = arg.strip()
        if arg == "--":
            return False
        name = arg.partition("=")[0]
        if name.startswith("-") and name.removeprefix("-").removeprefix("-") in PROXY_SWITCHES:
            return True
    return False


def offscreen_display(display: str | None) -> bool:
    """Whether ``display`` is a virtual X server (an Xvfb), off the user's screen."""
    if not display or not sys.platform.startswith("linux"):
        return False
    from .desktop import virtual_display_server
    return virtual_display_server(display) is not None


async def launch_browser(
    port_override: int | None = None,
    fingerprint: str | None = None,
    headless: bool = False,
    pin_to_desktop: bool = True,
    working_dir: str | None = None,
    registry_path: str | None = None,
    extra_args: list[str] | None = None,
    window_border: bool = True,
    webgl: str | None = None,
    profile_dir: str | None = None,
    instance_name: str | None = None,
    desktop: int | None = None,
    env_overrides: dict[str, str] | None = None,
    display: str | None = None,
    owner: dict | None = None,
    audio: str = "silent",
    mic: str = "silent",
    quiet_page: bool = False,
    workspace: int | str | None = None,
) -> InstanceInfo:
    """Launch Chrome with CDP enabled and register as a named instance.

    Finds the Chrome binary, auto-allocates a port (or uses port_override),
    starts Chrome with --remote-debugging-port, waits for the port to be
    ready, registers the instance in the registry, and optionally applies
    a fingerprint profile.

    Session data is stored under the state folder (state_dir.py), in session-<id>/.
    The browser continues running after this function returns.

    Restoring a saved session reuses this path with a few overrides:
    ``profile_dir`` is an already-populated profile to launch on instead of a
    fresh one, ``instance_name`` is the exact name to register (instead of one
    derived from the working directory), ``desktop`` is the virtual desktop to
    place the window on (instead of the launching terminal's), and
    ``env_overrides`` restores environment such as a fingerprint's TZ.

    ``webgl`` ("software" or "card") gives pages WebGL on a virtual display;
    None, the default, leaves Chrome as it is (see WEBGL_ARGS).

    ``display`` places a headed browser: "virtual" puts it on a virtual X
    display chrome-agent manages (see virtual_display.py), "desktop" or None
    on the DISPLAY this process inherited. (Resolving the default -- virtual
    for an agent, desktop for the user's terminal -- is the CLI's job.)
    ``owner`` is the record of the agent session the browser belongs to (see
    owner.py); the supervisor stops the browser once that session has ended.
    ``audio`` "silent" (the default) sends the browser's sound to a silent
    sink, "speakers" to the user's default output; ``mic`` "silent" (the
    default) gives it a silent microphone, "real" the user's default input
    (see audio.py). Neither is recorded for a restore: a restored or moved
    browser is silent unless its restore asks otherwise.
    ``quiet_page`` leaves every page untouched: no border, badge or title
    prefix (it implies ``window_border=False``), and the instance is recorded
    as ``quiet_page`` so one-shots refuse page-observable commands (quiet.py).
    It is kept in the launch record, so save/restore keeps it.
    ``workspace`` (a number, or "spare" for the highest-numbered workspace
    with no window on it) puts a desktop browser's window on that workspace
    before it is first shown, without focus (see workspace.py); the result
    is on the returned InstanceInfo as ``placement``.

    Returns InstanceInfo with name, port, pid, browser_version, user_data_dir.

    Raises BrowserNotFoundError if Chrome is not installed.
    Raises RuntimeError if no ports are available.
    Raises TimeoutError if the browser doesn't start within 30 seconds.
    """

    # Phase 1: Find Chrome binary
    binary = find_chrome_binary()
    if binary is None:
        raise BrowserNotFoundError(searched_paths=_platform_candidates())

    # A virtual display is found or started before anything else, so a
    # missing Xvfb fails the launch before a profile is created.
    # A workspace is chosen before anything starts, so a bad one fails the launch cleanly.
    workspace_target = None
    if workspace is not None:
        from .workspace import WorkspaceError, choose
        if isinstance(workspace, str):
            from .workspace import parse_workspace
            workspace = parse_workspace(workspace)
        if headless or display == "virtual":
            raise WorkspaceError("--workspace places a window on your desktop: it needs --display desktop, not "
                                 + ("--headless" if headless else "a virtual display"))
        workspace_target = choose(workspace, os.environ.get("DISPLAY"))

    from .workspace import effective_profile

    requested_profile = effective_profile(extra_args or []) or profile_dir or _SESSION_ROOT
    if not state_dir.may_change_state(_SESSION_ROOT, _resolve_path(registry_path), requested_profile):
        raise PermissionError("Cannot launch into shared chrome-agent state from this process view")

    virtual_display = None
    if display == "virtual" and not headless:
        from .virtual_display import acquire_display
        virtual_display = acquire_display()


    # Phases 2-5 hold the launch lock: from choosing a port until our Chrome
    # serves it. Concurrent launches (parallel test workers, several agents)
    # otherwise all chose the same free port; the losers' Chrome fell back to
    # [::1], out of reach, while their launch saw the winner's port answer,
    # registered it as theirs and started a second supervisor on the winner
    # -- two labellers on one tab, the runaway title loop of 2026-11-21.
    lock_fd = await _acquire_launch_lock()
    guard = None
    try:
        # Prune truly-dead instances first (fallback for browsers whose supervisor
        # was killed, and for headless instances which have no supervisor), and
        # sweep any orphaned session directories (e.g. a browser that held its
        # profile files past the supervisor's removal window). With the pid-OR-port
        # liveness check and the SingletonLock pid check, this only removes
        # genuinely-gone browsers, and it frees their names/ports for reuse.
        # A restore's pre-extracted profile is not registered yet and carries no
        # SingletonLock, so the orphan sweep must be told to leave it alone.
        # It runs under the launch lock: a concurrent launch's fresh profile has
        # no SingletonLock until its Chrome starts, and the sweep deleted it.
        cleanup_sessions(
            registry_path=registry_path,
            keep={profile_dir} if profile_dir is not None else None,
        )

        # Phase 2: Allocate port
        if port_override is not None:
            port = port_override
        else:
            reg_path = _resolve_path(registry_path)
            registry_data = _load_registry(reg_path)
            # Keep clear of the ports the last `save --all` batch will be restored
            # onto, so a fresh launch after a reboot does not take one first.
            from .snapshot import reserved_ports
            port = allocate_port(registry=registry_data, reserved=reserved_ports())

        # Phase 3: Prepare launch arguments
        os.makedirs(_SESSION_ROOT, exist_ok=True)
        if profile_dir is not None:
            session_dir = profile_dir
        else:
            session_dir = tempfile.mkdtemp(prefix="session-", dir=_SESSION_ROOT)

            # Write Chrome preferences to disable password save prompts
            default_dir = os.path.join(session_dir, "Default")
            os.makedirs(default_dir, exist_ok=True)
            prefs = {
                "credentials_enable_service": False,
                "profile": {
                    "password_manager_enabled": False,
                },
            }
            with open(os.path.join(default_dir, "Preferences"), "w") as f:
                json.dump(prefs, f)

        args = [
            binary,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={session_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--password-store=basic",
        ]
        if headless:
            args.append("--headless=new")
        if extra_args:
            args.extend(extra_args)

        # Apply fingerprint via Chrome command-line flags (persistent). Every
        # switch chrome-agent adds from here on goes right after the executable
        # (insert_chrome_args), never relative to what the caller passed: a
        # caller's `--` (or ' -- ', which Chrome trims) ends Chrome's switches.
        from .audio import insert_chrome_args
        env = os.environ.copy()
        env.update(env_overrides or {})
        if not state_dir.may_change_state():
            env["CHROME_CONFIG_HOME"] = os.path.join(_SESSION_ROOT, "chrome-config")
        fp_profile = None
        fp_args = []
        if fingerprint is not None:
            from .fingerprint import load_fingerprint
            fp_profile = load_fingerprint(path=fingerprint)
            fp_args = [
                f"--user-agent={fp_profile.user_agent}",
                f"--window-size={fp_profile.viewport['width']},{fp_profile.viewport['height']}",
                f"--lang={fp_profile.locale}",
            ]
            insert_chrome_args(args, fp_args)
            env["TZ"] = fp_profile.timezone

        # What a saved session needs to relaunch this browser the same way: the
        # Chrome flags beyond the fixed base (fingerprint flags resolved, so a
        # moved or edited fingerprint file cannot change a restore), the env it
        # set, and whether the border was drawn.
        draw_border = window_border and fp_profile is None and not quiet_page
        launch_record = {
            "headless": headless,
            # Fingerprint flags first: a restore passes these back as its
            # extra args, and nothing after a caller's `--` reaches Chrome.
            "chrome_args": fp_args + list(extra_args or []),
            "env": {"TZ": env["TZ"]} if fp_profile is not None else dict(env_overrides or {}),
            "window_border": draw_border,
        }
        if quiet_page:
            launch_record["quiet_page"] = True

        if virtual_display is not None:
            env["DISPLAY"] = virtual_display
            # On a Wayland desktop Chrome would otherwise open on the compositor
            # -- the user's screen -- whatever DISPLAY says. Not recorded in the
            # launch record: a move back to the desktop must not inherit it.
            env.pop("WAYLAND_DISPLAY", None)
            insert_chrome_args(args, ["--ozone-platform=x11"])
        if not headless and offscreen_display(env.get("DISPLAY")):
            # Every agent browser on a shared virtual display opens at the same
            # place, and on an X server with no compositor Chrome takes a fully
            # covered window as hidden: rAF stops, timers drop to 1/s, and each
            # trusted Input.dispatchMouseEvent waits out Chrome's 5 s input
            # timeout. Measured 2026-11-30: a covered page's mouseMoved took
            # 5.0 s, and 0.01 s with this flag. A composited desktop never
            # reports a covered window as hidden, so this is how an ordinary
            # desktop Chrome on Linux already behaves. Not recorded in the
            # launch record: a move to the desktop must not inherit it.
            insert_chrome_args(args, OFFSCREEN_ARGS)

        if webgl:
            # Not recorded: a saved session, which may be signed in to an
            # account, must come back without it.
            insert_chrome_args(args, WEBGL_ARGS[webgl])

        if names_a_proxy(extra_args):
            # Not recorded: a restore passes the proxy flag again, and so gets
            # this again. A caller's own policy comes later in the arguments,
            # and Chrome takes the last one.
            insert_chrome_args(args, PROXIED_ARGS)

        # Sound (see audio.py): chosen per launch and not recorded in the launch
        # record, so a restore or move is silent unless it opts in again. Its
        # switches go in last, so they come first after the executable. The
        # null sink (--mic real only) is checked with the environment Chrome
        # will have (env_overrides applied): pactl and Chrome talk to the same
        # server. Under the launch lock, so concurrent launches create it once.
        from .audio import apply_plan, plan_audio
        apply_plan(plan_audio(audio=audio, mic=mic, env=env), env, args)

        # Phase 4: Launch subprocess
        # With --workspace, the watcher that hints the window onto its
        # workspace is in place before Chrome can create it.
        placer = placement_before = None
        if workspace_target is not None:
            from .workspace import Placer, focus_and_pointer
            placement_before = focus_and_pointer(env)
            from .workspace import effective_profile
            # The last --user-data-dir wins in Chrome; a caller's after `--` may replace ours.
            placer = Placer(env.get("DISPLAY"), effective_profile(args) or session_dir, workspace_target).start()
        # A session of its own: the browser outlives the command that launched it. Codex ends a command by killing
        # its process group, sandboxed or not (measured 2026-12-07: Chrome was gone the moment `launch` returned, as
        # it was when the launch's process group was killed by hand). Ownership, not the process group, decides when
        # an agent's browser stops.
        process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            **own_session(),
        )
        # Capture the process's start-time identity token immediately, while the
        # PID is guaranteed to still be this process (wrapper installs can exit
        # fast). (pid, pid_start) lets liveness checks detect PID recycling.
        pid_start = process_start_time(pid=process.pid)
        # Until it is registered and handed to its supervisor, a guard ends it if this launch does not get there
        # (interrupted, killed with its process group, or failed): review of 8255123.
        from .startup_guard import StartupGuard
        guard = StartupGuard.start(process.pid, pid_start)
        logger.info("Launched Chrome PID %d on port %d", process.pid, port)

        # Phase 5: Wait for CDP port to be ready
        from .registry import port_listener_is_foreign, port_listener_profile

        def refuse_another_browser() -> None:
            holder = port_listener_profile(port)
            if (holder is not None and holder != session_dir) or port_listener_is_foreign(port):
                process.kill()
                if profile_dir is None:
                    shutil.rmtree(session_dir, ignore_errors=True)
                raise RuntimeError(
                    f"Port {port} is served by a different browser ({holder or 'unknown profile'}); "
                    f"this launch's Chrome could not take it. Launch again without --port, or pick a free port."
                )

        deadline = asyncio.get_event_loop().time() + 30.0
        status = listening_since = None
        while asyncio.get_event_loop().time() < deadline:
            # Check if process died
            if process.poll() is not None:
                stderr_output = process.stderr.read().decode(errors="replace") if process.stderr else ""
                raise RuntimeError(
                    f"Chrome exited immediately with code {process.returncode}. "
                    f"stderr: {stderr_output[:500]}"
                )
            # The port may be served by another browser (a port given with
            # --port, or a launch by an older chrome-agent without the lock).
            # Looked at before connecting, as that browser is not ours to
            # touch, and again after, as the port answering is not proof it is
            # OUR Chrome answering: never register another browser's port.
            refuse_another_browser()
            status = check_cdp_port(port=port)
            if status.listening:
                refuse_another_browser()
                # A slow start: the port is open, but nothing answers yet. Waited for a while, as the next command
                # would fail, but never into the timeout below: a browser that listens has started.
                now = asyncio.get_event_loop().time()
                listening_since = listening_since or now
                if status.browser_version or now - listening_since > 10.0 or now > deadline - 5.0:
                    break
            await asyncio.sleep(0.2)
        else:
            # Timeout -- kill the process and fail
            from .registry import port_is_taken
            served = port_is_taken(port)
            process.kill()
            if served:
                raise TimeoutError(
                    f"Port {port} is in use, but this account cannot connect to it. If a firewall gives "
                    f"each account its own ports, name this account's in ~/.config/chrome-agent/ports"
                )
            raise TimeoutError("Browser did not start within 30 seconds")
    except BaseException:
        if guard is not None:
            guard.abandon()
        raise
    finally:
        _release_launch_lock(lock_fd)

    try:
        instance_info = await _register_and_hand_over(
            process=process, status=status, port=port, session_dir=session_dir, registry_path=registry_path,
            pid_start=pid_start, instance_name=instance_name, launch_record=launch_record, owner=owner,
            working_dir=working_dir, env=env, headless=headless, pin_to_desktop=pin_to_desktop, desktop=desktop,
            draw_border=draw_border, quiet_page=quiet_page,
            placer=placer, placement_before=placement_before, workspace_target=workspace_target)
    except BaseException:
        if placer is not None:
            placer.stop()
        guard.abandon()
        raise
    guard.release()
    return instance_info


async def _register_and_hand_over(*, process, status, port, session_dir, registry_path, pid_start, instance_name,
                                  launch_record, owner, working_dir, env, headless, pin_to_desktop, desktop,
                                  draw_border, quiet_page=False, placer=None, placement_before=None,
                                  workspace_target=None):
    # Phase 6: Pin to desktop (Linux/X11, best-effort)
    # (Not for a browser sent to another display -- a restored one on a
    # virtual display -- which has no place on this display's desktops.)
    placement = None
    if placer is not None:
        # --workspace: the window was hinted onto its workspace before it was
        # shown. Check, and move it at once only if that did not work.
        placement = await _check_placement(process.pid, placer, placement_before, workspace_target, env)
    elif pin_to_desktop and not headless and env.get("DISPLAY") == os.environ.get("DISPLAY"):
        await _move_to_launching_desktop(pid=process.pid, desktop=desktop)

    # Phase 7: Register in the instance registry
    if working_dir is None:
        working_dir = os.getcwd()

    instance_info = register(
        working_dir=working_dir,
        pid=process.pid,
        browser_version=status.browser_version or "unknown",
        user_data_dir=session_dir,
        port_override=port,
        registry_path=registry_path,
        pid_start=pid_start,
        name_override=instance_name,
        launch=launch_record,
        owner=owner,
        display=env.get("DISPLAY") if not headless else None,
        quiet_page=quiet_page,
    )
    instance_info.display = env.get("DISPLAY") if not headless else None
    instance_info.placement = placement

    # Phase 8: Spawn the per-instance supervisor (headed launches only). It is a
    # detached process -- it must survive the caller exiting (fire-and-forget
    # launch model) -- that holds a CDP connection and, when the browser/window
    # closes, retires the instance from the registry (and removes its session
    # dir). While the browser is alive it also draws the window border, unless:
    #   - --no-window-border (window_border is False), or
    #   - a fingerprint profile is active: the in-page border/badge/title are
    #     page-observable (a findable host element + a modified document.title),
    #     and bot-defended sites -- exactly where fingerprinting is used -- are
    #     where DOM/title-diffing detectors live. See the detection audit.
    # Headless launches get no supervisor (no window to close or mark); their
    # registry entries are reclaimed by the launch-time prune above / cleanup.
    # An owned one does: the supervisor is also what stops a browser once its
    # owner has gone.
    if not headless or owner is not None:
        from .supervisor import spawn_supervisor
        spawn_supervisor(
            port=port,
            name=instance_info.name,
            registry_path=_resolve_path(registry_path),
            draw_border=draw_border and not headless,
            user_data_dir=session_dir,
            owner=owner,
        )

    return instance_info


async def _check_placement(pid: int, placer, before: dict, target: int, env: dict) -> dict:
    """What became of a --workspace window: where it is, and whether anything showed.

    ``flash`` is true when the window had to be moved after it was shown (the
    hint lost the race, the window manager ignored it, or no window of ours
    was seen), i.e. it may have appeared briefly on the workspace in view.
    """
    from .workspace import focus_and_pointer, move_now, window_desktop

    result = await asyncio.to_thread(placer.result, 15.0)
    placer.stop()
    flash = False
    window = result["window"] if result else None
    actual = None
    if window is None:
        await _move_to_launching_desktop(pid=pid, desktop=target)
        flash = True
    else:
        # The window manager records the workspace it chose once it manages the window.
        for _ in range(40):
            actual = await asyncio.to_thread(window_desktop, window, env.get("DISPLAY"))
            if actual == target:
                break
            await asyncio.sleep(0.05)
        if result["lost_race"] or actual != target:
            await asyncio.to_thread(move_now, window, target, env)
            flash = True
            await asyncio.sleep(0.1)
            actual = await asyncio.to_thread(window_desktop, window, env.get("DISPLAY"))
    # Let the window manager finish mapping before comparing focus and pointer.
    await asyncio.sleep(0.3)
    after = await asyncio.to_thread(focus_and_pointer, env)
    return {
        "workspace": actual,
        "requested": target,
        "window": window,
        "lost_race": bool(result and result["lost_race"]),
        "flash": flash,
        "focus_unchanged": before["focus"] == after["focus"],
        "pointer_unchanged": before["pointer"] == after["pointer"],
    }


def cleanup_sessions(
    registry_path: str | None = None, keep: set[str] | None = None,
) -> list[str]:
    """Remove stale instances and their session directories.

    Delegates to the Instance Registry's cleanup() which removes stale
    registry entries and their session directories. Also removes any
    orphaned session directories under /tmp/chrome-agent/ that don't
    have a running Chrome process (for backward compatibility with
    pre-registry session directories).

    Returns the list of removed instance names from the registry.
    """
    if not state_dir.may_change_state(_SESSION_ROOT, _resolve_path(registry_path)):
        # The orphan sweep also relies on PIDs from the host's process view.
        return []

    removed = cleanup(registry_path=registry_path)

    # Session dirs still referenced by a registry entry (i.e. instances the
    # cleanup above judged alive) are never orphans. Without this guard, the
    # SingletonLock heuristic below can misjudge a LIVE sandbox-launched
    # browser: its lock records a namespace-local PID, which on the host can
    # alias to a dead or foreign process -- and the sweep would delete the
    # profile out from under a running browser.
    registry_data = _load_registry(_resolve_path(registry_path))
    tracked_dirs = {e.get("user_data_dir") for e in registry_data.values()} | (keep or set())
    # The session root is shared by ALL registries: callers (tests, tools) can
    # pass an isolated registry path, but their sweep still walks the global
    # _SESSION_ROOT. Honor the default registry's instances too -- otherwise an
    # isolated-registry invocation reads default-registry dirs as "untracked"
    # and deletes profile dirs out from under live registered browsers (whose
    # recreated-after-deletion dirs carry no SingletonLock to protect them).
    if _resolve_path(registry_path) != REGISTRY_PATH:
        default_data = _load_registry(REGISTRY_PATH)
        tracked_dirs |= {e.get("user_data_dir") for e in default_data.values()}

    # Legacy cleanup: remove session dirs not tracked by the registry
    if os.path.isdir(_SESSION_ROOT):
        for entry in os.listdir(_SESSION_ROOT):
            session_dir = os.path.join(_SESSION_ROOT, entry)
            if not os.path.isdir(session_dir):
                continue
            # Skip the registry file itself
            if entry == "registry.json" or entry.endswith(".tmp"):
                continue
            if session_dir in tracked_dirs:
                continue
            # The lock file can be missing under a running browser (one whose
            # directory was deleted once and made again): ask the processes too.
            if _profile_in_use(session_dir) is not None:
                continue
            # Chrome on Windows has no SingletonLock: it holds this file, which goes when it ends.
            if os.path.exists(os.path.join(session_dir, "lockfile")):
                continue

            lock_file = os.path.join(session_dir, "SingletonLock")
            if not os.path.exists(lock_file) and not os.path.islink(lock_file):
                logger.info("Removing orphaned session directory: %s", session_dir)
                shutil.rmtree(session_dir, ignore_errors=True)
            else:
                # Identity check, not bare existence: the lock's PID is written
                # by Chrome as it saw itself, so a sandboxed (PID-namespaced)
                # ghost's lock aliases to a foreign host process. A PID that is
                # not our own live process cannot be a browser holding this
                # (untracked) profile.
                pid = _read_lock_pid(lock_file=lock_file)
                if pid is not None and not process_is_ours(pid=pid):
                    logger.info("Removing orphaned session directory (PID %d not ours): %s", pid, session_dir)
                    shutil.rmtree(session_dir, ignore_errors=True)

    return removed


def _read_lock_pid(lock_file: str) -> int | None:
    """Read the PID from Chrome's SingletonLock file.

    Chrome creates SingletonLock as a symlink with target "hostname-PID".
    Returns the PID, or None if the format can't be parsed.
    """
    try:
        # SingletonLock is a symlink, not a regular file
        target = os.readlink(lock_file)
        # Format: "hostname-PID"
        parts = target.rsplit("-", 1)
        if len(parts) == 2:
            return int(parts[1])
    except (OSError, ValueError):
        pass
    return None


def _process_is_running(pid: int) -> bool:
    """Check if a process with the given PID is still running.

    Legacy wrapper -- delegates to the shared utility in utils.py.
    Kept for backward compatibility with any code importing from launcher.
    """
    return process_is_running(pid=pid)


async def _move_to_launching_desktop(pid: int, desktop: int | None = None) -> None:
    """Move the browser window to the launching terminal's virtual desktop.

    Linux/X11 only. Requires xdotool. Silently does nothing if
    xdotool is unavailable or on non-X11 systems.

    Uses $WINDOWID to determine the terminal's desktop. Falls back to
    xdotool get_desktop (the currently viewed desktop) if $WINDOWID is
    not set. Searches for browser windows by PID (Chrome ignores the
    --class flag). Polls at 30ms intervals to minimize the time the
    browser is visible on the wrong desktop.
    """
    try:
        # Determine target desktop from the terminal's window, unless the
        # caller named one (a restore putting a window back where it was)
        window_id = os.environ.get("WINDOWID", "")
        if desktop is not None:
            from .desktop import desktop_count
            count = desktop_count()
            # Dynamic workspaces: the last one that exists is as far as a
            # window can go (see desktop.py).
            desktop = str(min(desktop, count - 1) if count else desktop)
        elif window_id:
            result = subprocess.run(
                ["xdotool", "get_desktop_for_window", window_id],
                capture_output=True, text=True,
            )
            desktop = result.stdout.strip()
        else:
            result = subprocess.run(
                ["xdotool", "get_desktop"],
                capture_output=True, text=True,
            )
            desktop = result.stdout.strip()

        if not desktop:
            return

        # Poll for the browser window to appear, move it immediately.
        # Internal Chrome windows report desktop -1; skip those.
        for _ in range(80):
            result = subprocess.run(
                ["xdotool", "search", "--pid", str(pid)],
                capture_output=True, text=True,
            )
            for wid in result.stdout.strip().split("\n"):
                wid = wid.strip()
                if not wid:
                    continue
                wid_desktop = subprocess.run(
                    ["xdotool", "get_desktop_for_window", wid],
                    capture_output=True, text=True,
                ).stdout.strip()
                if wid_desktop != "-1" and wid_desktop != "":
                    if wid_desktop != desktop:
                        # Wait briefly for window manager registration to settle
                        await asyncio.sleep(0.05)
                        subprocess.run(
                            ["xdotool", "set_desktop_for_window", wid, desktop],
                        )
                        # Verify the move succeeded -- retry if needed
                        verify = subprocess.run(
                            ["xdotool", "get_desktop_for_window", wid],
                            capture_output=True, text=True,
                        ).stdout.strip()
                        if verify != desktop:
                            await asyncio.sleep(0.1)
                            subprocess.run(
                                ["xdotool", "set_desktop_for_window", wid, desktop],
                            )
                        logger.info("Moved browser window to desktop %s", desktop)
                    else:
                        logger.info("Browser window already on desktop %s", desktop)
                    return
            await asyncio.sleep(0.03)

        logger.debug("Browser window did not appear within polling timeout")
    except FileNotFoundError:
        logger.debug("xdotool not available -- skipping desktop move")
    except Exception as exc:
        logger.debug("Could not move browser to desktop: %s", exc)
