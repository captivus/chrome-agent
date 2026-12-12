"""Instance status for chrome-agent.

Lists all registered browser instances with their page targets,
enriching registry data with live browser state (liveness, target
enumeration). Replaces the simple BRW-02 Browser Status.
"""

import json
import logging
import sys
import urllib.request
from dataclasses import dataclass, field

from .registry import (
    InstanceNotFoundError,
    enumerate_instances,
    lookup,
    port_listener_profile,
    resolve_instance_names,
)

logger = logging.getLogger(__name__)

TARGET_ID_LENGTH = 8
STATUS_HOST = "127.0.0.1"


@dataclass
class PageTarget:
    """A single page target within a browser instance."""
    target_id: str
    short_id: str
    index: int
    url: str
    title: str
    # Where the tab sits on screen: its window (1 = first) and its position
    # in that window (1 = leftmost). None when the order could not be read.
    window: int | None = None
    position: int | None = None
    # document.visibilityState ("visible" or "hidden"), read only when asked
    # (see check_visibility); None when not read or it did not answer.
    visibility: str | None = None
    # Chrome's id for the tab's window (Browser.getWindowForTarget), read with
    # the visibility; tells windows apart when tab order is unavailable.
    window_id: int | None = None


@dataclass
class InstanceStatus:
    """Status of a registered browser instance with its page targets."""
    name: str
    port: int
    alive: bool
    targets: list[PageTarget] = field(default_factory=list)
    # Where the browser renders: {"kind": "headless"}, {"kind": "virtual",
    # "display": ":95", "server": "Xvfb"} (off the user's screen), or
    # {"kind": "desktop", "display": ":1"}. None when dead or undeterminable.
    placement: dict | None = None
    # Whether targets are in on-screen order and numbered by it (see
    # order_targets); False means numbered by target id, the fallback.
    tab_order: bool = False
    # The agent session the browser belongs to (see owner.py); None means it
    # is kept -- it runs until stopped.
    owner: dict | None = None
    # Whether that owner still runs: True, False (an orphan), or None when
    # it cannot be told from here.
    owner_alive: bool | None = None
    # Whether the owner is the session asking (the caller's own browser).
    yours: bool = False
    # A passive overview left the browser's debugging port alone.
    targets_skipped: bool = False
    # Launched with --quiet-page: status reads its tabs from /json only, never
    # loading the tab-order extension or running script in its pages.
    quiet_page: bool = False

    @property
    def orphaned(self) -> bool:
        return self.alive and self.owner is not None and self.owner_alive is False


def query_targets(*, port: int) -> list[PageTarget]:
    """Query Chrome's /json endpoint for page targets.

    Filters for type=="page" only. Returns empty list on any failure.
    """
    try:
        req = urllib.request.Request(f"http://{STATUS_HOST}:{port}/json")
        with urllib.request.urlopen(req, timeout=2) as resp:
            all_targets = json.loads(resp.read())
    except Exception:
        return []

    pages = sorted(
        (t for t in all_targets if t.get("type") == "page"),
        key=lambda t: t.get("id", ""),
    )

    results = []
    for index, target in enumerate(pages, start=1):
        target_id = target.get("id", "")
        results.append(PageTarget(
            target_id=target_id,
            short_id=target_id[:TARGET_ID_LENGTH].upper(),
            index=index,
            url=target.get("url", ""),
            title=target.get("title", ""),
        ))
    return results


def order_targets(targets_by_port: dict[int, list[PageTarget]]) -> set[int]:
    """Sort and number each browser's targets in on-screen order, in place.

    CDP has no tab order (see taborder.py), so this briefly loads a helper
    extension into each browser, all browsers at once. Targets are renumbered
    1..N left to right, window by window -- the numbering ``--target-index``
    resolves against (taborder.numbered_pages). A browser whose order cannot
    be read keeps its target-id numbering. Returns the ports that were ordered.
    """
    import asyncio

    from .cdp_client import CDPClient, get_ws_url
    from .taborder import sort_key, tab_positions

    ordered: set[int] = set()

    async def one(port: int, targets: list[PageTarget]) -> None:
        try:
            async with CDPClient(ws_url=get_ws_url(port=port, target_type="browser", host=STATUS_HOST)) as cdp:
                positions = await tab_positions(cdp)
        except Exception:
            return
        if not positions:
            return
        windows = {w: n for n, w in enumerate(sorted({w for w, _ in positions.values()}), start=1)}
        for target in targets:
            if target.target_id in positions:
                window_id, index = positions[target.target_id]
                target.window, target.position = windows[window_id], index + 1
        targets.sort(key=lambda t: t.target_id)
        targets.sort(key=lambda t: sort_key(positions, t.target_id))
        for number, target in enumerate(targets, start=1):
            target.index = number
        ordered.add(port)

    async def run() -> None:
        await asyncio.gather(*(one(p, t) for p, t in targets_by_port.items() if len(t) > 1))

    asyncio.run(run())
    return ordered


def check_visibility(targets_by_port: dict[int, list[PageTarget]]) -> None:
    """Read each tab's document.visibilityState into ``target.visibility``.

    A hidden page gets no frames: every trusted Input.dispatchMouseEvent on it
    waits out Chrome's 5 s input timeout, rAF stops and timers slow to 1/s.
    A background tab is hidden in any Chrome (bring it to front before real
    input); a window whose every tab is hidden is covered or minimized.
    All browsers are read at once, each tab with a short time limit.
    """
    import asyncio

    from .cdp_client import CDPClient, get_ws_url

    async def tab(cdp, target: PageTarget) -> None:
        try:
            session = (await asyncio.wait_for(cdp.send(
                method="Target.attachToTarget",
                params={"targetId": target.target_id, "flatten": True},
            ), timeout=2.0))["sessionId"]
        except Exception:
            return
        try:
            window = await asyncio.wait_for(cdp.send(
                method="Browser.getWindowForTarget",
                params={"targetId": target.target_id},
            ), timeout=2.0)
            target.window_id = window.get("windowId")
        except Exception:
            pass
        try:
            result = await asyncio.wait_for(cdp.send(
                method="Runtime.evaluate",
                params={"expression": "document.visibilityState", "returnByValue": True},
                session_id=session,
            ), timeout=2.0)
            value = result.get("result", {}).get("value")
            if value in ("visible", "hidden"):
                target.visibility = value
        except Exception:
            pass  # a discarded or frozen tab does not answer
        finally:
            try:
                await asyncio.wait_for(cdp.send(
                    method="Target.detachFromTarget", params={"sessionId": session},
                ), timeout=2.0)
            except Exception:
                pass

    async def one(port: int, targets: list[PageTarget]) -> None:
        try:
            async with CDPClient(ws_url=get_ws_url(port=port, target_type="browser", host=STATUS_HOST)) as cdp:
                await asyncio.gather(*(tab(cdp, t) for t in targets))
        except Exception:
            return

    async def run() -> None:
        await asyncio.wait_for(
            asyncio.gather(*(one(p, t) for p, t in targets_by_port.items() if t)),
            timeout=8.0,
        )

    try:
        asyncio.run(run())
    except Exception:
        pass


def hidden_windows(status: "InstanceStatus") -> list[int | None]:
    """The windows of a headed browser in which no tab is visible.

    A window with one visible tab is fine (its other tabs are background tabs).
    Windows are told apart by Chrome's window id when every tab has one, else
    by tab order (``target.window``); with neither the whole browser counts as one window.
    A window is reported only when every one of its tabs answered and all are
    hidden: a tab that did not answer might be the one in front. Returned as
    ``target.window`` numbers (None when tab order is unavailable).
    """
    if not status.alive or (status.placement or {}).get("kind") == "headless":
        return []
    # Window ids only when every tab has one: a mix would split one window.
    by_id = all(t.window_id is not None for t in status.targets)
    windows: dict[object, list[PageTarget]] = {}
    for target in status.targets:
        key = target.window_id if by_id else target.window
        windows.setdefault(key, []).append(target)
    hidden = []
    for tabs in windows.values():
        if all(t.visibility == "hidden" for t in tabs):
            label = tabs[0].window
            if label not in hidden:
                hidden.append(label)
    return hidden

def get_instance_status(
    *,
    instance_name: str | None = None,
    registry_path: str | None = None,
    order_tabs: bool = False,
    visibility: bool = False,
    passive_unowned: bool = False,
) -> list[InstanceStatus]:
    """Get status for all instances, one named instance, or a matched set.

    When instance_name is provided it may be a literal name (returning a
    single-element list, raising InstanceNotFoundError if not found) or a glob
    pattern, which returns every matching instance in name order.
    When instance_name is None, returns all registered instances.
    With passive_unowned, that overview only contacts debugging ports whose
    listening browser can be verified as belonging to the caller's session.

    Each instance is enriched with live page target data from Chrome.
    Dead instances have empty target lists. ``order_tabs`` lists each
    browser's tabs in on-screen order (see order_targets); otherwise they are
    numbered by target id.
    """
    passive_overview = passive_unowned and instance_name is None
    if instance_name is not None:
        names = resolve_instance_names(
            name_or_pattern=instance_name,
            registry_path=registry_path,
        )
        instances = [
            lookup(instance_name=name, registry_path=registry_path)
            for name in names
        ]
    else:
        instances = enumerate_instances(registry_path=registry_path, probe_ports=not passive_overview)

    from .desktop import browser_placements
    from .owner import find_owner, owner_alive, same_owner

    placements = browser_placements([info.port for info in instances if info.alive])
    caller = find_owner()

    results = []
    for info in instances:
        yours = same_owner(info.owner, caller)
        # The registry entry's owner alone is insufficient when another
        # browser has taken over its port.
        targets_skipped = info.alive and passive_overview and not (
            yours and info.user_data_dir and port_listener_profile(info.port) == info.user_data_dir
        )

        results.append(InstanceStatus(
            name=info.name,
            port=info.port,
            alive=info.alive,
            targets=query_targets(port=info.port) if info.alive and not targets_skipped else [],
            placement=placements.get(info.port) if info.alive else None,
            owner=info.owner,
            owner_alive=owner_alive(info.owner) if info.owner else None,
            yours=yours,
            targets_skipped=targets_skipped,
            quiet_page=info.quiet_page,
        ))

    # A quiet-page browser is only read from /json (no extension, no script).
    inspected = [s for s in results if s.alive and not s.targets_skipped and not s.quiet_page]
    if order_tabs:
        ordered = order_targets({s.port: s.targets for s in inspected})
        for status in inspected:
            status.tab_order = status.port in ordered or len(status.targets) <= 1
            if len(status.targets) == 1:
                # A lone tab needs no lookup: it is the first tab of the only window.
                status.targets[0].window, status.targets[0].position = 1, 1
    if visibility:
        check_visibility({
            s.port: s.targets for s in inspected
            if (s.placement or {}).get("kind") != "headless"
        })
    return results


def placement_label(placement: dict | None) -> str | None:
    """A short tag for a browser that is NOT on the user's screen, else None.

    Only off-screen placements are worth a tag: a window on a virtual display
    (an Xvfb) or no window at all (headless) is invisible, and easy to lose track
    of. A browser on the user's own desktop is the unremarkable default.
    """
    if not placement:
        return None
    if placement["kind"] == "headless":
        return "headless"
    if placement["kind"] == "virtual":
        return f"{placement['server']} {placement['display']}"
    return None


def display_label(placement: dict | None) -> str | None:
    """Where a live browser is, for the status header: "desktop :1",
    "Xvfb :100" or "headless"."""
    if not placement:
        return None
    if placement["kind"] == "desktop":
        return f"desktop {placement['display']}"
    return placement_label(placement)


def owner_label(status: InstanceStatus) -> str:
    """Who a live browser belongs to, for the status header."""
    from .owner import describe

    if status.owner is None:
        return "kept"
    who = f"owner {describe(status.owner)}"
    if status.owner_alive is False:
        return f"ORPHAN: {who} has exited"
    if status.yours:
        return f"{who} (yours)"
    if status.owner_alive is None:
        return f"{who} (cannot check from here)"
    return who


def format_status_text(statuses: list[InstanceStatus]) -> str:
    """Format instance status as human-readable text.

    Each header names where the browser is (``[desktop :1]``, ``[Xvfb :100]``,
    ``[headless]``) and who it belongs to: an agent session that owns it,
    ``kept`` for one that runs until stopped, or ``ORPHAN`` when its owner
    has exited.
    """
    lines = []
    for status in statuses:
        header = f"{status.name}  port {status.port}"
        if not status.alive:
            header += "  DEAD"
        label = display_label(status.placement)
        if label:
            header += f"  [{label}]"
        if status.alive:
            header += f"  {owner_label(status)}"
        if status.quiet_page:
            header += "  quiet-page"
        lines.append(header)

        if status.targets_skipped:
            lines.append("  (tab details skipped: all-instance status only connects to verified browsers you own)")
        if status.alive and status.quiet_page and len(status.targets) > 1:
            lines.append("  (quiet-page: tabs are numbered by target id; select them by --target-id or --url)")
        elif status.alive and len(status.targets) > 1 and not status.tab_order:
            lines.append("  (tab order unavailable: tabs are numbered by target id, not position)")
        if status.alive and status.targets:
            previous_window = status.targets[0].window
            for target in status.targets:
                if target.window != previous_window:
                    lines.append("  --- window")
                    previous_window = target.window
                line = f'  [{target.index}] {target.short_id}  {target.url}  "{target.title}"'
                if target.visibility == "hidden":
                    line += "  (hidden)"
                lines.append(line)
            for warning in visibility_warnings(status):
                lines.append(f"  ! {warning}")

        lines.append("")

    if lines and lines[-1] == "":
        lines.pop()

    orphans = [s.name for s in statuses if s.orphaned]
    if orphans:
        lines.append("")
        lines.append(
            f"{len(orphans)} orphaned instance(s) -- launched by an agent session "
            f"that has exited: {', '.join(orphans)}"
        )
        lines.append("Stop them with: chrome-agent stop --orphans")

    return "\n".join(lines)


def visibility_warnings(status: InstanceStatus) -> list[str]:
    """Plain warnings about hidden pages, for the status text."""
    hidden = hidden_windows(status)
    if not hidden:
        return []
    if None in hidden:  # windows not numbered (tab order unavailable)
        several = len({t.window_id for t in status.targets}) > 1
        which = "a window has no visible tab" if several else "no tab is visible"
    elif len({t.window for t in status.targets}) > 1:
        which = "window " + ", ".join(str(w) for w in hidden) + ": no tab is visible"
    else:
        which = "no tab is visible"
    text = (
        f"HIDDEN -- {which}, so real input waits 5 s per event and page timers "
        f"slow to once a second."
    )
    placement = status.placement or {}
    if placement.get("kind") == "virtual" and placement.get("occlusion_fix") is False:
        text += (
            " It was launched without --disable-backgrounding-occluded-windows, "
            "so another browser on its virtual display covers it; stop it and "
            "launch it again (save and restore keep its sign-ins) to get the fix."
        )
    else:
        text += " Its window is covered or minimized; send Page.bringToFront to a tab."
    return [text]


def format_status_json(statuses: list[InstanceStatus]) -> str:
    """Format instance status as JSON for programmatic consumption."""
    data = []
    for status in statuses:
        entry = {
            "name": status.name,
            "port": status.port,
            "alive": status.alive,
            "display": status.placement,
            "owner": None if status.owner is None else {
                **{k: v for k, v in status.owner.items() if k in ("kind", "pid", "session")},
                "alive": status.owner_alive,
                "yours": status.yours,
            },
            "tab_order": status.tab_order,
            "targets_skipped": status.targets_skipped,
            "targets": [
                {
                    "id": t.short_id,
                    "full_id": t.target_id,
                    "index": t.index,
                    "url": t.url,
                    "title": t.title,
                    "window": t.window,
                    "position": t.position,
                    "visibility": t.visibility,
                }
                for t in status.targets
            ],
            # Windows in which no tab is visible (see hidden_windows): real
            # input to them waits 5 s per event. See targets_skipped for
            # entries whose tabs were deliberately left alone.
            "hidden_windows": hidden_windows(status),
            "warnings": visibility_warnings(status),
        }
        if status.quiet_page:
            entry["quiet_page"] = True
        data.append(entry)
    return json.dumps(data, indent=2)
