"""What chrome-agent refuses to do to a ``--quiet-page`` browser.

A quiet-page instance is driven the way a person drives a browser: real input
through CDP's Input domain, and reading only what the browser itself knows
(screenshots, the accessibility tree, layout). Anything a page can notice --
script run in it, a debugger, an injected script, a changed document, style
or storage, a changed identity or environment, intercepted requests, the
tab-order helper extension -- is refused here, for every channel that sends
commands on the user's behalf (one-shots, ``HumanSession.send``).

There is no override flag. Quiet is quiet.
"""

ALLOWED_RUNTIME = frozenset({"Runtime.getIsolateId"})

# Specific reasons for some refusals (the rest get their domain's reason).
REFUSED_METHODS = {
    "Page.addScriptToEvaluateOnNewDocument": "it injects a script into every new document",
    "Emulation.setUserAgentOverride": "it changes the browser's identity on a signed-in session",
    "Emulation.setDeviceMetricsOverride": "it changes the browser's identity on a signed-in session",
    "Network.setUserAgentOverride": "it changes the browser's identity on a signed-in session",
    "DOM.setFileInputFiles": "files are given to a page only through a real file chooser "
                             "(chrome-agent human <instance> choose-file)",
    "Browser.setPermission": "it changes the permissions the page reads",
    "Browser.grantPermissions": "it changes the permissions the page reads",
    "Browser.resetPermissions": "it changes the permissions the page reads",
}

# Domains whose commands can change the page's document, styles, storage, or
# what it reads (identity, place, time, network). In these, ONLY the listed
# read-only commands are allowed: anything else -- including a command a
# later Chrome adds -- is refused by default. Domains not listed here (Input,
# Accessibility, Target, DOMSnapshot, Overlay, Browser, ...) are allowed,
# apart from REFUSED_METHODS and the Runtime/Debugger rules.
GUARDED = {
    "DOM": ("it changes the page's document", {
        "enable", "disable", "getDocument", "getFlattenedDocument", "getNodesForSubtreeByStyle",
        "getNodeForLocation", "getOuterHTML", "getAttributes", "getBoxModel", "getContentQuads",
        "getRelayoutBoundary", "getTopLayerElements", "getElementByRelation", "getNodeStackTraces",
        "getFileInfo", "getDetachedDomNodes", "getFrameOwner", "getContainerForNode",
        "getQueryingDescendantsForContainer", "getAnchorElement", "describeNode", "querySelector",
        "querySelectorAll", "requestNode", "requestChildNodes", "resolveNode", "pushNodeByPathToFrontend",
        "pushNodesByBackendIdsToFrontend", "performSearch", "getSearchResults", "discardSearchResults",
        "collectClassNamesFromSubtree", "highlightNode", "highlightRect", "hideHighlight",
    }),
    "CSS": ("it changes the page's styles", {
        "enable", "disable", "collectClassNames", "getBackgroundColors", "getComputedStyleForNode",
        "resolveValues", "getLonghandProperties", "getInlineStylesForNode", "getAnimatedStylesForNode",
        "getMatchedStylesForNode", "getEnvironmentVariables", "getMediaQueries", "getPlatformFontsForNode",
        "getStyleSheetText", "getLayersForNode", "getLocationForSelector", "trackComputedStyleUpdatesForNode",
        "trackComputedStyleUpdates", "takeComputedStyleUpdates", "startRuleUsageTracking",
        "stopRuleUsageTracking", "takeCoverageDelta",
    }),
    "DOMStorage": ("it changes the page's storage", {"enable", "disable", "getDOMStorageItems"}),
    "IndexedDB": ("it changes the page's storage", {
        "enable", "disable", "requestData", "getMetadata", "requestDatabase", "requestDatabaseNames",
    }),
    "CacheStorage": ("it changes the page's storage", {
        "requestCacheNames", "requestCachedResponse", "requestEntries",
    }),
    "Storage": ("it changes the page's storage or cookies", {
        "getStorageKeyForFrame", "getStorageKey", "getCookies", "getUsageAndQuota", "getTrustTokens",
        "getInterestGroupDetails", "getSharedStorageMetadata", "getSharedStorageEntries",
        "getRelatedWebsiteSets", "getAffectedUrlsForThirdPartyCookieMetadata",
    }),
    "Emulation": ("it changes what the page reads about the device, place or time", {
        "canEmulate", "getOverriddenSensorInformation", "getScreenInfos",
        # A person's window has focus; on a virtual display it is emulated.
        "setFocusEmulationEnabled",
        # Clearing an override puts back what the page would read anyway.
        "clearDeviceMetricsOverride", "clearGeolocationOverride", "clearDevicePostureOverride",
        "clearDisplayFeaturesOverride", "clearIdleOverride",
    }),
    "Network": ("it changes the requests the page makes or what it receives", {
        "enable", "disable", "getCookies", "getAllCookies", "getCertificate", "getResponseBody",
        "getRequestPostData", "searchInResponseBody", "canClearBrowserCache", "canClearBrowserCookies",
        "canEmulateNetworkConditions", "getSecurityIsolationStatus", "streamResourceContent",
        "configureDurableMessages", "fetchSchemefulSite",
    }),
    # Request interception changes what the page receives: nothing allowed.
    "Fetch": ("request interception changes what the page receives", set()),
    "DeviceOrientation": ("it changes what the page reads about the device", {"clearDeviceOrientationOverride"}),
    "Animation": ("it changes the page's animations", {
        "enable", "disable", "getCurrentTime", "getPlaybackRate", "resolveAnimation", "releaseAnimations",
    }),
    "ServiceWorker": ("it acts on the site's service workers", {"enable", "disable"}),
    "Page": ("it changes the page's document or what it reads", {
        "enable", "disable", "bringToFront", "captureScreenshot", "captureSnapshot", "printToPDF",
        "getFrameTree", "getLayoutMetrics", "getNavigationHistory", "getResourceContent", "getResourceTree",
        "getAppManifest", "getInstallabilityErrors", "getManifestIcons", "getAppId", "getAdScriptAncestry",
        "getPermissionsPolicyState", "getOriginTrials", "getAnnotatedPageContent", "searchInResource",
        # What a person does with the browser's own controls.
        "navigate", "navigateToHistoryEntry", "reload", "stopLoading", "close", "handleJavaScriptDialog",
        "setInterceptFileChooserDialog", "setDownloadBehavior", "setLifecycleEventsEnabled",
        "startScreencast", "stopScreencast", "screencastFrameAck",
        "clearDeviceMetricsOverride", "clearDeviceOrientationOverride", "clearGeolocationOverride",
    }),
}


# Commands that take a URL to load. A javascript: URL runs script in the
# page (Page.navigate) or in a new one opened from it (Target.createTarget).
# data: and blob: are allowed: each loads a new document in its own origin
# and runs no script in the page being driven (and a blob: URL can only come
# from script the page itself ran). Page.navigateToHistoryEntry takes an
# entry id, and a javascript: URL never becomes a history entry.
URL_METHODS = ("Page.navigate", "Target.createTarget")


def url_scheme(url: str) -> str:
    """The scheme of ``url`` as a browser parses it (lower case; "" for none).

    Per the URL standard: leading and trailing C0 controls and spaces are
    stripped, and every tab and newline is removed anywhere, so
    "  java\tscript:" is a javascript: URL.
    """
    url = url.strip("".join(chr(c) for c in range(0x21)))
    url = url.replace("\t", "").replace("\n", "").replace("\r", "")
    scheme, sep, _ = url.partition(":")
    if not sep or not scheme or not scheme[0].isascii() or not scheme[0].isalpha():
        return ""
    if not all(c.isascii() and (c.isalnum() or c in "+-.") for c in scheme):
        return ""
    return scheme.lower()


class QuietPageRefusal(Exception):
    """A command that a quiet-page instance does not allow."""


def refusal(method: str, params: dict | None = None) -> str | None:
    """Why ``method`` (with ``params``) is refused on a quiet-page instance, or None when allowed."""
    if method in URL_METHODS and isinstance((params or {}).get("url"), str) \
            and url_scheme(params["url"]) == "javascript":
        return "a javascript: URL runs script in the page"
    if method.startswith("Runtime.") and method not in ALLOWED_RUNTIME:
        return "Runtime runs or watches script in the page, which the page can detect"
    if method.startswith("Debugger."):
        return "a debugger attached to the page is detectable"
    if method in REFUSED_METHODS:
        return REFUSED_METHODS[method]
    domain, _, name = method.partition(".")
    if domain in GUARDED:
        reason, allowed = GUARDED[domain]
        if name not in allowed:
            return f"{reason} (in {domain} only read-only commands are allowed)"
    return None


def check(method: str, instance: str, params: dict | None = None) -> None:
    """Raise QuietPageRefusal when ``method`` is not allowed on a quiet-page instance."""
    reason = refusal(method, params)
    if reason:
        raise QuietPageRefusal(
            f"{instance} was launched with --quiet-page, so {method} is refused: {reason}. "
            f"Use real input (chrome-agent human {instance} ...) and read the page from a "
            f"screenshot or the accessibility tree."
        )


def tab_number_refusal(instance: str) -> str:
    return (
        f"{instance} was launched with --quiet-page, so tabs cannot be chosen by number: "
        f"numbering them loads a helper extension into the browser. Use --target-id ID "
        f"or --url SUBSTRING (see chrome-agent status {instance})."
    )
