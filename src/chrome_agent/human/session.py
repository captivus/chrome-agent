"""HumanSession: one held CDP connection to one page, driven as a person would.

Everything the page receives comes through CDP's Input domain (trusted
events: ``isTrusted`` is true) with the timing of ``motion``: pointer paths,
dwell, press holds, key timing with rollover and typos, wheel flicks. Nothing
runs in the page: no ``Runtime.*``, no ``scrollIntoView``, no injected script.
Reading is done from what the browser knows (screenshots, the accessibility
tree, layout), never from page JavaScript.

    async with HumanSession("mysite-01", url_part="example") as h:
        await h.click((400, 300, 120, 40))
        await h.type_text("hello")

The pointer position is kept per instance in a small state file next to the
registry, so the next session (the next CLI command) starts where this one
left the pointer.
"""

import asyncio
import base64
import json
import math
import os
import random
import re
import subprocess
import tempfile
import time
from pathlib import Path

from ..cdp_client import CDPClient, get_ws_url
from ..registry import _resolve_path, lookup
from ..state_dir import STATE_DIR
from . import motion
from .keys import MODIFIER_BITS, named_key, vk_for_code
from ..utils import while_in_use


class HumanError(Exception):
    """A human action could not be done as asked (nothing was faked instead)."""


POINTER_STATE_FILE = "human-pointer.json"


def _pointer_state_path(registry_path: str | None) -> str:
    return os.path.join(os.path.dirname(_resolve_path(registry_path)), POINTER_STATE_FILE)


def load_pointer(instance: str, user_data_dir: str, registry_path: str | None = None) -> tuple[float, float] | None:
    """The pointer position the last session left for this browser, if any."""
    try:
        with open(_pointer_state_path(registry_path)) as f:
            entry = json.load(f).get(instance)
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict) or entry.get("user_data_dir") != user_data_dir:
        return None  # a different browser that reused the name
    try:
        return float(entry["x"]), float(entry["y"])
    except (KeyError, TypeError, ValueError):
        return None


def load_drift(instance: str, user_data_dir: str, registry_path: str | None = None):
    """The resting hand (a motion.DriftState) the last session left, if any.

    It lets ``chrome-agent human read`` run as separate commands continue one
    slow slide around one rest point, as reads within a session do.
    """
    try:
        with open(_pointer_state_path(registry_path)) as f:
            entry = json.load(f).get(instance)
        if entry.get("user_data_dir") != user_data_dir:
            return None
        drift = entry["drift"]
        return motion.DriftState(float(drift["heading"]),
                                 (float(drift["rest"][0]), float(drift["rest"][1])))
    except (OSError, ValueError, AttributeError, KeyError, TypeError, IndexError):
        return None


def save_pointer(instance: str, user_data_dir: str, pos: tuple[float, float],
                 registry_path: str | None = None, drift=None) -> None:
    path = _pointer_state_path(registry_path)
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[instance] = {"x": pos[0], "y": pos[1], "user_data_dir": user_data_dir, "at": time.time()}
    if drift is not None:
        data[instance]["drift"] = {"heading": drift.heading, "rest": list(drift.rest_point)}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=POINTER_STATE_FILE + ".", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        while_in_use(lambda: os.replace(tmp, path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _as_target(target) -> tuple[tuple[float, float] | None, tuple | None]:
    """(point, box) from (x, y), (x, y, w, h), or a dict with x/y[/w/h] or a ``box``."""
    if isinstance(target, dict):
        if "box" in target:
            return _as_target(target["box"])
        if "w" in target or "width" in target:
            return None, motion._box(target)
        return (float(target["x"]), float(target["y"])), None
    if len(target) == 2:
        return (float(target[0]), float(target[1])), None
    if len(target) == 4:
        return None, motion._box(target)
    raise ValueError("a target is (x, y), (x, y, w, h) or a box dict")


class HumanSession:
    """Drive one page target with trusted input and human timing.

    ``instance`` is a registered instance name. The page is chosen by
    ``target_id`` (prefix) or ``url_part`` (substring), or is the only page.
    ``seed`` makes the motion reproducible. ``record`` is a JSONL file that
    gets every CDP command sent, with a timestamp (evidence of what the page
    was sent). ``focus`` sends Page.bringToFront and
    Emulation.setFocusEmulationEnabled, so keys reach the page on a virtual
    display (which has no window focus).
    """

    def __init__(
        self,
        instance: str,
        url_part: str | None = None,
        target_id: str | None = None,
        *,
        seed: int | None = None,
        record: str | Path | None = None,
        registry_path: str | None = None,
        focus: bool = True,
    ):
        self.instance = instance
        self.url_part = url_part
        self.target_id = target_id
        self.rng = random.Random(seed)
        self.record_path = Path(record) if record else None
        self.registry_path = registry_path
        self.focus = focus
        self.info = None
        self.cdp: CDPClient | None = None
        self.session_id: str | None = None
        self.page_target: str | None = None
        self.pos: tuple[float, float] | None = None
        # The resting hand: drift heading, rest point and rest spell carried
        # from one pause to the next (set up at the first pause).
        self._drift: motion.DriftState | None = None
        self._record_file = None
        self._page_enabled = False
        self._held: set[str] = set()  # modifier keys currently down
        self._buttons = 0

    # -- connection ---------------------------------------------------------

    async def __aenter__(self) -> "HumanSession":
        self.info = lookup(instance_name=self.instance, registry_path=self.registry_path)
        if not self.info.alive:
            raise HumanError(f"{self.instance} is not running")
        if self.record_path:
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            self._record_file = open(self.record_path, "a", encoding="utf-8")
        self.cdp = CDPClient(ws_url=get_ws_url(port=self.info.port, target_type="browser"))
        await self.cdp.connect()
        try:
            self.page_target = await self._resolve_target()
            result = await self._browser_send("Target.attachToTarget",
                                              {"targetId": self.page_target, "flatten": True})
            self.session_id = result["sessionId"]
            if self.focus:
                await self._send("Page.bringToFront")
                await self._send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            self.pos = load_pointer(self.instance, self.info.user_data_dir, self.registry_path)
            if self.pos is not None:
                self._drift = load_drift(self.instance, self.info.user_data_dir, self.registry_path)
            if self.pos is None:
                w, h = await self._viewport_size()
                # Where a hand resting on a mouse usually leaves the pointer:
                # somewhere in the middle-lower part of the page, not a corner.
                self.pos = (float(round(w * self.rng.uniform(0.35, 0.7))),
                            float(round(h * self.rng.uniform(0.45, 0.8))))
        except BaseException:
            await self.cdp.close()
            if self._record_file:
                self._record_file.close()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            for key in list(self._held):
                await self._key_event("keyUp", named_key(key))
            if self.pos is not None and self.info is not None:
                save_pointer(self.instance, self.info.user_data_dir, self.pos, self.registry_path,
                             drift=self._drift)
            if self.session_id:
                try:
                    await self._browser_send("Target.detachFromTarget", {"sessionId": self.session_id})
                except Exception:
                    pass
        finally:
            if self.cdp:
                await self.cdp.close()
            if self._record_file:
                self._record_file.close()

    async def _resolve_target(self) -> str:
        from ..attach import resolve_target

        targets = (await self._browser_send("Target.getTargets")).get("targetInfos", [])
        pages = sorted((t for t in targets if t.get("type") == "page"), key=lambda t: t["targetId"])
        for n, page in enumerate(pages, start=1):
            page["index"] = n
        if not pages:
            raise HumanError(f"{self.instance} has no page targets")
        if self.target_id:
            return resolve_target(pages, self.target_id, "id")
        if self.url_part:
            return resolve_target(pages, self.url_part, "url")
        return resolve_target(pages, None, None)

    def _log(self, method: str, params: dict | None, session: bool) -> None:
        if self._record_file:
            self._record_file.write(json.dumps({
                "t": round(time.time(), 6), "method": method, "params": params or {},
                "session": "page" if session else "browser",
            }) + "\n")

    async def _browser_send(self, method: str, params: dict | None = None) -> dict:
        self._log(method, params, session=False)
        return await self.cdp.send(method=method, params=params)

    async def _send(self, method: str, params: dict | None = None) -> dict:
        self._log(method, params, session=True)
        return await self.cdp.send(method=method, params=params, session_id=self.session_id)

    async def send(self, method: str, params: dict | None = None) -> dict:
        """A raw CDP command on the held page session, for sensing.

        On a --quiet-page instance the same refusals as one-shots apply (no
        Runtime.* but getIsolateId, no Debugger.*, no injected scripts, no
        identity overrides, no DOM.setFileInputFiles outside choose_file).
        """
        if self.info.quiet_page:
            from ..quiet import check
            check(method, self.instance, params)
        return await self._send(method, params)

    async def _ensure_page(self) -> None:
        if not self._page_enabled:
            await self._send("Page.enable")
            self._page_enabled = True

    async def _wait_schedule(self, start: float, offset: float) -> None:
        """Sleep until ``start + offset`` on the loop clock (no drift from send latency)."""
        loop = asyncio.get_running_loop()
        delay = start + offset - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)

    # -- sensing ------------------------------------------------------------

    async def _viewport_size(self) -> tuple[float, float]:
        metrics = await self._send("Page.getLayoutMetrics")
        vp = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
        return float(vp.get("clientWidth", 1280)), float(vp.get("clientHeight", 800))

    async def viewport(self) -> dict:
        """The visible page area in CSS px: ``{"w": ..., "h": ...}``."""
        w, h = await self._viewport_size()
        return {"w": w, "h": h}

    async def screenshot(self, fmt: str = "png") -> bytes:
        """A screenshot of the page (Page.captureScreenshot; not page-observable)."""
        result = await self._send("Page.captureScreenshot", {"format": fmt})
        return base64.b64decode(result["data"])

    async def address(self) -> str:
        """The page's current URL, from the browser (Target.getTargetInfo), not the page."""
        info = await self._browser_send("Target.getTargetInfo", {"targetId": self.page_target})
        return info["targetInfo"]["url"]

    async def ax_find(self, role: str | None = None, name: str | None = None,
                      name_re: str | None = None, within=None) -> list[dict]:
        """Accessibility nodes matching role / exact name / name regex.

        ``within`` limits the search to a subtree: a backendDOMNodeId or an
        item returned by ax_find. Each result: role, name, value, checked,
        url, backendDOMNodeId, box {x, y, w, h} in viewport CSS px (None when
        the node has no layout box) and visible (box non-empty and inside the
        viewport). Read from the browser's accessibility tree and layout, never
        from page JavaScript.
        """
        if isinstance(within, dict):
            within = within.get("backendDOMNodeId")
        if within is None:
            doc = await self._send("DOM.getDocument", {"depth": 0})
            within = doc["root"]["backendNodeId"]
        params = {"backendNodeId": within}
        if role:
            params["role"] = role
        if name is not None:
            params["accessibleName"] = name
        try:
            nodes = (await self._send("Accessibility.queryAXTree", params)).get("nodes", [])
        except Exception:
            nodes = [n for n in (await self._send("Accessibility.getFullAXTree")).get("nodes", [])
                     if (role is None or _ax_value(n.get("role")) == role)
                     and (name is None or _ax_value(n.get("name")) == name)]
        pattern = re.compile(name_re) if name_re else None
        vw, vh = await self._viewport_size()
        out = []
        for node in nodes:
            if node.get("ignored") or _ax_value(node.get("role")) == "InlineTextBox":
                continue
            node_name = _ax_value(node.get("name")) or ""
            if pattern and not pattern.search(node_name):
                continue
            props = {p.get("name"): _ax_value(p.get("value")) for p in node.get("properties", [])}
            backend = node.get("backendDOMNodeId")
            box = await self._box(backend) if backend else None
            visible = bool(box and box["w"] > 0 and box["h"] > 0
                           and box["x"] < vw and box["y"] < vh
                           and box["x"] + box["w"] > 0 and box["y"] + box["h"] > 0)
            out.append({
                "role": _ax_value(node.get("role")),
                "name": node_name,
                "value": _ax_value(node.get("value")),
                "checked": props.get("checked"),
                "url": props.get("url"),
                "backendDOMNodeId": backend,
                "box": box,
                "visible": visible,
            })
        return out

    async def _box(self, backend_node_id: int) -> dict | None:
        try:
            model = (await self._send("DOM.getBoxModel", {"backendNodeId": backend_node_id}))["model"]
        except Exception:
            return None
        quad = model["content"]
        xs, ys = quad[0::2], quad[1::2]
        return {"x": min(xs), "y": min(ys), "w": max(xs) - min(xs), "h": max(ys) - min(ys)}

    # -- pointer ------------------------------------------------------------

    async def _mouse(self, kind: str, x: float, y: float, **extra) -> None:
        params = {"type": kind, "x": x, "y": y, "modifiers": self._modifiers(),
                  "buttons": self._buttons, "pointerType": "mouse"}
        params.update(extra)
        await self._send("Input.dispatchMouseEvent", params)

    async def _follow(self, steps: list[tuple[float, float, float]]) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        offset = 0.0
        for x, y, dt in steps:
            offset += dt
            await self._wait_schedule(start, offset)
            await self._mouse("mouseMoved", x, y,
                              **({"button": "left"} if self._buttons & 1 else {}))
            self.pos = (x, y)

    async def move_to(self, x: float, y: float, *, target_w: float = 20.0) -> int:
        """Move the pointer to (x, y) along a human path. Returns the number of moves sent."""
        vw, vh = await self._viewport_size()
        steps = motion.pointer_path(self.pos, (x, y), target_w=target_w, rng=self.rng, viewport=(vw, vh))
        await self._follow(steps)
        self._rest_here()
        return len(steps)

    def _rest_here(self) -> None:
        """An aimed move, click or scroll: idle drift now stays near here."""
        if self._drift is not None:
            self._drift.rest_at(self.pos)

    async def click(self, target, *, button: str = "left") -> tuple[float, float]:
        """Move to the target, rest, press, hold, release. Returns the point clicked.

        ``target`` is (x, y), (x, y, w, h) or a box dict (e.g. an ax_find item):
        with a box, the point is aimed inside it (aim_point).
        """
        point, box = _as_target(target)
        if box is not None:
            point = motion.aim_point(box, self.rng)
            target_w = max(min(box[2], box[3]), 4.0)
        else:
            target_w = 20.0
        await self.move_to(*point, target_w=target_w)
        await asyncio.sleep(motion.dwell_before_click(self.rng))
        x, y = self.pos
        bit = {"left": 1, "right": 2, "middle": 4}[button]
        self._buttons |= bit
        await self._mouse("mousePressed", x, y, button=button, clickCount=1)
        await asyncio.sleep(motion.press_hold(self.rng))
        self._buttons &= ~bit
        await self._mouse("mouseReleased", x, y, button=button, clickCount=1)
        return x, y

    async def scroll(self, dy: float, at: tuple[float, float] | None = None, *, trackpad: bool = False) -> int:
        """Scroll by about ``dy`` px with wheel events at ``at`` (moving there first). Returns ticks sent."""
        if at is not None and math.hypot(at[0] - self.pos[0], at[1] - self.pos[1]) > 3:
            await self.move_to(*at, target_w=80.0)
            await asyncio.sleep(self.rng.uniform(0.08, 0.3))
        ticks = motion.wheel_ticks(dy, self.rng, trackpad=trackpad)
        loop = asyncio.get_running_loop()
        start, offset = loop.time(), 0.0
        for delta, dt in ticks:
            offset += dt
            await self._wait_schedule(start, offset)
            x, y = self.pos
            await self._mouse("mouseWheel", x, y, deltaX=0, deltaY=delta)
        self._rest_here()
        return len(ticks)

    # -- keyboard -----------------------------------------------------------

    def _modifiers(self) -> int:
        return sum(MODIFIER_BITS[k] for k in self._held)

    async def _key_event(self, kind: str, info, commands: list[str] | None = None) -> None:
        if info.key in MODIFIER_BITS:
            if kind == "keyUp":
                self._held.discard(info.key)
            else:
                self._held.add(info.key)
        params = {
            "type": kind,
            "key": info.key,
            "code": info.code,
            "windowsVirtualKeyCode": info.vk or vk_for_code(info.code),
            "nativeVirtualKeyCode": info.vk or vk_for_code(info.code),
            "modifiers": self._modifiers(),
        }
        if kind == "keyDown" and info.text:
            params["text"] = info.text
            params["unmodifiedText"] = info.text.lower() if len(info.text) == 1 else info.text
        if info.code.startswith("Shift") or info.code.startswith("Control") \
                or info.code.startswith("Alt") or info.code.startswith("Meta"):
            params["location"] = 1
        if commands:
            params["commands"] = commands
        await self._send("Input.dispatchKeyEvent", params)

    async def type_text(self, text: str, *, wpm: float | None = None, typo_rate: float | None = None,
                        newline: str = "enter") -> int:
        """Type ``text`` key by key (typos and all). Returns the number of key actions."""
        from .keys import KeyInfo

        actions = motion.keystrokes(text, self.rng, wpm=wpm, typo_rate=typo_rate, newline=newline)
        loop = asyncio.get_running_loop()
        start, offset = loop.time(), 0.0
        for a in actions:
            offset += a.dt
            await self._wait_schedule(start, offset)
            if a.kind == "insert":
                await self._send("Input.insertText", {"text": a.text})
                continue
            info = KeyInfo(a.key, a.code, vk_for_code(a.code), False, a.text)
            if a.kind == "down":
                await self._key_event("keyDown" if a.text else "rawKeyDown", info)
            else:
                await self._key_event("keyUp", info)
        return len(actions)

    async def key(self, name: str, modifiers: list[str] | tuple[str, ...] = ()) -> None:
        """Press one key (Enter, Escape, Tab, ArrowDown, ...), with modifiers held around it."""
        mods = [named_key(m) for m in modifiers]
        main = named_key(name)
        for m in mods:
            await self._key_event("rawKeyDown", m)
            await asyncio.sleep(self.rng.uniform(0.05, 0.15))
        await self._key_event("keyDown" if main.text and not mods else "rawKeyDown", main)
        await asyncio.sleep(motion.press_hold(self.rng) * 0.8)
        await self._key_event("keyUp", main)
        for m in reversed(mods):
            await asyncio.sleep(self.rng.uniform(0.03, 0.12))
            await self._key_event("keyUp", m)

    def _display(self) -> str:
        display = self.info.display
        if not display:
            from ..desktop import process_display
            display = process_display(self.info.pid)
        if not display:
            raise HumanError(
                f"{self.instance} has no X display (headless?), so there is no clipboard to paste from"
            )
        return display

    async def paste(self, text: str) -> None:
        """Paste ``text`` as a person does: clipboard, then Ctrl+V.

        The text is put on the CLIPBOARD selection of the browser's own X
        display by an ``xclip`` that runs only for this paste (it is stopped
        afterwards, so the text does not linger on the clipboard). The page
        receives a trusted ``paste`` event with the text in clipboardData.
        """
        display = self._display()
        env = {**os.environ, "DISPLAY": display}
        env.pop("WAYLAND_DISPLAY", None)
        # One clipboard per X display: a second paste on the same display
        # between our setting it and our Ctrl+V would paste its text here.
        # Held from setting the clipboard to clearing it.
        lock = await _lock_display_clipboard_async(display)
        try:
            await self._paste_holding_clipboard(text, env)
        finally:
            os.close(lock)  # releases the flock

    async def _paste_holding_clipboard(self, text: str, env: dict) -> None:
        try:
            owner = subprocess.Popen(["xclip", "-quiet", "-selection", "clipboard"],
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=env)
        except FileNotFoundError:
            raise HumanError("paste needs xclip (apt install xclip)") from None
        try:
            owner.stdin.write(text.encode("utf-8"))
            owner.stdin.close()
            await self._wait_clipboard(text, env, owner)
            ctrl, v = named_key("Control"), named_key("v")
            await asyncio.sleep(self.rng.uniform(0.05, 0.2))
            await self._key_event("rawKeyDown", ctrl)
            await asyncio.sleep(self.rng.uniform(0.06, 0.18))
            await self._key_event("rawKeyDown", v, commands=["paste"])
            await asyncio.sleep(min(max(self.rng.lognormvariate(math.log(0.085), 0.25), 0.05), 0.13))
            await self._key_event("keyUp", v)
            await asyncio.sleep(self.rng.uniform(0.03, 0.12))
            await self._key_event("keyUp", ctrl)
            await asyncio.sleep(0.3)  # let the browser finish reading the selection
        finally:
            owner.terminate()
            try:
                owner.wait(timeout=2)
            except subprocess.TimeoutExpired:
                owner.kill()

    async def _wait_clipboard(self, text: str, env: dict, owner: subprocess.Popen) -> None:
        """Wait until the clipboard serves ``text`` (xclip has taken the selection)."""
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if owner.poll() is not None:
                raise HumanError("xclip exited before it could hold the clipboard")
            probe = await asyncio.to_thread(
                subprocess.run, ["xclip", "-o", "-selection", "clipboard"],
                capture_output=True, env=env, timeout=2,
            )
            if probe.returncode == 0 and probe.stdout.decode("utf-8", "replace") == text:
                return
            await asyncio.sleep(0.03)
        raise HumanError("the clipboard did not take the text within 3 s")

    # -- files --------------------------------------------------------------

    async def choose_file(self, target, paths: list[str], *, timeout: float = 3.0) -> None:
        """Click a file control as a person does and pick ``paths`` in the chooser.

        The click is real; the chooser it opens is intercepted
        (Page.setInterceptFileChooserDialog) and answered with the files, so
        the page sees a trusted click and then an ordinary ``change`` event.
        Refuses (HumanError) when no chooser opens: the click did not land on
        a file control.
        """
        files = [os.path.abspath(p) for p in paths]
        missing = [p for p in files if not os.path.isfile(p)]
        if missing:
            raise HumanError(f"no such file: {', '.join(missing)}")
        await self._ensure_page()
        opened: asyncio.Future = asyncio.get_running_loop().create_future()

        def on_open(params: dict) -> None:
            if not opened.done():
                opened.set_result(params)

        self.cdp.on(event="Page.fileChooserOpened", callback=on_open, session_id=self.session_id)
        await self._send("Page.setInterceptFileChooserDialog", {"enabled": True})
        try:
            await self.click(target)
            try:
                chooser = await asyncio.wait_for(opened, timeout=timeout)
            except asyncio.TimeoutError:
                raise HumanError(
                    f"no file chooser opened within {timeout:g} s: the click did not land on a file "
                    f"control. Nothing was chosen."
                ) from None
            if chooser.get("mode") == "selectSingle" and len(files) > 1:
                raise HumanError("this file control takes one file; nothing was chosen")
            # The moment spent picking the file in the dialog.
            await asyncio.sleep(motion.reading_pause("decide", self.rng) * 0.5)
            await self._send("DOM.setFileInputFiles",
                             {"files": files, "backendNodeId": chooser["backendNodeId"]})
        finally:
            self.cdp.off(event="Page.fileChooserOpened", callback=on_open)
            try:
                await self._send("Page.setInterceptFileChooserDialog", {"enabled": False})
            except Exception:
                pass

    # -- navigation and pauses ---------------------------------------------

    async def navigate_typed(self, url: str, *, timeout: float = 30.0) -> None:
        """Open ``url`` as if typed in the address bar (transitionType "typed"); wait for load."""
        if self.info.quiet_page:
            from ..quiet import check
            check("Page.navigate", self.instance, {"url": url})
        await self._ensure_page()
        loaded: asyncio.Future = asyncio.get_running_loop().create_future()

        def on_load(_params: dict) -> None:
            if not loaded.done():
                loaded.set_result(True)

        self.cdp.on(event="Page.loadEventFired", callback=on_load, session_id=self.session_id)
        try:
            result = await self._send("Page.navigate", {"url": url, "transitionType": "typed"})
            if result.get("errorText"):
                raise HumanError(f"navigation failed: {result['errorText']}")
            await asyncio.wait_for(loaded, timeout=timeout)
        finally:
            self.cdp.off(event="Page.loadEventFired", callback=on_load)

    async def pause(self, seconds_or_kind=1.0) -> float:
        """Look at the screen for a while, the pointer drifting a little. Returns seconds paused."""
        if isinstance(seconds_or_kind, str):
            seconds = motion.reading_pause(seconds_or_kind, self.rng)
        else:
            seconds = float(seconds_or_kind)
        loop = asyncio.get_running_loop()
        start = loop.time()
        vw, vh = await self._viewport_size()
        if self._drift is None:
            self._drift = motion.DriftState(self.rng.uniform(0, 2 * math.pi), self.pos)
        await self._follow(motion.idle_drift(self.pos, seconds, self.rng, viewport=(vw, vh),
                                             state=self._drift))
        await self._wait_schedule(start, seconds)
        return seconds

    async def read(self, what="read") -> float:
        """Pause as long as reading ``what`` (a kind or a character count) takes."""
        return await self.pause(motion.reading_pause(what, self.rng))


PASTE_LOCK_DIR = STATE_DIR


_LOCAL_HOSTS = {"", "unix", "localhost", "127.0.0.1", "::1"}


def clipboard_lock_name(display: str) -> str:
    """One lock name per X server: ``clipboard-<host>-<number>``.

    A display is ``[host]:number[.screen]``. The clipboard belongs to the
    server, not the screen, so the screen is dropped. ``:95``, ``unix:95``,
    ``localhost:95``, ``127.0.0.1:95`` and this machine's own name are the
    same local server 95 (over a socket or TCP, whichever it listens on), so
    they share ``local``. A display on another host is a different server.
    """
    import socket

    host, sep, rest = display.rpartition(":")
    if not sep:
        host, rest = "", display
    number = rest.split(".", 1)[0] or "0"
    host = host.strip("[]").lower()
    if host in _LOCAL_HOSTS or host == socket.gethostname().lower():
        host = "local"
    return "clipboard-" + re.sub(r"[^A-Za-z0-9.]", "_", f"{host}-{number}")


def _clipboard_lock_fd(display: str) -> int:
    os.makedirs(PASTE_LOCK_DIR, exist_ok=True)
    return os.open(os.path.join(PASTE_LOCK_DIR, clipboard_lock_name(display) + ".lock"),
                   os.O_RDWR | os.O_CREAT, 0o664)


def _lock_display_clipboard(display: str) -> int:
    """Take the exclusive lock on ``display``'s clipboard (blocks); returns the fd to close."""
    import fcntl

    fd = _clipboard_lock_fd(display)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return fd


async def _lock_display_clipboard_async(display: str, poll: float = 0.02) -> int:
    """The same lock, waited for on the event loop (no thread).

    A blocking flock in a worker thread cannot be cancelled: a paste
    cancelled while waiting would leave the thread to take the lock later
    and keep it, with its file open. Polling a non-blocking flock lets a
    cancellation close the file at once, holding nothing.
    """
    import fcntl

    fd = _clipboard_lock_fd(display)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                await asyncio.sleep(poll)
    except BaseException:
        os.close(fd)
        raise


def _ax_value(v):
    if isinstance(v, dict):
        return v.get("value")
    return v
