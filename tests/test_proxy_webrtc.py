"""A browser launched through a proxy sends no WebRTC packet round it.

Everything stays on this computer: a UDP socket stands in for the STUN server, and the proxy named is
a closed local port.
"""
import asyncio
import os
import shutil
import signal
import socket

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent.cdp_client import CDPClient, get_ws_url
from chrome_agent.launcher import launch_browser, names_a_proxy

PROXY = "--proxy-server=http://127.0.0.1:9"
ASK_STUN = """(async () => {
  const p = new RTCPeerConnection({iceServers: [{urls: 'stun:127.0.0.1:%d'}]});
  p.createDataChannel('x');
  await p.setLocalDescription(await p.createOffer());
  await new Promise(r => setTimeout(r, 3000));
  p.close();
})()"""


@pytest.mark.parametrize("args, proxied", [
    ([PROXY], True),
    (["--lang=en", " -proxy-server=socks5://h:1 "], True),
    (["--proxy-pac-url=http://h/p.pac"], True),
    (["--proxy-auto-detect"], True),
    (["--proxy-bypass-list=*"], False),
    (["--", PROXY], False),
    ([" -- ", PROXY], False),
    (["https://example.com/?--proxy-server=x"], False),
    ([], False),
    (None, False),
])
def test_names_a_proxy(args, proxied):
    assert names_a_proxy(args) is proxied


def has_network() -> bool:
    """WebRTC sends nothing, whatever its policy, on a computer with only a loopback interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # sends nothing: it only looks for a route
            return True
        except OSError:
            return False


needs_network = pytest.mark.skipif(not has_network(), reason="no network interface but loopback")


def stun_packets(tmp_path, chrome_args) -> int:
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.setblocking(False)

    async def run():
        info = await launch_browser(headless=True, pin_to_desktop=False, extra_args=chrome_args,
                                    registry_path=str(tmp_path / "registry.json"))
        try:
            async with CDPClient(get_ws_url(port=info.port)) as cdp:
                await cdp.send("Runtime.evaluate", {"expression": ASK_STUN % server.getsockname()[1],
                                                    "awaitPromise": True})
        finally:
            os.kill(info.pid, signal.SIGTERM)
            shutil.rmtree(info.user_data_dir, ignore_errors=True)

    try:
        asyncio.run(run())
        n = 0
        while True:
            try:
                server.recv(2048)
                n += 1
            except BlockingIOError:
                return n
    finally:
        server.close()


@needs_network
def test_webrtc_stays_behind_the_proxy(tmp_path):
    assert stun_packets(tmp_path, [PROXY]) == 0


@needs_network
def test_a_callers_own_policy_wins(tmp_path):
    """Also the control for the test above: with Chrome's default policy the packets do go out."""
    assert stun_packets(tmp_path, [PROXY, "--webrtc-ip-handling-policy=default"]) > 0
