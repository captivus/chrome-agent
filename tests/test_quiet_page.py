"""--quiet-page: refusals, launch pass-through, and default instances unchanged.

These need no browser: refusals happen before any connection is made. The
live proof that the supervisor injects nothing is in test_human_live.py.
"""

import asyncio
import os
import json
import sys

import pytest

import chrome_agent.registry as registry
from chrome_agent import cli
from chrome_agent.quiet import QuietPageRefusal, check, refusal


REFUSED = [
    "Runtime.evaluate", "Runtime.enable", "Runtime.callFunctionOn", "Runtime.addBinding",
    "Debugger.enable", "Debugger.pause", "Page.addScriptToEvaluateOnNewDocument",
    "Emulation.setUserAgentOverride", "Emulation.setDeviceMetricsOverride", "DOM.setFileInputFiles",
]
ALLOWED = [
    "Runtime.getIsolateId", "Page.captureScreenshot", "Page.navigate", "Page.getLayoutMetrics",
    "Accessibility.getFullAXTree", "DOM.getBoxModel", "Input.dispatchMouseEvent", "Emulation.setFocusEmulationEnabled",
]


@pytest.mark.parametrize("method", REFUSED)
def test_refused_methods(method):
    assert refusal(method)
    with pytest.raises(QuietPageRefusal, match="--quiet-page"):
        check(method, "inst")


@pytest.mark.parametrize("method", ALLOWED)
def test_allowed_methods(method):
    assert refusal(method) is None
    check(method, "inst")


def _write_registry(path, **entries):
    path.write_text(json.dumps(entries))


@pytest.fixture
def fake_registry(tmp_path, monkeypatch):
    """A registry with one quiet and one default entry (nothing listening)."""
    reg = tmp_path / "registry.json"
    base = {"port": 1, "pid": 999999999, "browser_version": "x", "user_data_dir": str(tmp_path / "p")}
    _write_registry(reg, **{"q-01": {**base, "quiet_page": True}, "d-01": dict(base)})
    monkeypatch.setattr(registry, "REGISTRY_PATH", str(reg))
    return reg


def _main(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["chrome-agent", *argv])
    try:
        cli.main()
        return 0
    except SystemExit as exc:
        return exc.code or 0


@pytest.mark.parametrize("method", REFUSED)
def test_one_shot_refuses_on_quiet_instance(fake_registry, monkeypatch, capsys, method):
    connected = []
    monkeypatch.setattr("chrome_agent.cdp_client.get_ws_url", lambda *a, **k: connected.append(1) or "ws://x")
    assert _main(monkeypatch, "q-01", method, "{}") == 1
    err = capsys.readouterr().err
    assert "q-01 was launched with --quiet-page" in err and method in err
    assert connected == []


def test_one_shot_refuses_tab_numbers_on_quiet_instance(fake_registry, monkeypatch, capsys):
    for flags in (["--target", "2"], ["--target-index", "1"]):
        assert _main(monkeypatch, "q-01", *flags, "Page.getLayoutMetrics") == 1
        assert "cannot be chosen by number" in capsys.readouterr().err


def test_one_shot_default_instance_unchanged(fake_registry, monkeypatch, capsys):
    """A default instance is not refused: it goes on to connect (and fails, nothing listens)."""
    reached = []

    def fake_ws(*a, **k):
        reached.append(1)
        raise ConnectionError("No browser listening")
    monkeypatch.setattr("chrome_agent.cdp_client.get_ws_url", fake_ws)
    assert _main(monkeypatch, "d-01", "Runtime.evaluate", '{"expression":"1"}') == 1
    err = capsys.readouterr().err
    assert "quiet" not in err and "No browser listening" in err
    assert reached == [1]


def test_auto_selected_quiet_instance_is_refused(tmp_path, monkeypatch, capsys):
    from chrome_agent.registry import InstanceInfo
    live = InstanceInfo(name="only-01", port=1, pid=1, browser_version="x", quiet_page=True)
    monkeypatch.setattr("chrome_agent.registry.enumerate_instances", lambda *a, **k: [live])
    assert _main(monkeypatch, "Runtime.evaluate", '{"expression":"1"}') == 1
    assert "only-01 was launched with --quiet-page" in capsys.readouterr().err


def test_launch_passes_quiet_page_through(monkeypatch, capsys):
    seen = {}

    async def fake_launch(**kwargs):
        seen.update(kwargs)
        from chrome_agent.registry import InstanceInfo
        return InstanceInfo(name="n-01", port=9999, pid=1, browser_version="x", display=":99")
    monkeypatch.setattr("chrome_agent.launcher.launch_browser", fake_launch)
    monkeypatch.setattr(cli, "_default_display", lambda: "virtual")
    asyncio.run(cli._run_launch(args=["--quiet-page"]))
    assert seen["quiet_page"] is True and seen["window_border"] is False
    assert json.loads(capsys.readouterr().out)["quiet_page"] is True

    seen.clear()
    asyncio.run(cli._run_launch(args=[]))
    assert seen["quiet_page"] is False and seen["window_border"] is True
    assert "quiet_page" not in json.loads(capsys.readouterr().out)


def test_no_allow_page_script_flag(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        asyncio.run(cli._run_launch(args=["--quiet-page", "--allow-page-script"]))
    assert "unknown launch option: --allow-page-script" in capsys.readouterr().err


def test_launch_record_and_supervisor_for_quiet_page(monkeypatch, tmp_path):
    """launch_browser records quiet_page and starts the supervisor with no border."""
    import chrome_agent.launcher as launcher
    import chrome_agent.supervisor as supervisor

    spawned = {}
    monkeypatch.setattr(supervisor, "spawn_supervisor", lambda **kw: spawned.update(kw))
    monkeypatch.setattr(launcher, "_move_to_launching_desktop", lambda **kw: asyncio.sleep(0))
    reg = str(tmp_path / "registry.json")

    class Status:
        browser_version = "Chrome/1"

    info = asyncio.run(launcher._register_and_hand_over(
        process=type("P", (), {"pid": 4242})(), status=Status(), port=9555, session_dir=str(tmp_path / "s"),
        registry_path=reg, pid_start=None, instance_name="q-02",
        launch_record={"headless": False, "chrome_args": [], "env": {}, "window_border": False, "quiet_page": True},
        owner=None, working_dir=str(tmp_path), env={"DISPLAY": ":77"}, headless=False, pin_to_desktop=False,
        desktop=None, draw_border=False, quiet_page=True,
    ))
    assert spawned["draw_border"] is False
    entry = json.loads(open(reg).read())["q-02"]
    assert entry["quiet_page"] is True and entry["display"] == ":77"
    assert entry["launch"]["quiet_page"] is True
    assert info.quiet_page and info.display == ":77"


def test_restore_keeps_quiet_page(monkeypatch):
    """restore_version passes the recorded quiet_page back to launch_browser."""
    import inspect

    import chrome_agent.snapshot as snapshot
    source = inspect.getsource(snapshot.restore_version)
    assert 'quiet_page=bool(launch.get("quiet_page"))' in source


def test_save_of_quiet_instance_touches_no_page(monkeypatch):
    """_capture_live(quiet=True) neither evaluates in pages nor loads the tab-order extension."""
    import chrome_agent.snapshot as snapshot

    sent = []

    class FakeCDP:
        def __init__(self, ws_url):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def send(self, method, params=None, session_id=None):
            sent.append(method)
            if method == "Target.getTargets":
                return {"targetInfos": [
                    {"type": "page", "targetId": "A", "url": "https://a.test/", "title": "a"},
                    {"type": "page", "targetId": "B", "url": "https://b.test/", "title": "b"},
                ]}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 1, "bounds": {}}
            if method == "Storage.getCookies":
                return {"cookies": []}
            raise AssertionError(f"unexpected {method}")

    monkeypatch.setattr("chrome_agent.cdp_client.CDPClient", FakeCDP)
    monkeypatch.setattr("chrome_agent.cdp_client.get_ws_url", lambda **k: "ws://x")
    live = asyncio.run(snapshot._capture_live(1, "q", quiet=True))
    assert not any(m.startswith(("Runtime.", "Extensions.", "Target.attachToTarget")) for m in sent)
    tabs = live["windows"][0]["tabs"]
    assert [t["active"] for t in tabs] == [True, False]


def test_status_text_marks_quiet_page():
    from chrome_agent.instance_status import InstanceStatus, PageTarget, format_status_text
    status = InstanceStatus(name="q-01", port=1, alive=True, quiet_page=True, targets=[
        PageTarget(target_id="A" * 32, short_id="AAAAAAAA", index=1, url="u", title="t"),
        PageTarget(target_id="B" * 32, short_id="BBBBBBBB", index=2, url="u", title="t"),
    ])
    text = format_status_text([status])
    assert "quiet-page" in text and "--target-id" in text


# -- javascript: URLs run script in the page -------------------------------------------

JS_URLS = [
    "javascript:alert(1)", "JavaScript:void(0)", "  javascript:1", "\x01\x1fjavascript:1",
    "java\tscript:1", "jav\nascript:1", "java\r\nscript:1", "JAVASCRIPT:1 ",
]
OK_URLS = ["https://example.test/", "about:blank", "data:text/html,hi", "file:///tmp/x.html",
           "blob:https://example.test/1234", "https://example.test/?q=javascript:1", "/relative"]


@pytest.mark.parametrize("url", JS_URLS)
@pytest.mark.parametrize("method", ["Page.navigate", "Target.createTarget"])
def test_javascript_urls_are_refused(method, url):
    assert refusal(method, {"url": url})
    with pytest.raises(QuietPageRefusal, match="javascript:"):
        check(method, "inst", {"url": url})


@pytest.mark.parametrize("url", OK_URLS)
def test_other_urls_are_allowed(url):
    assert refusal("Page.navigate", {"url": url}) is None
    assert refusal("Target.createTarget", {"url": url}) is None


def test_one_shot_refuses_javascript_navigation(fake_registry, monkeypatch, capsys):
    connected = []
    monkeypatch.setattr("chrome_agent.cdp_client.get_ws_url", lambda *a, **k: connected.append(1) or "ws://x")
    assert _main(monkeypatch, "q-01", "Page.navigate", '{"url":" JavaScript:document.title=1"}') == 1
    assert "javascript:" in capsys.readouterr().err and connected == []


def test_human_session_send_and_navigate_refuse_javascript():
    from chrome_agent.human.session import HumanSession
    from chrome_agent.registry import InstanceInfo

    h = HumanSession("q-01")
    h.info = InstanceInfo(name="q-01", port=1, pid=1, browser_version="x", quiet_page=True)

    async def no_send(*a, **k):
        raise AssertionError("sent to the browser")
    h._send = no_send
    for coro in (h.send("Page.navigate", {"url": "javascript:1"}),
                 h.send("Target.createTarget", {"url": "java\tscript:1"}),
                 h.navigate_typed("JAVASCRIPT:alert(1)")):
        with pytest.raises(QuietPageRefusal):
            asyncio.run(coro)


# -- an instance named "human" keeps working ------------------------------------------

@pytest.fixture
def routes(tmp_path, monkeypatch):
    """A registry with an instance named "human"; records where main() routes."""
    reg = tmp_path / "registry.json"
    base = {"port": 1, "pid": 999999999, "browser_version": "x", "user_data_dir": str(tmp_path / "p")}
    _write_registry(reg, human=dict(base), **{"site-01": dict(base)})
    monkeypatch.setattr(registry, "REGISTRY_PATH", str(reg))
    seen = []

    async def one_shot(**kw):
        seen.append(("one-shot", kw["instance_name"], kw["method"]))
    monkeypatch.setattr(cli, "_run_cdp_one_shot", one_shot)
    monkeypatch.setattr("chrome_agent.human.cli.run_human",
                        lambda args, target_spec, target_by: seen.append(("human", *args)))
    return seen


def test_instance_named_human_takes_a_one_shot(routes, monkeypatch):
    assert _main(monkeypatch, "human", "Page.getLayoutMetrics") == 0
    assert _main(monkeypatch, "human", "Runtime.evaluate", '{"expression":"1"}') == 0
    assert routes == [("one-shot", "human", "Page.getLayoutMetrics"), ("one-shot", "human", "Runtime.evaluate")]


def test_human_subcommand_still_routes(routes, monkeypatch):
    assert _main(monkeypatch, "human", "site-01", "move", "10", "10") == 0
    assert _main(monkeypatch, "human", "human", "click", "1", "2") == 0
    assert routes == [("human", "site-01", "move", "10", "10"), ("human", "human", "click", "1", "2")]


def test_without_an_instance_named_human_it_is_the_subcommand(fake_registry, monkeypatch):
    seen = []
    monkeypatch.setattr("chrome_agent.human.cli.run_human",
                        lambda args, target_spec, target_by: seen.append(args))
    assert _main(monkeypatch, "human", "q-01", "key", "Enter") == 0
    assert seen == [["q-01", "key", "Enter"]]


# -- methods that change the document, styles, storage or what the page reads -----------

MUTATORS = [
    "DOM.setAttributeValue", "DOM.setAttributesAsText", "DOM.removeAttribute", "DOM.removeNode",
    "DOM.moveTo", "DOM.copyTo", "DOM.setNodeName", "DOM.setNodeValue", "DOM.setOuterHTML",
    "DOM.undo", "DOM.redo", "DOM.markUndoableState", "DOM.focus", "DOM.scrollIntoViewIfNeeded",
    "DOM.forceShowPopover", "DOM.setInspectedNode", "DOM.insertBefore", "DOM.someFutureMutator",
    "Page.setDocumentContent", "Page.setBypassCSP", "Page.setFontFamilies", "Page.setFontSizes",
    "Page.setGeolocationOverride", "Page.setDeviceMetricsOverride", "Page.setTouchEmulationEnabled",
    "Page.setWebLifecycleState", "Page.createIsolatedWorld", "Page.addScriptToEvaluateOnLoad",
    "CSS.setStyleTexts", "CSS.setStyleSheetText", "CSS.setRuleSelector", "CSS.setMediaText",
    "CSS.setKeyframeKey", "CSS.setEffectivePropertyValueForNode", "CSS.addRule", "CSS.createStyleSheet",
    "CSS.forcePseudoState", "CSS.forceStartingStyle", "CSS.setLocalFontsEnabled",
    "DOMStorage.setDOMStorageItem", "DOMStorage.removeDOMStorageItem", "DOMStorage.clear",
    "IndexedDB.deleteDatabase", "IndexedDB.clearObjectStore", "IndexedDB.deleteObjectStoreEntries",
    "CacheStorage.deleteCache", "CacheStorage.deleteEntry",
    "Storage.clearDataForOrigin", "Storage.clearDataForStorageKey", "Storage.clearCookies",
    "Storage.setCookies", "Storage.overrideQuotaForOrigin", "Storage.setSharedStorageEntry",
    "Storage.deleteSharedStorageEntry", "Storage.clearSharedStorageEntries", "Storage.deleteStorageBucket",
    "Storage.clearTrustTokens",
    "Emulation.setGeolocationOverride", "Emulation.setTimezoneOverride", "Emulation.setLocaleOverride",
    "Emulation.setCPUThrottlingRate", "Emulation.setTouchEmulationEnabled", "Emulation.setEmitTouchEventsForMouse",
    "Emulation.setEmulatedMedia", "Emulation.setDevicePostureOverride", "Emulation.setNavigatorOverrides",
    "Emulation.setHardwareConcurrencyOverride", "Emulation.setScriptExecutionDisabled",
    "Emulation.setVirtualTimePolicy", "Emulation.setIdleOverride", "Emulation.setSensorOverrideReadings",
    "Emulation.setAutomationOverride", "Emulation.setDocumentCookieDisabled",
    "Network.setUserAgentOverride", "Network.setExtraHTTPHeaders", "Network.setCookie", "Network.setCookies",
    "Network.deleteCookies", "Network.clearBrowserCookies", "Network.clearBrowserCache",
    "Network.emulateNetworkConditions", "Network.setBlockedURLs", "Network.setRequestInterception",
    "Network.setCacheDisabled", "Network.replayXHR", "Network.overrideNetworkState",
    "Fetch.enable", "Fetch.fulfillRequest", "Fetch.continueRequest", "Fetch.failRequest", "Fetch.disable",
    "DeviceOrientation.setDeviceOrientationOverride",
    "Animation.setPaused", "Animation.setPlaybackRate", "Animation.seekAnimations", "Animation.setTiming",
    "ServiceWorker.deliverPushMessage", "ServiceWorker.unregister",
    "Browser.setPermission", "Browser.grantPermissions", "Browser.resetPermissions",
]
READERS = [
    "DOM.enable", "DOM.getDocument", "DOM.getFlattenedDocument", "DOM.describeNode", "DOM.getBoxModel",
    "DOM.getContentQuads", "DOM.querySelector", "DOM.querySelectorAll", "DOM.getOuterHTML", "DOM.getAttributes",
    "DOM.getNodeForLocation", "DOM.requestChildNodes", "DOM.resolveNode", "DOM.pushNodesByBackendIdsToFrontend",
    "DOM.performSearch", "DOM.getSearchResults",
    "CSS.enable", "CSS.getComputedStyleForNode", "CSS.getMatchedStylesForNode", "CSS.getStyleSheetText",
    "DOMStorage.getDOMStorageItems", "IndexedDB.requestDatabaseNames", "IndexedDB.requestData",
    "CacheStorage.requestCacheNames", "Storage.getCookies", "Storage.getUsageAndQuota",
    "Emulation.setFocusEmulationEnabled", "Emulation.canEmulate", "Emulation.clearDeviceMetricsOverride",
    "Network.enable", "Network.getResponseBody", "Network.getCookies",
    "Page.enable", "Page.navigate", "Page.reload", "Page.captureScreenshot", "Page.getLayoutMetrics",
    "Page.getFrameTree", "Page.bringToFront", "Page.setInterceptFileChooserDialog", "Page.handleJavaScriptDialog",
    "Accessibility.getFullAXTree", "Accessibility.queryAXTree", "Accessibility.someFutureReader",
    "Target.getTargetInfo", "Input.dispatchMouseEvent", "Input.dispatchKeyEvent", "Input.insertText",
    "Overlay.highlightNode", "DOMSnapshot.captureSnapshot", "Browser.getVersion", "Animation.getCurrentTime",
]


@pytest.mark.parametrize("method", MUTATORS)
def test_mutators_are_refused(method):
    assert refusal(method, {}), method


@pytest.mark.parametrize("method", READERS)
def test_readers_are_allowed(method):
    assert refusal(method, {}) is None, method


def test_one_shot_refuses_a_mutator_but_default_instance_is_unaffected(fake_registry, monkeypatch, capsys):
    reached = []

    def fake_ws(*a, **k):
        reached.append(1)
        raise ConnectionError("No browser listening")
    monkeypatch.setattr("chrome_agent.cdp_client.get_ws_url", fake_ws)
    assert _main(monkeypatch, "q-01", "DOM.setOuterHTML", '{"nodeId":1,"outerHTML":"<b>x</b>"}') == 1
    assert "--quiet-page" in capsys.readouterr().err and reached == []
    assert _main(monkeypatch, "d-01", "DOM.setOuterHTML", '{"nodeId":1,"outerHTML":"<b>x</b>"}') == 1
    err = capsys.readouterr().err
    assert "quiet" not in err and "No browser listening" in err and reached == [1]


def test_attach_refuses_fetch_on_quiet():
    with pytest.raises(QuietPageRefusal):
        check("Fetch.enable", "q-01")
    check("Network.enable", "q-01")


# -- the paste lock ---------------------------------------------------------------------

def test_cancelled_paste_does_not_keep_the_clipboard_lock(tmp_path, monkeypatch):
    """A paste cancelled while waiting for the display's clipboard lock leaves it free."""
    import chrome_agent.human.session as session_mod
    from chrome_agent.human.session import HumanSession
    from chrome_agent.registry import InstanceInfo

    monkeypatch.setattr(session_mod, "PASTE_LOCK_DIR", str(tmp_path))
    pasted = []

    async def holding(self, text, env):
        pasted.append(text)
    monkeypatch.setattr(HumanSession, "_paste_holding_clipboard", holding)
    h = HumanSession("d-01")
    h.info = InstanceInfo(name="d-01", port=1, pid=1, browser_version="x", display=":lock-test")

    def open_fds():
        return len(os.listdir("/proc/self/fd"))

    async def scenario():
        other = session_mod._lock_display_clipboard(":lock-test")  # someone else is pasting
        try:
            before = open_fds()
            waiting = asyncio.create_task(h.paste("cancelled"))
            await asyncio.sleep(0.3)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            await asyncio.sleep(0.1)
            assert open_fds() == before  # the waiting paste's file handle is closed
        finally:
            os.close(other)  # the other paste finishes
        await asyncio.wait_for(h.paste("later"), timeout=2.0)

    asyncio.run(scenario())
    assert pasted == ["later"]


# -- round 2: parameters that inject, more domains, observation-only methods -------------

PARAM_REFUSED = [
    ("Page.reload", {"scriptToEvaluateOnLoad": "document.title='x'"}),
    ("Page.navigate", {"url": "https://example.test/", "referrer": "https://elsewhere.test/"}),
    ("Page.captureScreenshot", {"captureBeyondViewport": True}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}),
    ("Target.autoAttachRelated", {"targetId": "X", "waitForDebuggerOnStart": True}),
]
PARAM_ALLOWED = [
    ("Page.reload", {}), ("Page.reload", {"ignoreCache": True}), ("Page.reload", {"scriptToEvaluateOnLoad": ""}),
    ("Page.navigate", {"url": "https://example.test/", "transitionType": "typed"}),
    ("Page.navigate", {"url": "https://example.test/", "referrer": ""}),
    ("Page.captureScreenshot", {"format": "png"}), ("Page.captureScreenshot", {"captureBeyondViewport": False}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}),
]


@pytest.mark.parametrize("method,params", PARAM_REFUSED)
def test_parameters_that_inject_are_refused(method, params):
    assert refusal(method, params), (method, params)


@pytest.mark.parametrize("method,params", PARAM_ALLOWED)
def test_plain_parameters_are_allowed(method, params):
    assert refusal(method, params) is None, (method, params)


def test_one_shot_refuses_reload_with_script(fake_registry, monkeypatch, capsys):
    assert _main(monkeypatch, "q-01", "Page.reload", '{"scriptToEvaluateOnLoad":"alert(1)"}') == 1
    assert "--quiet-page" in capsys.readouterr().err


def test_human_send_refuses_reload_with_script():
    from chrome_agent.human.session import HumanSession
    from chrome_agent.registry import InstanceInfo

    h = HumanSession("q-01")
    h.info = InstanceInfo(name="q-01", port=1, pid=1, browser_version="x", quiet_page=True)

    async def no_send(*a, **k):
        raise AssertionError("sent to the browser")
    h._send = no_send
    with pytest.raises(QuietPageRefusal):
        asyncio.run(h.send("Page.reload", {"scriptToEvaluateOnLoad": "1"}))


MORE_REFUSED = [
    "Autofill.trigger", "Autofill.setAddresses", "Autofill.enable",
    "BluetoothEmulation.enable", "BluetoothEmulation.simulateAdvertisement",
    "Console.enable", "DOMDebugger.setDOMBreakpoint", "DOMDebugger.setEventListenerBreakpoint",
    "EventBreakpoints.setInstrumentationBreakpoint", "Extensions.loadUnpacked", "Extensions.setStorageItems",
    "FedCm.resetCooldown", "HeapProfiler.collectGarbage", "HeapProfiler.takeHeapSnapshot", "HeapProfiler.enable",
    "Profiler.start", "Profiler.startPreciseCoverage", "Memory.forciblyPurgeJavaScriptMemory",
    "Memory.prepareForLeakDetection", "Memory.simulatePressureNotification", "Memory.getDOMCountersForLeakDetection",
    "Security.setIgnoreCertificateErrors", "Security.handleCertificateError", "Security.setOverrideCertificateErrors",
    "SmartCardEmulation.enable", "WebAuthn.addVirtualAuthenticator", "WebAuthn.enable",
    "HeadlessExperimental.beginFrame", "Target.exposeDevToolsProtocol", "Target.sendMessageToTarget",
    "Browser.addPrivacySandboxEnrollmentOverride", "Browser.addPrivacySandboxCoordinatorKeyConfig",
]
MORE_ALLOWED = [
    "Network.enableReportingApi", "Network.setAttachDebugStack", "Network.enableDeviceBoundSessions",
    "Network.loadNetworkResource", "Network.clearAcceptedEncodingsOverride",
    "Storage.trackCacheStorageForOrigin", "Storage.trackCacheStorageForStorageKey",
    "Storage.untrackCacheStorageForOrigin", "Storage.trackIndexedDBForOrigin", "Storage.untrackIndexedDBForStorageKey",
    "Storage.setInterestGroupTracking", "Storage.setInterestGroupAuctionTracking", "Storage.setSharedStorageTracking",
    "Storage.setStorageBucketTracking", "Storage.setAttributionReportingTracking",
    "DOMDebugger.getEventListeners", "FedCm.enable", "FedCm.selectAccount", "FedCm.clickDialogButton",
    "Memory.getDOMCounters", "Memory.getSamplingProfile", "Security.enable", "Target.attachToTarget",
    "Target.getTargets", "Target.createTarget", "Browser.setWindowBounds", "Tracing.start", "Log.enable",
    "Audits.checkContrast", "Performance.getMetrics", "LayerTree.enable", "SystemInfo.getInfo",
    "DeviceAccess.selectPrompt", "Input.synthesizeScrollGesture", "IO.read",
]
NOT_OBSERVATION = [
    "Storage.setAttributionReportingLocalTestingMode", "Storage.sendPendingAttributionReports",
    "Storage.runBounceTrackingMitigations", "Storage.setProtectedAudienceKAnonymity", "Network.setCookieControls",
]


@pytest.mark.parametrize("method", MORE_REFUSED + NOT_OBSERVATION)
def test_more_mutators_are_refused(method):
    assert refusal(method, {}), method


@pytest.mark.parametrize("method", MORE_ALLOWED)
def test_observation_only_methods_are_allowed(method):
    assert refusal(method, {}) is None, method


# -- the clipboard lock is per X server, however the display is written -------------------

def test_clipboard_lock_name_normalises_the_display():
    import socket

    from chrome_agent.human.session import clipboard_lock_name
    same = [":95", ":95.0", ":95.1", "unix:95", "localhost:95", "127.0.0.1:95", f"{socket.gethostname()}:95.0"]
    assert len({clipboard_lock_name(d) for d in same}) == 1
    assert clipboard_lock_name(":95") != clipboard_lock_name(":96")
    assert clipboard_lock_name("otherhost:95") != clipboard_lock_name(":95")


def test_clipboard_lock_is_shared_by_display_spellings(tmp_path, monkeypatch):
    import fcntl

    import chrome_agent.human.session as session_mod
    monkeypatch.setattr(session_mod, "PASTE_LOCK_DIR", str(tmp_path))
    held = session_mod._lock_display_clipboard(":95")
    try:
        fd = session_mod._clipboard_lock_fd(":95.0")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    finally:
        os.close(held)


# -- routing: `human` the instance vs `human` the subcommand, more cases -----------------

@pytest.fixture
def routes2(tmp_path, monkeypatch):
    reg = tmp_path / "registry.json"
    base = {"port": 1, "pid": 999999999, "browser_version": "x", "user_data_dir": str(tmp_path / "p")}
    _write_registry(reg, human=dict(base), **{"Page.demo-01": dict(base), "Page.demo": dict(base)})
    monkeypatch.setattr(registry, "REGISTRY_PATH", str(reg))
    seen = []

    async def one_shot(**kw):
        seen.append(("one-shot", kw["instance_name"], kw["method"]))
    monkeypatch.setattr(cli, "_run_cdp_one_shot", one_shot)
    monkeypatch.setattr("chrome_agent.human.cli.run_human",
                        lambda args, target_spec, target_by: seen.append(("human", *args)))
    return seen


def test_human_subcommand_on_an_instance_with_a_dotted_name(routes2, monkeypatch):
    assert _main(monkeypatch, "human", "Page.demo-01", "viewport") == 0
    assert _main(monkeypatch, "human", "Page.demo", "viewport") == 0  # method-shaped, but an instance
    assert _main(monkeypatch, "human", "Page.getLayoutMetrics") == 0
    assert routes2 == [("human", "Page.demo-01", "viewport"), ("human", "Page.demo", "viewport"),
                       ("one-shot", "human", "Page.getLayoutMetrics")]
