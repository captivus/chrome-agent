"""What a launch in progress has taken: its port, its name, its profile.

A browser is not in the registry until its Chrome is up, which can take a
while. Until then its launch holds a claim on its port and on its name: an
flock on a small file in the session root, so a claim ends with its process
however that ends, and two launches cannot take the same one even without the
launch lock. The port's file also names the profile directory, so that another
launch's sweep leaves it alone.

The files are never deleted (deleting a lock file races with whoever is
opening it). Where flock does not exist or the root is unwritable, taking a
claim succeeds without one, as launching always has there.
"""

import hashlib
import os
import time

try:
    import fcntl
except ImportError:  # not POSIX
    fcntl = None

ROOT = "/tmp/chrome-agent"
_PORT_PREFIX = "claim-port-"
# Longer than any launch takes (15 s with Vulkan, the probe, 30 s without).
SPARE = 180.0


class Taken(Exception):
    """Another launch in progress holds it."""


def _take(filename: str, content: str = "") -> int | None:
    if fcntl is None:
        return None
    try:
        os.makedirs(ROOT, exist_ok=True)
        fd = os.open(os.path.join(ROOT, filename), os.O_RDWR | os.O_CREAT, 0o664)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Taken(filename) from None
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, content.encode())
    return fd


def take_port(port: int, profile: str = "") -> int | None:
    """Claim a port. Raises Taken. The profile is spared by sweeps meanwhile."""
    return _take(f"{_PORT_PREFIX}{port}.lock", profile)


def take_name(registry_path: str, name: str) -> int | None:
    """Claim an instance name in a registry. Raises Taken."""
    key = hashlib.sha256(f"{os.path.realpath(registry_path)}\0{name}".encode()).hexdigest()[:20]
    return _take(f"claim-name-{key}.lock")


def release(fd: int | None) -> None:
    if fd is not None:
        os.close(fd)


def claimed_profiles() -> set[str]:
    """Profile directories of launches in progress, or lately so.

    Judged by age, not by testing the lock: testing takes it for a moment, and a
    launch claiming just then would see the port as taken.
    """
    found = set()
    try:
        entries = os.listdir(ROOT)
    except OSError:
        return found
    for entry in entries:
        if not entry.startswith(_PORT_PREFIX):
            continue
        path = os.path.join(ROOT, entry)
        try:
            if time.time() - os.stat(path).st_mtime > SPARE:
                continue
            with open(path) as f:
                found.add(f.read().strip())
        except OSError:
            continue
    return found - {""}
