"""Hardware rendering for a browser on a virtual display.

An Xvfb has no GPU behind its GL, so Chrome there ends up on Mesa's CPU
renderer, which it blocklists: pages get no WebGL at all. Vulkan does not go
through the X server, so ANGLE's Vulkan backend reaches the machine's real GPU.

Whether it does is measured, not assumed: the first virtual-display launch with
a given Chrome, kernel driver and GPU access asks the running browser what it renders
with. Hardware: keep the flag from then on. Anything else (no GPU, Mesa
lavapipe, SwiftShader, no WebGL): that browser is started again without the
flag, exactly as before this module existed, and the answer is remembered.
"""

import asyncio
import json
import os
import platform
import tempfile
import threading
import time

from .cdp_client import CDPClient, get_ws_url

VULKAN_FLAGS = ("--use-angle=vulkan",)

# A caller passing any of these has chosen a renderer; leave it alone.
_RENDERER_FLAGS = (
    "--use-angle", "--use-gl", "--disable-gpu", "--use-vulkan",
    "--enable-unsafe-swiftshader",
)
# Seconds the browser has to say what it renders with.
PROBE_LIMIT = 5.0

_SOFTWARE = ("llvmpipe", "lavapipe", "softpipe", "swiftshader", "swrast", "software")


def caller_chose_renderer(args: list[str] | None) -> bool:
    return any(a.startswith(_RENDERER_FLAGS) for a in args or [])


def has_render_node() -> bool:
    """Can this process open a GPU? (False in most containers and VMs.)"""
    try:
        nodes = [n for n in os.listdir("/dev/dri") if n.startswith("renderD")]
    except OSError:
        return False
    return any(os.access(f"/dev/dri/{n}", os.R_OK | os.W_OK) for n in nodes)


def is_hardware(renderer: str) -> bool:
    low = (renderer or "").lower()
    return bool(low) and not any(word in low for word in _SOFTWARE)


def _cache_path() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "chrome-agent", "vulkan.json")


def cache_key(binary: str) -> str:
    """Changes when Chrome, the kernel or the NVIDIA driver does."""
    real = os.path.realpath(binary)
    try:
        # Read the real browser beside a wrapper script too, if there is one.
        chrome = os.path.join(os.path.dirname(real), "chrome")
        stamp = os.stat(chrome if os.path.exists(chrome) else real)
        built = f"{stamp.st_mtime_ns}-{stamp.st_size}"
    except OSError:
        built = "?"
    try:
        with open("/sys/module/nvidia/version") as f:
            driver = f.read().strip()
    except OSError:
        driver = "-"
    return f"{real}|{built}|{platform.release()}|{driver}"


def recall(binary: str) -> bool | None:
    """The remembered answer for this Chrome and driver, or None."""
    try:
        with open(_cache_path()) as f:
            data = json.load(f)
        answer = data.get(cache_key(binary))
    except (OSError, ValueError, AttributeError):
        return None
    return answer if isinstance(answer, bool) else None


def remember(binary: str, works: bool) -> None:
    """Keep only the current answer. Best effort: without it the next launch asks again."""
    path = _cache_path()
    tmp = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "w") as f:
            json.dump({cache_key(binary): works}, f)
        os.replace(tmp, path)
    except OSError:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def wanted(binary: str, extra_args: list[str] | None) -> bool:
    """Should a virtual-display launch try Vulkan?"""
    return (
        not caller_chose_renderer(extra_args)
        and has_render_node()
        and recall(binary) is not False
    )


async def renders_on_hardware(port: int) -> bool | None:
    """Does the running browser render on hardware? None if it would not say
    within PROBE_LIMIT.

    The question is asked on a thread of its own, which is simply left behind
    at the limit: cancelling a CDP exchange waits for the other end to close,
    and an end that has stopped answering does not. It ends with the browser.
    """
    answer: list[bool | None] = []
    thread = threading.Thread(target=lambda: answer.append(asyncio.run(_ask(port))), daemon=True)
    thread.start()
    deadline = time.monotonic() + PROBE_LIMIT
    while thread.is_alive() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    return answer[0] if answer else None


async def _ask(port: int) -> bool | None:
    try:
        async with CDPClient(ws_url=get_ws_url(port=port, target_type="browser")) as cdp:
            info = await cdp.send(method="SystemInfo.getInfo")
    except Exception:
        return None
    gpu = info.get("gpu", {})
    renderer = (gpu.get("auxAttributes") or {}).get("glRenderer") or ""
    webgl = (gpu.get("featureStatus") or {}).get("webgl", "")
    return is_hardware(renderer) and webgl.startswith("enabled")
