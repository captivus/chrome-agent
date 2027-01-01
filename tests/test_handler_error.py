"""An error inside a program's own event handler must not end the connection, and a program whose
output nobody reads any more must still end by itself."""

import asyncio
import json
import logging
import os
import subprocess
import sys

import pytest

from isolation import require_cli_seal

require_cli_seal()

from chrome_agent.cdp_client import CDPClient, get_ws_url
from chrome_agent.errors import EndConnection


class Socket:
    """A test puts in the messages the browser sends; None closes it."""

    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return json.dumps(message)


def test_a_failing_handler_leaves_the_connection_and_the_others_working(caplog):
    async def run():
        client = CDPClient("ws://unused")
        client._ws, client._connected = Socket(), True
        loop = asyncio.create_task(client._recv_loop())
        seen = []
        client.on("Runtime.consoleAPICalled", lambda p: p["args"][0]["value"])  # an object has no "value"
        client.on("Runtime.consoleAPICalled", seen.append)
        waiting = asyncio.create_task(client.send("Page.enable"))
        await asyncio.sleep(0.01)
        event = {"method": "Runtime.consoleAPICalled", "params": {"args": [{"type": "object"}]}}
        for message in (event, event, {"id": 1, "result": {"ok": True}}):
            await client._ws.incoming.put(message)
        assert await asyncio.wait_for(waiting, 1) == {"ok": True}
        assert len(seen) == 2 and client._connected
        await client._ws.incoming.put(None)     # a real end still ends it
        await asyncio.wait_for(loop, 1)
        assert not client._connected

    with caplog.at_level(logging.ERROR, logger="chrome_agent.cdp_client"):
        asyncio.run(run())
    said = [r for r in caplog.records if "Runtime.consoleAPICalled" in r.getMessage()]
    assert len(said) == 1 and "KeyError" in caplog.text, "told once, with the cause"


def test_a_handler_can_end_the_connection_and_frees_whoever_waits():
    """Seen in review: a program whose output had closed hung on a reply that never came."""

    async def run():
        client = CDPClient("ws://unused")
        client._ws, client._connected = Socket(), True
        loop = asyncio.create_task(client._recv_loop())

        def closed(_params):
            raise EndConnection("output closed")

        client.on("Page.loadEventFired", closed)
        waiting = asyncio.create_task(client.send("Page.enable"))
        await asyncio.sleep(0.01)
        await client._ws.incoming.put({"method": "Page.loadEventFired", "params": {}})
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(waiting, 1)
        await asyncio.wait_for(loop, 1)
        assert not client._connected

    asyncio.run(run())


def test_a_removed_handler_leaves_no_record():
    client = CDPClient("ws://unused")

    def bad(_params):
        raise KeyError("value")

    client.on("Page.loadEventFired", bad)
    client._report_handler_error("Page.loadEventFired", bad)
    client.off("Page.loadEventFired", bad)
    assert not client._failed_handlers


def test_attach_ends_when_nobody_reads_its_output(tmp_path):
    """`chrome-agent attach ... | head`: the next event finds the pipe closed. This used to work only
    because the handler's error ended the connection."""
    import select
    import shutil
    import signal

    from chrome_agent.launcher import launch_browser

    registry = str(tmp_path / "registry.json")
    browser = asyncio.run(launch_browser(headless=True, pin_to_desktop=False, registry_path=registry,
                                         working_dir=str(tmp_path)))
    stub = ("import asyncio\nfrom chrome_agent.attach import run_attach\n"
            f"asyncio.run(run_attach(instance_name={browser.name!r}, subscriptions=['Page.loadEventFired'], "
            f"registry_path={registry!r}))\n")
    proc = subprocess.Popen([sys.executable, "-c", stub], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    try:
        assert select.select([proc.stdout], [], [], 15)[0], "attach never got ready"
        assert json.loads(proc.stdout.readline())["status"] == "ready"
        proc.stdout.close()

        async def load():
            async with CDPClient(get_ws_url(port=browser.port, target_type="page")) as page:
                await page.send("Page.navigate", {"url": "data:text/html,hello"})
                await asyncio.sleep(1)

        asyncio.run(load())
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            pytest.fail("attach runs on although nobody reads its output")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        try:
            os.kill(browser.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        shutil.rmtree(browser.user_data_dir, ignore_errors=True)
