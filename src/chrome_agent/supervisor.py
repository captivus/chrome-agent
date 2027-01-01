"""Per-instance supervisor for chrome-agent.

A detached process spawned per headed launch that holds a browser-level CDP
connection open for the browser's lifetime. It does two jobs:

1. **Lifecycle** -- when the connection drops (the window/browser is closed,
   crashes, or is shut down), it removes the instance from the registry and
   deletes its session directory. This keeps the registry mirroring reality in
   real time: close the window and the instance disappears, no command needed.
   Because chrome-agent has no daemon, this long-lived connection is the only
   thing that can observe a close as it happens.

2. **Owner** -- an instance launched from an agent session records that
   session as its owner (see owner.py). Every ``OWNER_CHECK_INTERVAL``
   seconds the supervisor re-reads the owner from the registry (so ``keep``
   takes effect at once) and, once two checks in a row find the owner gone,
   stops the browser. A browser without an owner is never stopped here.

3. **Window border** (optional) -- while the browser is alive, mark every tab
   (current and future) with a colored border + corner badge and a title prefix
   so an agent-driven window is easy to tell apart from the user's own Chrome.
   ``Page.addScriptToEvaluateOnNewDocument`` re-runs the overlay on every new
   document, but only while the registering connection is alive -- hence the
   same long-lived process.

The border is page-observable (a host element in the DOM + a modified
``document.title``), so it is suppressed under a fingerprint profile; the
lifecycle job still runs. To minimize the footprint when drawn, the border
renders in a *closed* shadow DOM under a *randomized* host id, and the injected
code is a side-effect-free IIFE that leaks no globals.
See ``planning/03-specs/BRW-03-learnings/01-detection-audit.md``.
"""

import asyncio
import hashlib
import json
import secrets
import subprocess
import sys

from .cdp_client import CDPClient, get_ws_url
from .processes import own_session

ISOLATED_WORLD = "__chrome_agent_marker__"

# Curated palette of vivid, well-separated colors, each dark enough for white
# badge text. A fixed palette (vs. a continuous hue) avoids deceptively-similar
# colors for different instances -- two instances are either an obvious match
# or obviously different, never a near-match that reads as the same.
_PALETTE = (
    "#d11149",  # crimson
    "#c2185b",  # pink
    "#7b1fa2",  # purple
    "#512da8",  # deep purple
    "#303f9f",  # indigo
    "#1976d2",  # blue
    "#0277bd",  # light blue
    "#00838f",  # cyan
    "#00695c",  # teal
    "#2e7d32",  # green
    "#e65100",  # orange
    "#d84315",  # deep orange
    "#5d4037",  # brown
    "#455a64",  # blue grey
)


def derive_color(name: str) -> str:
    """Derive a stable, distinct palette color from an instance name.

    Deterministic (same name -> same color) so a given instance is always the
    same color, and chosen from a fixed well-separated palette so different
    instances are visually distinct from each other, not just from un-marked
    Chrome.
    """
    digest = int(hashlib.md5(name.encode()).hexdigest(), 16)
    return _PALETTE[digest % len(_PALETTE)]


def build_overlay_script(*, name: str, color: str, host_id: str) -> str:
    """Build the IIFE injected into each page to draw the marker.

    Draws a fixed, click-through colored border + corner badge inside a closed
    shadow DOM, and keeps ``document.title`` prefixed (re-applied idempotently
    on SPA/title changes). Re-draws if the page wipes it. Leaks no globals.
    """
    NAME = json.dumps(name)
    COLOR = json.dumps(color)
    HOST = json.dumps(host_id)
    return (
        "(() => {"
        f"  var NAME={NAME}, COLOR={COLOR}, HOST_ID={HOST};"
        "  var MARK = '\\uD83E\\uDD16 ', PREFIX = MARK + NAME + ' \\u2014 ';"  # 🤖 NAME —
        # Idempotent across labellers: a title that already carries ANY
        # chrome-agent label (ours, or a second supervisor's on the same
        # browser) is left alone. Checking only our own prefix let two
        # supervisors re-prefix each other's change through their title
        # observers forever -- an ever-growing title and a pegged CPU.
        # "Already carries" means a label ("🤖 NAME — ") anywhere in the
        # title, not only at its start: X.com puts "(N) " in front of whatever
        # title it finds, and a start-only check re-labelled that, X prefixed
        # again, and so on -- "(2) 🤖 a — (2) 🤖 a — ...", with the page's
        # main thread never free (Runtime.evaluate stopped answering; 20 Dec
        # 2026). A bare 🤖 in a page's own title is not a label. Our own label
        # is matched by its exact text (a name may hold spaces: restore --as),
        # another supervisor's by shape; neither needs the trailing space,
        # which Chrome trims from a title that is only a label.
        # As a backstop against any other loop (a page that strips the label
        # whenever it is set), more than WRITE_CAP writes in a second ends
        # title labelling for this document. The count is only reset once a
        # task has run since the last reset, so a loop that never lets the
        # event loop turn (observer callbacks are microtasks) is always
        # stopped by the cap, however slowly each round goes.
        "  var OWN = MARK + NAME + ' \\u2014', LABEL_RE = /\\uD83E\\uDD16 [^\\s\\u2014]+ \\u2014/;"
        "  var WRITE_CAP = 20, writes = 0, windowStart = 0, turned = true, titleObservers = [];"
        "  function fixTitle(){ try {"
        "    var t = document.title || '';"
        "    if (t.indexOf(OWN) !== -1 || LABEL_RE.test(t)) return;"
        "    var now = Date.now();"
        "    if (turned && now - windowStart > 1000) { windowStart = now; writes = 0; turned = false; setTimeout(function(){ turned = true; }, 0); }"
        "    if (++writes > WRITE_CAP) { titleObservers.forEach(function(o){ o.disconnect(); }); titleObservers = []; return; }"
        "    document.title = PREFIX + t;"
        "  } catch(e){} }"
        "  function observeTitle(node, opts){ var o = new MutationObserver(fixTitle); o.observe(node, opts); titleObservers.push(o); }"
        "  function draw(){"
        "    try {"
        "      if (!document.documentElement) return false;"
        "      if (document.getElementById(HOST_ID)) return true;"
        "      var host = document.createElement('div');"
        "      host.id = HOST_ID;"
        "      host.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;z-index:2147483647;pointer-events:none;margin:0;padding:0;border:0;background:transparent';"
        "      var html = '<div style=\"position:fixed;top:0;left:0;right:0;bottom:0;border:6px solid ' + COLOR + ';box-sizing:border-box;pointer-events:none\"></div>'"
        "               + '<div style=\"position:fixed;top:0;left:0;background:' + COLOR + ';color:#fff;font:600 12px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;padding:3px 9px;border-bottom-right-radius:6px;pointer-events:none;white-space:nowrap\">\\uD83E\\uDD16 ' + NAME + '</div>';"
        "      if (host.attachShadow) { host.attachShadow({mode:'closed'}).innerHTML = html; } else { host.innerHTML = html; }"
        "      document.documentElement.appendChild(host);"
        "      return true;"
        "    } catch(e){ return false; }"
        "  }"
        "  function ensureDraw(){ if (draw()) return; var mo = new MutationObserver(function(){ if (draw()) mo.disconnect(); }); mo.observe(document, {childList:true, subtree:true}); }"
        "  function watchTitle(){"
        "    fixTitle();"
        "    try {"
        "      var t = document.querySelector('title'); if (t) observeTitle(t, {childList:true, characterData:true, subtree:true});"
        "      if (document.head) observeTitle(document.head, {childList:true, subtree:true});"
        "      if (document.documentElement) new MutationObserver(function(){ if (!document.getElementById(HOST_ID)) draw(); }).observe(document.documentElement, {childList:true});"
        "    } catch(e){}"
        "  }"
        "  ensureDraw();"
        "  if (document.head || document.readyState !== 'loading') { watchTitle(); }"
        "  else { document.addEventListener('DOMContentLoaded', watchTitle); }"
        "})();"
    )


async def _setup_session(cdp: CDPClient, session_id: str, source: str) -> None:
    """Register the overlay on a page session: future docs + the current doc."""
    try:
        await cdp.send(method="Page.enable", session_id=session_id)
        # Future documents: re-run on every navigation, in an isolated world.
        await cdp.send(
            method="Page.addScriptToEvaluateOnNewDocument",
            params={"source": source, "worldName": ISOLATED_WORLD},
            session_id=session_id,
        )
    except Exception:
        pass  # tab may close mid-setup; the guard keeps running for other tabs
    # Always release the target, even if setup failed: Chrome holds a new tab
    # opened from a page (target=_blank / window.open) until the auto-attached
    # session runs it, despite waitForDebuggerOnStart=False. Left held, the new
    # tab sits on about:blank and its opener, which shares its renderer, freezes
    # under "Debugger paused in another tab".
    await _release_target(cdp, session_id)
    try:
        # The already-loaded document needs a one-time injection.
        await cdp.send(
            method="Runtime.evaluate",
            params={"expression": source},
            session_id=session_id,
        )
    except Exception:
        pass


async def _release_target(cdp: CDPClient, session_id: str) -> None:
    """Let an auto-attached target run (see ``_setup_session``)."""
    try:
        await cdp.send(method="Runtime.runIfWaitingForDebugger", session_id=session_id)
    except Exception:
        pass  # target may already be gone or not waiting


# Seconds between owner checks; two consecutive "gone" verdicts stop the
# browser, so it outlives its owner by at most about twice this.
OWNER_CHECK_INTERVAL = 5.0


class NotOurBrowser(Exception):
    """The browser serving the supervised port is a different instance's."""


def _entry_is_ours(entry: dict | None, user_data_dir: str | None) -> bool:
    """Whether a registry entry is the instance this supervisor was started for.

    Names are reused: once an entry is gone, a later launch from the same folder
    registers the same name for a different browser. A supervisor that outlived
    its own browser must not judge, stop or retire that newcomer. Without a
    recorded profile (a supervisor started by an older chrome-agent) the name
    is all there is to go on.
    """
    if entry is None:
        return False
    return user_data_dir is None or entry.get("user_data_dir") == user_data_dir


def owner_has_gone(
    name: str, registry_path: str | None, user_data_dir: str | None = None,
) -> bool:
    """Whether the instance has an owner and that owner has certainly exited.

    False whenever there is no owner (the user's own browser, or one released
    with ``keep``), the registry cannot be read, the entry under ``name`` is a
    different browser's (see ``_entry_is_ours``), or the answer is uncertain --
    a browser is only ever stopped on a definite verdict.
    """
    from .owner import owner_alive
    from .registry import _load_registry, _resolve_path

    entry = _load_registry(_resolve_path(registry_path)).get(name)
    if not _entry_is_ours(entry, user_data_dir):
        return False
    owner = entry.get("owner")
    return bool(owner) and owner_alive(owner) is False


def check_owner(
    name: str, registry_path: str | None, user_data_dir: str | None, memory: dict,
) -> tuple[bool, bool]:
    """One owner check: ``(owner certainly gone, our registry entry exists)``.

    While the entry under ``name`` is this browser's, its owner is the truth
    (``keep`` clears it at once) and is remembered in ``memory["owner"]``. When
    the entry is lost -- or the name now belongs to another browser -- the
    remembered owner decides instead (seeded from launch), so a browser that
    fell out of the registry is still stopped once its agent session ends.
    That fallback needs ``user_data_dir``: without it a supervisor cannot tell
    its own browser from a newer one on the same port.
    """
    from .owner import owner_alive
    from .registry import _load_registry, _resolve_path

    entry = _load_registry(_resolve_path(registry_path)).get(name)
    if _entry_is_ours(entry, user_data_dir):
        memory["owner"] = entry.get("owner")
        owner, ours = memory["owner"], True
    elif user_data_dir is not None:
        owner, ours = memory.get("owner"), False
    else:
        return False, False
    return bool(owner) and owner_alive(owner) is False, ours


def _record_owner_stop(name: str, registry_path: str | None, owner: dict | None = None) -> None:
    """Leave a line saying why the browser went away, next to the registry."""
    import datetime
    import os

    from .registry import _load_registry, _resolve_path

    path = _resolve_path(registry_path)
    if owner is None:
        owner = (_load_registry(path).get(name) or {}).get("owner")
    from .state_dir import may_change_state

    if not may_change_state(path):
        return
    owner = owner or {}
    try:
        with open(os.path.join(os.path.dirname(path), "owner-stops.log"), "a") as f:
            f.write(
                f"{datetime.datetime.now().astimezone().isoformat(timespec='seconds')} "
                f"stopped {name}: owner {owner.get('kind')} pid {owner.get('pid')} has exited\n"
            )
    except OSError:
        pass


async def _supervise_connection(
    *, port: int, draw_border: bool, source: str | None,
    name: str | None = None, registry_path: str | None = None,
    user_data_dir: str | None = None, owner_memory: dict | None = None,
) -> None:
    """Hold one browser-level CDP connection until it drops.

    Connects, and (when ``draw_border`` and ``source`` are set) installs the
    window border on every current and future page target, then blocks until the
    connection drops. Returns when disconnected; raises if the connect itself
    fails. Caller decides whether a drop means the browser closed (retire) or was
    a transient blip (reconnect).

    Raises ``NotOurBrowser`` without connecting when the port is served by a
    browser with a different profile than ``user_data_dir``: two launches given
    the same port (the loser falls back to [::1], out of reach), or a port
    reused after this supervisor's browser closed. Marking that browser too
    put two labels on one tab -- the runaway title loop of 2026-11-21.
    """
    if user_data_dir is not None:
        from .registry import port_listener_profile

        holder = await asyncio.to_thread(port_listener_profile, port)
        if holder is not None and holder != user_data_dir:
            raise NotOurBrowser(holder)
    browser_ws = get_ws_url(port=port, target_type="browser")
    cdp = CDPClient(ws_url=browser_ws)
    await cdp.connect()

    if draw_border and source is not None:
        loop = asyncio.get_event_loop()
        handled: set[str] = set()

        def on_attached(params: dict) -> None:
            info = params.get("targetInfo", {})
            session_id = params.get("sessionId")
            if not session_id or session_id in handled:
                return
            if info.get("type") != "page":
                # Not ours to mark, but auto-attach still holds it until released.
                handled.add(session_id)
                loop.create_task(_release_target(cdp, session_id))
                return
            handled.add(session_id)
            loop.create_task(_setup_session(cdp, session_id, source))

        cdp.on(event="Target.attachedToTarget", callback=on_attached)

        # autoAttach with flatten attaches to all current AND future page targets,
        # firing Target.attachedToTarget (with a sessionId) for each.
        await cdp.send(
            method="Target.setAutoAttach",
            params={"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
        )

    memory = owner_memory if owner_memory is not None else {}
    loop = asyncio.get_event_loop()
    last_check = loop.time()
    strikes = 0
    try:
        while cdp._connected:
            await asyncio.sleep(1)
            if name is None or loop.time() - last_check < OWNER_CHECK_INTERVAL:
                continue
            last_check = loop.time()
            gone, ours = await asyncio.to_thread(
                check_owner, name, registry_path, user_data_dir, memory,
            )
            strikes = strikes + 1 if gone else 0
            if strikes >= 2:
                from .registry import _resolve_path
                from .state_dir import may_change_state

                path = _resolve_path(registry_path)
                if not may_change_state(path, user_data_dir or path):
                    return
                _record_owner_stop(name, registry_path, memory.get("owner"))
                try:
                    if ours:
                        from .registry import stop

                        # registry.stop verifies the port is this browser's
                        # before closing it, falls back to a verified SIGTERM,
                        # and retires the entry.
                        await asyncio.to_thread(stop, instance_name=name, registry_path=registry_path)
                    else:
                        # No entry of ours to stop by: close the browser over
                        # this connection, which was verified to be ours when
                        # it was opened.
                        await cdp.send(method="Browser.close")
                except Exception:
                    pass
                # The dropped connection then ends supervision.
                return
    finally:
        await cdp.close()


# Seconds to wait for a dropped browser's CDP port to stop listening before
# concluding it really closed. A browser that is genuinely closing drops its
# listener within a moment; a live one whose WebSocket merely dropped (host
# suspend/resume, transient blip) keeps the port up across this window.
_RETIRE_GRACE_SECONDS = 5.0


async def _browser_gone(port: int, user_data_dir: str | None = None) -> bool:
    """Whether the browser is truly gone, vs. a transient CDP drop.

    Polls the CDP port for up to ``_RETIRE_GRACE_SECONDS``. Returns True as soon
    as the port stops listening (the browser closed), or False if it stays up
    for the whole window (the drop was transient -- e.g. a host suspend/resume
    severed the WebSocket while Chrome kept running and listening).

    With ``user_data_dir`` known, a listener is only "our browser" while some
    process still claims the port with our profile: once none does, our browser
    is gone even though another browser now listens on the port.
    """
    from .registry import _cdp_port_claimants, _port_is_listening

    deadline = asyncio.get_event_loop().time() + _RETIRE_GRACE_SECONDS
    while asyncio.get_event_loop().time() < deadline:
        if not _port_is_listening(port):
            return True
        if user_data_dir is not None:
            claimants = _cdp_port_claimants(port=port)
            if claimants and user_data_dir not in claimants:
                return True
        await asyncio.sleep(0.2)
    return False


# Seconds between looks while the supervised port is served by another
# browser and ours is still alive (it lost the bind, or is shutting down).
_NOT_OURS_RETRY_SECONDS = 2.0


async def run_supervisor(
    *, port: int, name: str, registry_path: str | None = None, draw_border: bool = True,
    user_data_dir: str | None = None, owner: dict | None = None,
) -> None:
    """Supervise a launched browser until it actually closes.

    Holds a browser-level CDP connection. While alive and ``draw_border`` is set,
    marks every page target with the window border. The instance is retired from
    the registry (and its session directory removed) ONLY when the browser is
    truly gone -- detected by its CDP port no longer listening.

    A dropped CDP connection is NOT taken as proof the browser closed: a host
    suspend/resume (or any transient network blip) severs the long-lived
    WebSocket while Chrome keeps running and listening on its CDP port. Retiring
    on the dropped socket alone orphaned live instances from the registry across
    a suspend. Instead, when the connection drops we consult the port via
    ``_browser_gone`` -- the same signal ``_instance_is_alive`` trusts -- and
    reconnect-and-resume if the browser is still up, retiring only once it is gone.

    ``user_data_dir`` (the instance's profile) makes "the browser" mean OUR
    browser: the supervisor never marks, stops or retires a different browser
    that happens to serve the port, or a different entry that reuses the name.
    """
    from .registry import _load_registry, _resolve_path, deregister

    from .state_dir import may_change_state

    path = _resolve_path(registry_path)
    if not may_change_state(path, user_data_dir or path):
        return

    # Compute the border host id / script ONCE so reconnects reuse the same
    # randomized host id and the overlay's idempotent guard suppresses redraws.
    source: str | None = None
    if draw_border:
        host_id = "_ca" + secrets.token_hex(8)
        source = build_overlay_script(name=name, color=derive_color(name), host_id=host_id)

    owner_memory = {"owner": owner}
    while True:
        not_ours = False
        try:
            await _supervise_connection(
                port=port, draw_border=draw_border, source=source,
                name=name, registry_path=registry_path, user_data_dir=user_data_dir,
                owner_memory=owner_memory,
            )
        except NotOurBrowser:
            not_ours = True
        except Exception:
            # A failed (re)connect or a mid-stream CDP error lands here; fall
            # through to the liveness check to decide retire-vs-reconnect.
            pass

        if await _browser_gone(port, user_data_dir):
            # Browser really closed -> retire from the registry and exit,
            # unless the name now belongs to a different browser.
            entry = _load_registry(_resolve_path(registry_path)).get(name)
            if user_data_dir is None or _entry_is_ours(entry, user_data_dir):
                deregister(instance_name=name, registry_path=registry_path)
            elif not any(
                e.get("user_data_dir") == user_data_dir
                for e in _load_registry(_resolve_path(registry_path)).values()
            ):
                # Our entry was lost: nothing else will remove the profile.
                from .registry import _remove_session_dir

                _remove_session_dir(user_data_dir)
            return

        if not_ours:
            # Our browser lives but another serves the port: leave that one
            # alone and look again later.
            await asyncio.sleep(_NOT_OURS_RETRY_SECONDS)
            continue

        # Transient drop -- the browser is still alive. Reconnect and resume
        # supervising (re-installs the border on the live tabs) rather than
        # orphaning a live instance.
        await asyncio.sleep(0.5)


def spawn_supervisor(
    *, port: int, name: str, registry_path: str, draw_border: bool,
    user_data_dir: str | None = None, owner: dict | None = None,
) -> subprocess.Popen:
    """Spawn the detached per-instance supervisor process for a launched browser."""
    argv = [
        sys.executable, "-m", "chrome_agent.supervisor",
        str(port), name, registry_path, "1" if draw_border else "0",
    ]
    if user_data_dir or owner:
        argv.append(user_data_dir or "")
    if owner:
        argv.append(json.dumps(owner, separators=(",", ":")))
    return subprocess.Popen(  # its own session, as the browser it watches (launcher.py)
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **own_session(),
    )


def main() -> None:
    """Entry point: `python -m chrome_agent.supervisor PORT NAME REGISTRY_PATH DRAW_BORDER [USER_DATA_DIR [OWNER_JSON]]`."""
    if len(sys.argv) < 5:
        print("usage: python -m chrome_agent.supervisor PORT NAME REGISTRY_PATH DRAW_BORDER [USER_DATA_DIR [OWNER_JSON]]", file=sys.stderr)
        sys.exit(2)
    port = int(sys.argv[1])
    name = sys.argv[2]
    registry_path = sys.argv[3]
    draw_border = sys.argv[4] == "1"
    user_data_dir = sys.argv[5] if len(sys.argv) > 5 and sys.argv[5] else None
    try:
        owner = json.loads(sys.argv[6]) if len(sys.argv) > 6 else None
    except ValueError:
        owner = None
    try:
        asyncio.run(run_supervisor(
            port=port, name=name, registry_path=registry_path, draw_border=draw_border,
            user_data_dir=user_data_dir, owner=owner,
        ))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
