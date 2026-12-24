"""A reply that comes after its caller stopped waiting must not end the connection."""

import asyncio
import json

import pytest

from chrome_agent.cdp_client import CDPClient


class Socket:
    """Answers nothing by itself; a test puts in the messages the browser sends."""

    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.incoming.get())


@pytest.mark.parametrize("late", [{"result": {}}, {"error": {"code": -32000, "message": "gone"}}])
def test_a_late_reply_leaves_the_connection_working(late):
    async def run():
        client = CDPClient("ws://unused")
        client._ws, client._connected = Socket(), True
        loop = asyncio.create_task(client._recv_loop())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(client.send("DOM.getDocument"), 0.01)
        await client._ws.incoming.put({"id": 1, **late})
        second = asyncio.create_task(client.send("Page.enable"))
        await asyncio.sleep(0.01)
        await client._ws.incoming.put({"id": 2, "result": {"ok": True}})
        assert await asyncio.wait_for(second, 1) == {"ok": True}
        loop.cancel()

    asyncio.run(run())


def test_a_button_is_still_let_go_after_a_late_reply():
    """The harm this did: the page kept a pressed button, because the release could not be sent."""

    async def run():
        client = CDPClient("ws://unused")
        client._ws, client._connected = Socket(), True
        loop = asyncio.create_task(client._recv_loop())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(client.send("DOM.getDocument"), 0.01)
        for number, kind in ((2, "mousePressed"), (3, "mouseReleased")):
            action = asyncio.create_task(client.send("Input.dispatchMouseEvent", {"type": kind}))
            await asyncio.sleep(0.01)
            await client._ws.incoming.put({"id": number, "result": {}})
            await asyncio.wait_for(action, 1)
            if kind == "mousePressed":      # the late reply lands while the button is held
                await client._ws.incoming.put({"id": 1, "result": {}})
                await asyncio.sleep(0.01)
        assert [m["params"]["type"] for m in client._ws.sent if "params" in m] == ["mousePressed", "mouseReleased"]
        loop.cancel()

    asyncio.run(run())
