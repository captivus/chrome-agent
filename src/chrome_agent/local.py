"""How chrome-agent reaches a Chrome on this computer.

By number, not as ``localhost``. Chrome listens on 127.0.0.1 only, and Windows
tries ``localhost`` as [::1] first and takes about two seconds to give that up.
Each command makes two connections, so it took over four seconds there.

And without a proxy: a system that skips its proxy for ``localhost`` need not
skip it for 127.0.0.1.
"""

import urllib.parse
import urllib.request

LOCAL_HOST = "127.0.0.1"

_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_local(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in (LOCAL_HOST, "localhost", "::1")


def open_url(url: str, *, timeout: float):
    """Like urllib.request.urlopen, but straight to an address on this computer."""
    return (_direct.open if is_local(url) else urllib.request.urlopen)(url, timeout=timeout)
