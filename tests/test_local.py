"""chrome-agent goes to Chrome by number and past any proxy."""

import asyncio
import http.server
import json
import threading
import urllib.request

import pytest
import websockets

from chrome_agent import cdp_client, connection, instance_status, local, protocol


@pytest.fixture
def chrome():
    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            body = json.dumps({"Browser": "Chrome/1", "webSocketDebuggerUrl": f"ws://{self.headers['Host']}/x"}
                              if self.path == "/json/version" else []).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    hosts = []
    server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, hosts
    server.shutdown()


def test_every_request_names_the_number(chrome):
    port, hosts = chrome
    assert connection.check_cdp_port(port=port).browser_version == "Chrome/1"
    assert cdp_client.get_ws_url(port=port, target_type="browser") == f"ws://127.0.0.1:{port}/x"
    assert protocol.fetch_protocol_schema(port) == []
    assert instance_status.query_targets(port=port) == []
    assert set(hosts) == {f"127.0.0.1:{port}"}


@pytest.fixture
def dead_proxy(monkeypatch):
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")   # nothing listens there
    monkeypatch.setattr(urllib.request, "_opener", None)   # urllib keeps the proxies it saw first


def test_a_proxy_is_not_asked_for_this_computer(chrome, dead_proxy):
    port, _ = chrome
    assert cdp_client.get_targets(port=port) == []


def test_the_websocket_goes_past_a_proxy_too(dead_proxy):
    async def connect():
        async with websockets.serve(lambda ws: ws.wait_closed(), "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with cdp_client.CDPClient(ws_url=f"ws://127.0.0.1:{port}/x") as cdp:
                return cdp._connected

    assert asyncio.run(connect())


@pytest.mark.parametrize("url, here", [("http://127.0.0.1:1/json", True), ("ws://localhost:1/x", True), ("ws://[::1]:1/x", True),
                                       ("ws://example.com/x", False), ("ws://127.0.0.1.example.com/x", False)])
def test_what_counts_as_this_computer(url, here):
    assert local.is_local(url) is here
