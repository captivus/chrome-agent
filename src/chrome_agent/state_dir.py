"""Where chrome-agent keeps its state, one folder per account.

The state (registry, locks, session profiles) was always ``/tmp/chrome-agent``.
The first account to use that folder owns it, and no other account can write
there, so a second account on the machine could not launch a browser at all.
Now an account keeps using ``/tmp/chrome-agent`` when it is its own (or nobody
has it yet), and otherwise gets ``~/.local/state/chrome-agent``, private to it
(in its home, because anyone could create a guessable name in ``/tmp`` first).
``CHROME_AGENT_DIR`` overrides both. On Windows it is always the folder in the home:
``/tmp`` means another folder on every drive there, and the system's temporary
folder is another one for a program that sets ``TMP`` for its commands.

An account can also have browser ports of its own: ``~/.config/chrome-agent/ports``
with one line such as ``9500-9599``. A file, because a login, cron and a service
all find it, where an environment variable would have to be set in each.
"""

import os
import stat


def _mine(path: str) -> bool:
    """A real directory (not a link) that belongs to this account."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def account_dir(shared: str, env: str) -> str:
    """This account's folder for state that is kept at ``shared`` by default.

    An own folder that already exists wins over ``shared``: if the other
    account's folder goes away while a browser is registered here, the answer
    must not change under that browser. Never raises: a folder that cannot be
    made fails where it is first written.
    """
    chosen = os.environ.get(env)
    if chosen:
        return os.path.abspath(chosen)   # no trailing slash: callers compare with it as a prefix
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    own = os.path.join(base, os.path.basename(shared))
    if not hasattr(os, "getuid"):  # Windows
        return own
    if _mine(own):
        return own
    try:
        os.mkdir(shared)   # taken now: of two accounts starting at once only one gets it
    except OSError:
        pass
    if _mine(shared) or any(c.isspace() for c in own):
        return shared      # profiles are read back from command lines, so no path may hold a space
    try:
        os.makedirs(base, exist_ok=True)
        os.mkdir(own, 0o700)
    except OSError:
        pass
    return own


STATE_DIR = account_dir("/tmp/chrome-agent", "CHROME_AGENT_DIR")


def port_range() -> tuple[int, int] | None:
    """First and last port for this account's browsers, or None when none is set.

    A setting that cannot be read raises: falling back to the usual ports could
    put a browser where only another account may connect.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "chrome-agent", "ports")
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Cannot read this account's browser ports: {exc}") from exc
    first, _, last = text.strip().partition("-")
    try:
        ports = int(first), int(last)
    except ValueError:
        ports = 0, 0
    if not 1024 <= ports[0] <= ports[1] <= 65535:
        raise RuntimeError(f"{path} must hold one range of ports such as 9500-9599, not {text.strip()[:60]!r}")
    return ports


def port_is_ours(port: int) -> bool:
    """Whether this account may use ``port`` for a browser: always, when it has no range."""
    ports = port_range()
    return ports is None or ports[0] <= port <= ports[1]
