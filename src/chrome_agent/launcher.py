"""Browser launch and session management.

Finds Chrome/Chromium on the system, launches it with CDP enabled,
waits for the port to become ready, and manages session directories.
No Playwright dependency -- uses subprocess directly.
"""

import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys

from . import claims, gpu
from .connection import check_cdp_port
from .registry import REGISTRY_PATH, InstanceInfo, allocate_port, register, cleanup
from .registry import _derive_base_name, _derive_unique_name, _load_registry, _resolve_path
from .utils import process_is_ours, process_is_running, process_start_time

logger = logging.getLogger(__name__)

_SESSION_ROOT = "/tmp/chrome-agent"

# Seconds a launch waits for the launch lock before going ahead without it. It
# is held only to sweep and to choose a port and a name, never while a Chrome
# starts; without it, claims still keep two launches from choosing the same.
_LAUNCH_LOCK_WAIT = 5.0

# Seconds Chrome has to open its port, and to do so with Vulkan before it is
# started again without.
_START_LIMIT = 30.0
_VULKAN_START_LIMIT = 15.0


async def _acquire_launch_lock() -> int | None:
    """Take the launch lock (a lock file in the session root); None if it
    cannot be had (no fcntl, unwritable root, or the wait ran out)."""
    try:
        import fcntl
    except ImportError:
        return None
    try:
        os.makedirs(_SESSION_ROOT, exist_ok=True)
        fd = os.open(os.path.join(_SESSION_ROOT, "launch.lock"), os.O_RDWR | os.O_CREAT, 0o664)
    except OSError:
        return None
    deadline = asyncio.get_event_loop().time() + _LAUNCH_LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if asyncio.get_event_loop().time() >= deadline:
                logger.warning("Launch lock still held after %.0fs; launching without it", _LAUNCH_LOCK_WAIT)
                os.close(fd)
                return None
            await asyncio.sleep(0.1)
        except OSError:
            os.close(fd)
            return None


def _release_launch_lock(fd: int | None) -> None:
    if fd is not None:
        os.close(fd)  # closing the descriptor releases the flock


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
        ]
    elif sys.platform == "win32":
        return [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
    return []


# Chrome flags by which a caller places or sizes the window itself.
_PLACEMENT_FLAGS = (
    "--window-size", "--window-position", "--start-maximized", "--start-fullscreen",
    "--kiosk", "--app=",
)


async def _start_chrome(args: list[str], env: dict, port: int, limit: float = _START_LIMIT):
    """Start Chrome and wait for its CDP port: (process, port status)."""
    process = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
    )
    logger.info("Launched Chrome PID %d on port %d", process.pid, port)
    deadline = asyncio.get_event_loop().time() + limit
    while asyncio.get_event_loop().time() < deadline:
        if process.poll() is not None:
            stderr_output = process.stderr.read().decode(errors="replace") if process.stderr else ""
            raise RuntimeError(
                f"Chrome exited immediately with code {process.returncode}. "
                f"stderr: {stderr_output[:500]}"
            )
        status = check_cdp_port(port=port)
        if status.listening:
            return process, status
        await asyncio.sleep(0.2)
    process.kill()
    process.wait()
    raise TimeoutError(f"Browser did not start within {limit:.0f} seconds")


async def _end_chrome(process: subprocess.Popen, port: int) -> None:
    """Stop a Chrome just started, so another can use its profile and port."""
    process.terminate()
    for _ in range(50):
        if process.poll() is not None:
            break
        await asyncio.sleep(0.1)
    else:
        process.kill()
        process.wait()
    for _ in range(50):
        if not check_cdp_port(port=port).listening:
            return
        await asyncio.sleep(0.1)


async def launch_browser(
    port_override: int | None = None,
    fingerprint: str | None = None,
    headless: bool = False,
    pin_to_desktop: bool = True,
    working_dir: str | None = None,
    registry_path: str | None = None,
    extra_args: list[str] | None = None,
    window_label: bool = True,
    page_marker: bool = False,
    profile_dir: str | None = None,
    instance_name: str | None = None,
    desktop: int | None = None,
    env_overrides: dict[str, str] | None = None,
    display: str | None = None,
    owner: dict | None = None,
) -> InstanceInfo:
    """Launch Chrome with CDP enabled and register as a named instance.

    Finds the Chrome binary, auto-allocates a port (or uses port_override),
    starts Chrome with --remote-debugging-port, waits for the port to be
    ready, registers the instance in the registry, and optionally applies
    a fingerprint profile.

    Session data is stored under /tmp/chrome-agent/session-<id>/.
    The browser continues running after this function returns.

    Restoring a saved session reuses this path with a few overrides:
    ``profile_dir`` is an already-populated profile to launch on instead of a
    fresh one, ``instance_name`` is the exact name to register (instead of one
    derived from the working directory), ``desktop`` is the virtual desktop to
    place the window on (instead of the launching terminal's), and
    ``env_overrides`` restores environment such as a fingerprint's TZ.

    ``display`` places a headed browser: "virtual" puts it on a virtual X
    display chrome-agent manages (see virtual_display.py), "desktop" or None
    on the DISPLAY this process inherited. (Resolving the default -- virtual
    for an agent, desktop for the user's terminal -- is the CLI's job.)
    ``owner`` is the record of the agent session the browser belongs to (see
    owner.py); the supervisor stops the browser once that session has ended.

    ``window_label`` names the window "🤖 <instance>" for the window manager
    (Chrome's --window-name), which pages cannot read. ``page_marker`` draws the
    border, badge and title prefix inside every page, which pages CAN read; off
    unless asked for, and never with a fingerprint.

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
    virtual_display = None
    if display == "virtual" and not headless:
        from .virtual_display import acquire_display
        virtual_display = acquire_display()


    # Choosing a port and a name is one step for all launches (the launch lock),
    # and both stay claimed (claims.py) until the browser is registered, so a
    # Chrome that is slow to start delays nobody. Concurrent launches (parallel test workers, several agents)
    # otherwise all chose the same free port; the losers' Chrome fell back to
    # [::1], out of reach, while their launch saw the winner's port answer,
    # registered it as theirs and started a second supervisor on the winner
    # -- two labellers on one tab, the runaway title loop of 2026-11-21.
    if working_dir is None:
        working_dir = os.getcwd()
    reg_path = _resolve_path(registry_path)
    port_claim = name_claim = None
    lock_fd = await _acquire_launch_lock()
    try:
        # Prune truly-dead instances first (fallback for browsers whose supervisor
        # was killed, and for headless instances which have no supervisor), and
        # sweep any orphaned session directories (e.g. a browser that held its
        # profile files past the supervisor's removal window). With the pid-OR-port
        # liveness check and the SingletonLock pid check, this only removes
        # genuinely-gone browsers, and it frees their names/ports for reuse.
        # A restore's pre-extracted profile is not registered yet and carries no
        # SingletonLock, so the orphan sweep must be told to leave it alone.
        # A concurrent launch's fresh profile has no SingletonLock either until
        # its Chrome starts; its claim tells the sweep to leave it alone.
        cleanup_sessions(
            registry_path=registry_path,
            keep={profile_dir} if profile_dir is not None else None,
        )

        # Phase 2: Choose and claim a port, a name and a profile directory. The
        # directory's name is in the claim before the directory exists, so no
        # sweep can find it unclaimed.
        os.makedirs(_SESSION_ROOT, exist_ok=True)
        session_dir = profile_dir or os.path.join(_SESSION_ROOT, f"session-{secrets.token_hex(6)}")
        if port_override is not None:
            port = port_override
            try:
                port_claim = claims.take_port(port, session_dir)
            except claims.Taken:
                raise RuntimeError(
                    f"Port {port} is being used by another launch in progress. "
                    f"Launch again without --port, or pick a free port."
                ) from None
        else:
            # Keep clear of the ports the last `save --all` batch will be restored
            # onto, so a fresh launch after a reboot does not take one first.
            from .snapshot import reserved_ports
            avoid = set(reserved_ports())
            while True:
                port = allocate_port(registry=_load_registry(reg_path), reserved=avoid)
                try:
                    port_claim = claims.take_port(port, session_dir)
                except claims.Taken:
                    avoid.add(port)
                    continue
                # A launch may have put its Chrome on it and let go of its
                # claim between our choosing and our claiming.
                if not check_cdp_port(port=port).listening:
                    break
                claims.release(port_claim)
                port_claim = None
                avoid.add(port)

        # The name chosen here is the one the window shows and the one that is
        # registered, whatever other browsers come or go meanwhile.
        if instance_name is not None:
            name = instance_name
            try:
                name_claim = claims.take_name(reg_path, name)
            except claims.Taken:
                raise RuntimeError(f"Another launch of '{name}' is in progress.") from None
        else:
            base_name = _derive_base_name(working_dir)
            avoid_names: set[str] = set()
            while True:
                taken = {**dict.fromkeys(avoid_names), **_load_registry(reg_path)}
                name = _derive_unique_name(base_name, taken)
                try:
                    name_claim = claims.take_name(reg_path, name)
                except claims.Taken:
                    avoid_names.add(name)
                    continue
                if name not in _load_registry(reg_path):
                    break
                claims.release(name_claim)
                name_claim = None
                avoid_names.add(name)
        _release_launch_lock(lock_fd)
        lock_fd = None

        # Phase 3: Prepare launch arguments
        if profile_dir is None:
            os.mkdir(session_dir, 0o700)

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

        # Apply fingerprint via Chrome command-line flags (persistent)
        env = os.environ.copy()
        env.update(env_overrides or {})
        fp_profile = None
        if fingerprint is not None:
            from .fingerprint import load_fingerprint
            fp_profile = load_fingerprint(path=fingerprint)
            args.append(f"--user-agent={fp_profile.user_agent}")
            args.append(f"--window-size={fp_profile.viewport['width']},{fp_profile.viewport['height']}")
            args.append(f"--lang={fp_profile.locale}")
            env["TZ"] = fp_profile.timezone

        # What a saved session needs to relaunch this browser the same way: the
        # Chrome flags beyond the fixed base (fingerprint flags resolved, so a
        # moved or edited fingerprint file cannot change a restore), the env it
        # set, and how it was marked. (Renderer, label and window-size flags
        # added below are chosen afresh on every launch, so are not recorded.)
        draw_border = page_marker and fp_profile is None and not headless
        launch_record = {
            "headless": headless,
            "chrome_args": [a for a in args[6:] if a != "--headless=new"],
            "env": {"TZ": env["TZ"]} if fp_profile is not None else dict(env_overrides or {}),
            "window_label": window_label,
            "page_marker": draw_border,
        }

        if virtual_display is not None:
            env["DISPLAY"] = virtual_display
            # On a Wayland desktop Chrome would otherwise open on the compositor
            # -- the user's screen -- whatever DISPLAY says. Not recorded in the
            # launch record: a move back to the desktop must not inherit it.
            env.pop("WAYLAND_DISPLAY", None)
            args.append("--ozone-platform=x11")
            from .virtual_display import SCREEN
            width, height = SCREEN.split("x")[:2]
            # Without a window manager Chrome opens at about half the screen.
            # (A restored profile brings its own window placement.)
            if fp_profile is None and profile_dir is None and not any(
                a.startswith(_PLACEMENT_FLAGS) for a in extra_args or []
            ):
                args += [f"--window-size={width},{height}", "--window-position=0,0"]

        if window_label and not headless and not any(
            a.startswith("--window-name") for a in extra_args or []
        ):
            args.append(f"--window-name=\U0001F916 {name}")

        # Phases 4-5: start Chrome and wait for its port. On a virtual display,
        # with Vulkan where that reaches the GPU; otherwise as it always was.
        vulkan = virtual_display is not None and gpu.wanted(binary, extra_args)
        status = None
        if vulkan:
            process = None
            works: bool | None = False
            try:
                process, status = await _start_chrome(
                    [*args, *gpu.VULKAN_FLAGS], env, port, _VULKAN_START_LIMIT,
                )
                known = gpu.recall(binary)
                works = known if known is not None else await gpu.renders_on_hardware(port)
                if known is None and works is not None:
                    gpu.remember(binary, works)
            except (RuntimeError, TimeoutError) as exc:
                # Could be anything (not only Vulkan): not remembered.
                logger.warning("Chrome did not start with Vulkan (%s); starting without", exc)
            except BaseException:
                # Interrupted while asking: this Chrome is in no registry yet.
                if process is not None:
                    process.kill()
                raise
            if not works:
                if process is not None:
                    await _end_chrome(process, port)
                status = None
        if status is None:
            process, status = await _start_chrome(args, env, port)
        # (pid, pid_start) lets liveness checks detect PID recycling.
        pid_start = process_start_time(pid=process.pid)

        # The port answering is not proof it is OUR Chrome answering (a port
        # given with --port, or a launch by an older chrome-agent without the
        # lock). Refuse to register another browser's port as ours.
        from .registry import port_listener_profile
        holder = port_listener_profile(port)
        if holder is not None and holder != session_dir:
            process.kill()
            if profile_dir is None:
                shutil.rmtree(session_dir, ignore_errors=True)
            raise RuntimeError(
                f"Port {port} is served by a different browser ({holder or 'unknown profile'}); "
                f"this launch's Chrome could not take it. Launch again without --port, or pick a free port."
            )

        # Phase 6: Register under the name that was claimed.
        try:
            instance_info = register(
                working_dir=working_dir,
                pid=process.pid,
                browser_version=status.browser_version or "unknown",
                user_data_dir=session_dir,
                port_override=port,
                registry_path=registry_path,
                pid_start=pid_start,
                name_override=name,
                replace=instance_name is not None,
                launch=launch_record,
                owner=owner,
            )
        except BaseException:
            process.kill()  # in no registry: nothing else would stop it
            raise
        instance_info.display = env.get("DISPLAY") if not headless else None
    finally:
        _release_launch_lock(lock_fd)
        claims.release(port_claim)
        claims.release(name_claim)

    # Phase 7: Pin to desktop (Linux/X11, best-effort)
    # (Not for a browser sent to another display -- a restored one on a
    # virtual display -- which has no place on this display's desktops.)
    if pin_to_desktop and not headless and env.get("DISPLAY") == os.environ.get("DISPLAY"):
        await _move_to_launching_desktop(pid=process.pid, desktop=desktop)

    # Phase 8: Spawn the per-instance supervisor (headed launches only). It is a
    # detached process -- it must survive the caller exiting (fire-and-forget
    # launch model) -- that holds a CDP connection and, when the browser/window
    # closes, retires the instance from the registry (and removes its session
    # dir). It draws the in-page marker only if asked to (page_marker):
    # pages can read that (a host element + a modified document.title).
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
            draw_border=draw_border,
            user_data_dir=session_dir,
            owner=owner,
        )

    return instance_info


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
    # Profiles of launches in progress. Read before the registry: a launch lets
    # go of its claim only once it is registered.
    launching = claims.claimed_profiles()

    # Registry cleanup (iteration 2)
    removed = cleanup(registry_path=registry_path)

    # Session dirs still referenced by a registry entry (i.e. instances the
    # cleanup above judged alive) are never orphans. Without this guard, the
    # SingletonLock heuristic below can misjudge a LIVE sandbox-launched
    # browser: its lock records a namespace-local PID, which on the host can
    # alias to a dead or foreign process -- and the sweep would delete the
    # profile out from under a running browser.
    registry_data = _load_registry(_resolve_path(registry_path))
    tracked_dirs = {e.get("user_data_dir") for e in registry_data.values()} | (keep or set()) | launching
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
