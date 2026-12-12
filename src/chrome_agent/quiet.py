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


class QuietPageRefusal(Exception):
    """A command that a quiet-page instance does not allow."""


def refusal(method: str) -> str | None:
    """Why ``method`` is refused on a quiet-page instance, or None when allowed."""
    if method.startswith("Runtime.") and method not in ALLOWED_RUNTIME:
        return "Runtime runs or watches script in the page, which the page can detect"
    if method.startswith("Debugger."):
        return "a debugger attached to the page is detectable"
    return REFUSED_METHODS.get(method)


def check(method: str, instance: str) -> None:
    """Raise QuietPageRefusal when ``method`` is not allowed on a quiet-page instance."""
    reason = refusal(method)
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
