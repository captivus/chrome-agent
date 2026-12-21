"""The tab-title label must never loop with the page's own title changes.

Backport of ccfab3a's tests to the 0.5.3 line. The overlay script runs for
real in the session's headless browser. Every evaluate has a timeout: a loop
in the page's title observers is a main thread that never frees up, and it
shows as a Runtime.evaluate that does not answer.
"""

import asyncio

import pytest

from chrome_agent.cdp_client import CDPClient, get_ws_url
from chrome_agent.supervisor import build_overlay_script

from conftest import CDP_PORT  # noqa: E402
LABEL = "\U0001f916 "
EVAL_TIMEOUT = 5.0


async def _eval(cdp: CDPClient, expression: str):
    result = await asyncio.wait_for(
        cdp.send(method="Runtime.evaluate",
                 params={"expression": expression, "returnByValue": True, "awaitPromise": True}),
        timeout=EVAL_TIMEOUT)
    return result["result"].get("value")


async def _fresh_page(cdp: CDPClient, title: str) -> None:
    await cdp.send(method="Page.enable")
    await cdp.send(method="Page.navigate", params={"url": f"data:text/html,<title>{title}</title><p>x"})
    for _ in range(50):
        if await _eval(cdp, "document.readyState") == "complete":
            return
        await asyncio.sleep(0.1)


async def _client() -> CDPClient:
    return CDPClient(ws_url=get_ws_url(port=CDP_PORT, target_type="page"))


@pytest.mark.asyncio
async def test_label_and_a_page_count_prefix_do_not_nest(browser_session):
    """A page that puts "(N) " in front of its title, as X.com does, keeps one label.

    On 0.5.3 the label was re-applied whenever the title did not START with it,
    the page prefixed "(2) " again, and so on, with no cap: the page's main
    thread never freed up and Runtime.evaluate stopped answering (20 Dec 2026).
    """
    async with await _client() as cdp:
        await _fresh_page(cdp, "Home / X")
        await _eval(cdp, build_overlay_script(name="inst-x", color="#123456", host_id="_cax"))
        assert await _eval(cdp, "document.title") == f"{LABEL}inst-x — Home / X"
        # Like X: whenever the title changes and lacks a count, put one in front.
        await _eval(cdp, """(() => { window.__counts = 0;
            function badge(){ var t = document.title;
              if (!/^\\(\\d+\\) /.test(t)) { window.__counts++; document.title = '(2) ' + t; } }
            new MutationObserver(badge).observe(document.querySelector('title'),
              {childList: true, characterData: true, subtree: true});
            badge(); })()""")
        await asyncio.sleep(0.5)
        assert await _eval(cdp, "document.title") == f"(2) {LABEL}inst-x — Home / X"
        assert await _eval(cdp, "window.__counts") == 1

        # The page navigates within itself; the count stays in front, one label.
        await _eval(cdp, "document.title = 'Notifications / X'")
        await asyncio.sleep(0.5)
        assert await _eval(cdp, "document.title") == f"(2) {LABEL}inst-x — Notifications / X"


@pytest.mark.asyncio
async def test_two_labellers_settle_on_one_label(browser_session):
    async with await _client() as cdp:
        await _fresh_page(cdp, "Hello")
        await _eval(cdp, """(() => { window.__titleChanges = 0;
            new MutationObserver(() => window.__titleChanges++).observe(
              document.querySelector('title'), {childList: true, characterData: true, subtree: true}); })()""")
        for name in ("inst-a", "inst-b"):
            await _eval(cdp, build_overlay_script(name=name, color="#123456", host_id=f"_ca{name[-1]}"))
        await asyncio.sleep(0.5)
        assert await _eval(cdp, "document.title") == f"{LABEL}inst-a — Hello"
        await _eval(cdp, "document.title = 'World'")
        await asyncio.sleep(0.5)
        title = await _eval(cdp, "document.title")
        assert title.count(LABEL) == 1 and title.endswith(" — World")
        assert await _eval(cdp, "window.__titleChanges") <= 4


@pytest.mark.asyncio
async def test_label_gives_up_against_a_page_that_strips_it(browser_session):
    async with await _client() as cdp:
        await _fresh_page(cdp, "Stubborn")
        await _eval(cdp, """(() => { window.__strips = 0;
            new MutationObserver(() => { var t = document.title;
              if (t.indexOf('\\uD83E\\uDD16 ') === 0) { window.__strips++; document.title = t.replace(/^\\uD83E\\uDD16 .*? \\u2014 /, ''); } }
            ).observe(document.querySelector('title'), {childList: true, characterData: true, subtree: true}); })()""")
        await _eval(cdp, build_overlay_script(name="inst-c", color="#123456", host_id="_cac"))
        await asyncio.sleep(1.0)
        first = await _eval(cdp, "window.__strips")
        await asyncio.sleep(1.0)
        assert first <= 25  # the cap is 20 writes a second
        assert await _eval(cdp, "window.__strips") == first  # and then it stopped


@pytest.mark.asyncio
async def test_a_robot_emoji_in_the_page_title_is_not_a_label(browser_session):
    async with await _client() as cdp:
        await _fresh_page(cdp, "Robotics")
        await _eval(cdp, "document.title = 'Robotics Weekly \\uD83E\\uDD16 Workshop'")
        await _eval(cdp, build_overlay_script(name="inst-r", color="#123456", host_id="_car"))
        assert await _eval(cdp, "document.title") == f"{LABEL}inst-r — Robotics Weekly {LABEL}Workshop"


@pytest.mark.asyncio
async def test_a_name_with_spaces_is_labelled_once(browser_session):
    async with await _client() as cdp:
        await _fresh_page(cdp, "Home")
        await _eval(cdp, build_overlay_script(name="Review Session", color="#123456", host_id="_cav"))
        await _eval(cdp, "document.title = '(2) ' + document.title")
        await asyncio.sleep(0.3)
        assert await _eval(cdp, "document.title") == f"(2) {LABEL}Review Session — Home"


@pytest.mark.asyncio
async def test_an_empty_title_is_labelled_once(browser_session):
    """Chrome trims the label's trailing space when the page title is empty."""
    async with await _client() as cdp:
        await _fresh_page(cdp, "")
        await _eval(cdp, build_overlay_script(name="inst-e", color="#123456", host_id="_cae"))
        await _eval(cdp, "document.head.appendChild(document.createElement('meta'))")
        await asyncio.sleep(0.3)
        assert (await _eval(cdp, "document.title")).count(LABEL) == 1


@pytest.mark.asyncio
async def test_label_gives_up_against_a_slow_page_that_never_yields(browser_session):
    """A stripping page slow enough to stay under 20 writes a second, all in
    microtasks: the cap must still stop it, so the event loop turns again."""
    async with await _client() as cdp:
        await _fresh_page(cdp, "Busy title")
        await _eval(cdp, """(() => { window.__strips = 0; window.__timer = null;
            var o = new MutationObserver(() => {
              if (document.title.indexOf('\\uD83E\\uDD16 ') === -1) return;
              if (++window.__strips === 1) { var t0 = performance.now();
                setTimeout(() => { window.__timer = performance.now() - t0; }, 0); }
              var until = performance.now() + 65; while (performance.now() < until) {}
              document.title = 'Busy title';
              if (window.__strips === 60) o.disconnect();
            });
            o.observe(document.querySelector('title'), {childList: true, characterData: true, subtree: true}); })()""")
        await _eval(cdp, build_overlay_script(name="inst-s", color="#123456", host_id="_cas"))
        await asyncio.sleep(0.5)
        for _ in range(50):
            if await _eval(cdp, "window.__timer") is not None:
                break
            await asyncio.sleep(0.1)
        assert await _eval(cdp, "window.__strips") <= 21  # cap 20, not the page's own stop at 60
        assert await _eval(cdp, "window.__timer") < 2000
