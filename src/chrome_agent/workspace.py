"""Open a desktop browser on a chosen workspace, before it is ever shown.

``launch --display desktop --workspace N|spare`` puts the new browser window
on workspace N without it appearing on the workspace being viewed, without
taking focus and without moving the pointer. Moving a window after it has
appeared (what the ordinary pin step does) flashes it on the current
workspace and lets the window manager focus it.

Instead, a watcher is started on the X root window *before* Chrome starts.
For each new top-level window (not override-redirect) it waits for the
owning process id (``_NET_WM_PID``); when that process's command line has
``--user-data-dir`` equal to this launch's profile, it sets, while the window
is still unmapped, the two EWMH hints a window manager reads when it first
maps a window:

  ``_NET_WM_DESKTOP = N``      the workspace to put it on
  ``_NET_WM_USER_TIME = 0``    do not focus it when it is mapped

Every other window is left alone. After the launch the window's workspace is
read back; when the hint lost the race (the window was mapped first) or the
window manager did not honour it, the window is moved at once instead and the
launch reports ``"flash": true``.

Linux/X11 only; uses python-xlib (pure Python).
"""

import os
import subprocess
import threading
import time

STICKY = 0xFFFFFFFF


class WorkspaceError(RuntimeError):
    """A --workspace that cannot be honoured (no spare one, out of range, no X)."""


# -- choosing the workspace ----------------------------------------------------

def pick_spare(count: int, window_desktops: list[int]) -> int | None:
    """The highest-numbered workspace with no window on it, or None.

    ``window_desktops`` is the ``_NET_WM_DESKTOP`` of each managed window
    (``_NET_CLIENT_LIST``); sticky windows (0xFFFFFFFF, shown on every
    workspace) and windows with no workspace occupy none.
    """
    used = {d for d in window_desktops if d is not None and 0 <= d < count}
    for n in range(count - 1, -1, -1):
        if n not in used:
            return n
    return None


def parse_workspace(value: str) -> int | str:
    """``--workspace`` takes a workspace number (from 0) or ``spare``."""
    if value == "spare":
        return "spare"
    if value.isdigit():
        return int(value)
    raise WorkspaceError(f"--workspace takes a workspace number (0, 1, ...) or spare, not {value!r}")


def resolve_workspace(spec: int | str, count: int, window_desktops: list[int]) -> int:
    """The workspace number ``spec`` names on a screen with ``count`` workspaces."""
    if count <= 0:
        raise WorkspaceError("the window manager reports no workspaces (_NET_NUMBER_OF_DESKTOPS)")
    if spec == "spare":
        n = pick_spare(count, window_desktops)
        if n is None:
            raise WorkspaceError(f"no spare workspace: all {count} have windows on them")
        return n
    if not 0 <= spec < count:
        raise WorkspaceError(f"workspace {spec} does not exist: there are {count} (0-{count - 1})")
    return spec


def _open(display_name: str | None):
    try:
        from Xlib import display as xdisplay
    except ImportError as exc:  # not on Linux, or python-xlib missing
        raise WorkspaceError(f"--workspace needs python-xlib ({exc})") from None
    try:
        return xdisplay.Display(display_name)
    except Exception as exc:
        raise WorkspaceError(f"cannot open X display {display_name or os.environ.get('DISPLAY')!r}: {exc}") from None


def read_layout(display_name: str | None = None) -> tuple[int, list[int]]:
    """(number of workspaces, workspace of each managed window) from the window manager."""
    from Xlib import Xatom
    from Xlib.error import XError

    d = _open(display_name)
    try:
        root = d.screen().root
        count = root.get_full_property(d.intern_atom("_NET_NUMBER_OF_DESKTOPS"), Xatom.CARDINAL)
        clients = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), Xatom.WINDOW)
        wm_desktop = d.intern_atom("_NET_WM_DESKTOP")
        desktops = []
        for wid in (clients.value if clients else []):
            try:
                p = d.create_resource_object("window", wid).get_full_property(wm_desktop, Xatom.CARDINAL)
            except XError:
                continue  # gone meanwhile
            if p and len(p.value):
                desktops.append(int(p.value[0]) & 0xFFFFFFFF)
        return (int(count.value[0]) if count and len(count.value) else 0), desktops
    finally:
        d.close()


def choose(spec: int | str, display_name: str | None = None) -> int:
    count, desktops = read_layout(display_name)
    return resolve_workspace(spec, count, desktops)


# -- recognising our window ------------------------------------------------------

def profile_matches(cmdline: bytes, profile: str) -> bool:
    """Whether a process command line (raw ``/proc/PID/cmdline``) runs ``profile``.

    Chrome rewrites its main process's title, so its arguments arrive joined
    by spaces in one string rather than separated by NULs; both forms are
    read from the raw bytes. When ``--user-data-dir`` is given more than
    once, the last one is the one Chrome uses, so only the last counts. Its
    value is compared with ``profile`` after both are resolved (realpath);
    in the space-joined form the value may end at any space, and each such
    cut is tried.
    """
    want = os.path.realpath(profile)
    switch = b"--user-data-dir="
    last = None
    start = 0
    while (i := cmdline.find(switch, start)) >= 0:
        start = i + 1
        if i == 0 or cmdline[i - 1:i] in (b" ", b"\0"):
            last = i
    if last is None:
        return False
    value = cmdline[last + len(switch):].split(b"\0", 1)[0]
    cuts = [k for k in range(len(value)) if value[k:k + 1] == b" "] + [len(value)]
    return any(value[:k] and os.path.realpath(os.fsdecode(value[:k])) == want for k in cuts)


def effective_profile(args: list[str]) -> str | None:
    """The profile Chrome will use for ``args``: the last ``--user-data-dir``."""
    found = None
    for arg in args:
        if arg.startswith("--user-data-dir="):
            found = arg.split("=", 1)[1]
    return found


def _cmdline(pid: int) -> bytes:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read()
    except OSError:
        return b""


# -- placing it before it is mapped ------------------------------------------------

class Placer:
    """Watches for this launch's browser window and hints it onto ``desktop`` before map.

    ``start()`` returns once the watch is in place (so Chrome can be started);
    ``result()`` waits for the first of this profile's windows to be mapped and
    returns what happened to it.
    """

    def __init__(self, display_name: str | None, profile: str, desktop: int, timeout: float = 30.0):
        self.display_name = display_name
        self.profile = profile
        self.desktop = desktop
        self.timeout = timeout
        self._ready = threading.Event()
        self._done = threading.Event()
        self._stop = threading.Event()
        self._error: BaseException | None = None
        self._result: dict | None = None
        self._thread = threading.Thread(target=self._run, name="workspace-placer", daemon=True)

    def start(self) -> "Placer":
        self._thread.start()
        self._ready.wait(10)
        if self._error is not None:
            raise WorkspaceError(f"could not watch for the browser window: {self._error}")
        if not self._ready.is_set():
            raise WorkspaceError("could not watch for the browser window: the X server did not answer")
        return self

    def result(self, timeout: float | None = None) -> dict | None:
        """``{"window", "pid", "hinted", "lost_race"}`` for the first mapped window of ours, else None."""
        self._done.wait(self.timeout if timeout is None else timeout)
        return self._result

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        try:
            from Xlib import X, Xatom
            from Xlib.error import XError
            d = _open(self.display_name)
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            self._done.set()
            return
        try:
            root = d.screen().root
            atoms = {n: d.intern_atom(n) for n in ("_NET_WM_PID", "_NET_WM_DESKTOP", "_NET_WM_USER_TIME")}
            # Errors about windows that are gone already are expected; not printed.
            d.set_error_handler(lambda *args: None)
            root.change_attributes(event_mask=X.SubstructureNotifyMask)
            d.sync()
            self._ready.set()
            pending = {}    # new top-level windows whose owner is not known yet
            hinted = {}     # our windows: id -> {"window", "pid", "mapped_before_hint"}
            mapped = set()  # windows seen mapped (MapNotify) before or after hinting

            def try_place(w) -> bool | None:
                """True: ours and hinted; False: not ours; None: owner not known yet."""
                try:
                    p = w.get_full_property(atoms["_NET_WM_PID"], Xatom.CARDINAL)
                    if not p or not len(p.value):
                        return None
                    pid = int(p.value[0])
                    if not profile_matches(_cmdline(pid), self.profile):
                        return False
                    attrs = w.get_attributes()
                    w.change_property(atoms["_NET_WM_DESKTOP"], Xatom.CARDINAL, 32, [self.desktop])
                    w.change_property(atoms["_NET_WM_USER_TIME"], Xatom.CARDINAL, 32, [0])
                    d.sync()
                    hinted[w.id] = {"window": hex(w.id), "pid": pid,
                                    "mapped_before_hint": w.id in mapped or attrs.map_state != X.IsUnmapped}
                    return True
                except XError:
                    return False

            end = time.monotonic() + self.timeout
            while time.monotonic() < end and not self._stop.is_set():
                while d.pending_events():
                    ev = d.next_event()
                    if ev.type == X.CreateNotify and ev.parent == root and not ev.override:
                        w = ev.window
                        try:
                            # Its own map and property changes, from now on.
                            w.change_attributes(event_mask=X.PropertyChangeMask | X.StructureNotifyMask)
                            d.sync()
                        except XError:
                            continue
                        pending[w.id] = w
                        if try_place(w) is not None:
                            pending.pop(w.id, None)
                    elif ev.type == X.PropertyNotify and ev.window.id in hinted \
                            and ev.atom == atoms["_NET_WM_USER_TIME"] and ev.window.id not in mapped:
                        # Chrome sets its own user time just before it maps the
                        # window (measured: in the same burst of requests), which
                        # would undo "do not focus". Say it again; the window
                        # manager may already have read Chrome's, so the
                        # launch checks focus afterwards either way.
                        try:
                            p = ev.window.get_full_property(atoms["_NET_WM_USER_TIME"], Xatom.CARDINAL)
                            if p and len(p.value) and int(p.value[0]) != 0:
                                hinted[ev.window.id]["user_time_overwritten"] = True
                                ev.window.change_property(atoms["_NET_WM_USER_TIME"], Xatom.CARDINAL, 32, [0])
                                d.sync()
                        except XError:
                            pass
                    elif ev.type == X.PropertyNotify and ev.window.id in pending \
                            and ev.atom == atoms["_NET_WM_PID"]:
                        if try_place(pending[ev.window.id]) is not None:
                            pending.pop(ev.window.id, None)
                    elif ev.type == X.MapNotify:
                        wid = ev.window.id
                        mapped.add(wid)
                        if wid in pending:
                            # Mapped before its owner was known: place it now (lost the race).
                            if try_place(pending.pop(wid)) is None:
                                continue
                        if wid in hinted:
                            info = dict(hinted[wid])
                            info["lost_race"] = info.pop("mapped_before_hint")
                            info["hinted"] = True
                            self._result = info
                            return
                    elif ev.type == X.DestroyNotify:
                        pending.pop(ev.window.id, None)
                time.sleep(0.002)
        except BaseException as exc:
            self._error = exc
        finally:
            self._ready.set()
            self._done.set()
            try:
                d.close()
            except Exception:
                pass


# -- checking afterwards -------------------------------------------------------------

def window_desktop(window: str, display_name: str | None = None) -> int | None:
    """The workspace the window manager has the window on (``_NET_WM_DESKTOP``), if any."""
    from Xlib import Xatom
    from Xlib.error import XError

    d = _open(display_name)
    try:
        w = d.create_resource_object("window", int(window, 16))
        p = w.get_full_property(d.intern_atom("_NET_WM_DESKTOP"), Xatom.CARDINAL)
        return int(p.value[0]) if p and len(p.value) else None
    except XError:
        return None
    finally:
        d.close()


def focus_and_pointer(env: dict | None = None) -> dict:
    """The focused window and the pointer position (xdotool), to compare before/after."""
    def run(*args):
        try:
            r = subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=5, env=env)
            return r.stdout.strip() if r.returncode == 0 else None
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None

    focus = run("getwindowfocus")
    loc = run("getmouselocation", "--shell") or ""
    fields = dict(line.split("=", 1) for line in loc.splitlines() if "=" in line)
    pointer = (int(fields["X"]), int(fields["Y"])) if "X" in fields and "Y" in fields else None
    return {"focus": focus, "pointer": pointer}


def move_now(window: str, desktop: int, env: dict | None = None) -> None:
    """Move a window that is already shown (the fallback when the hint lost the race)."""
    subprocess.run(["xdotool", "set_desktop_for_window", str(int(window, 16)), str(desktop)],
                   capture_output=True, timeout=5, env=env)
