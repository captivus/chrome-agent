"""What chrome-agent refuses to do to a ``--quiet-page`` browser.

A quiet-page instance is driven the way a person drives a browser: real input
through CDP's Input domain, and reading only what the browser itself knows
(screenshots, the accessibility tree, layout). Anything a page can notice --
script run in it, a debugger, an injected script, a changed identity, the
tab-order helper extension -- is refused here, for every channel that sends
commands on the user's behalf (one-shots, ``HumanSession.send``).

There is no override flag. Quiet is quiet.
"""

ALLOWED_RUNTIME = frozenset({"Runtime.getIsolateId"})

REFUSED_METHODS = {
    "Page.addScriptToEvaluateOnNewDocument": "it injects a script into every new document",
    "Emulation.setUserAgentOverride": "it changes the browser's identity on a signed-in session",
    "Emulation.setDeviceMetricsOverride": "it changes the browser's identity on a signed-in session",
    "DOM.setFileInputFiles": "files are given to a page only through a real file chooser "
                             "(chrome-agent human <instance> choose-file)",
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
    return REFUSED_METHODS.get(method)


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
