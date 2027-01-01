"""Test-only isolation checks shared by conftest and CLI integration modules."""

import os
import sys
from pathlib import Path

import pytest


def linux_seal_root() -> Path:
    # Check kernel identities, not environment assertions about the parent.
    import fcntl

    origin = "/run/chrome-agent-test-origin"
    try:
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields, info = line.split(" - ", 1)
            columns = fields.split()
            mounts[columns[4]] = (columns[3], info.split()[0], columns[5].split(","))
        mount_root, fs, _ = mounts["/tmp"]
        private_tmp = (
            mount_root == "/" and fs == "tmpfs" and "ro" in mounts[origin][2]
            and os.stat(origin).st_dev != os.stat("/tmp").st_dev
            and not any(target.startswith("/tmp/") for target in mounts)
        )
        initial_pid = "pid:[4026531836]"
        private_pid = os.readlink("/proc/self/ns/pid") != initial_pid
        with open("/proc/self/ns/net", "rb") as net:
            # NS_GET_USERNS returns the user namespace that owns this net namespace.
            owner = fcntl.ioctl(net, 0xB701)
            try:
                private_net = os.fstat(owner).st_ino != 0xEFFFFFFD
            finally:
                os.close(owner)
    except (OSError, KeyError, ValueError, IndexError):
        private_tmp = private_pid = private_net = False
    if not (private_tmp and private_pid and private_net):
        pytest.exit("Run Linux tests with tests/isolated.sh, which isolates /tmp, PIDs and sockets.", returncode=4)

    namespaces = [os.stat(f"/proc/self/ns/{kind}").st_ino for kind in ("pid", "net", "mnt")]
    directory = "chrome-agent-private-" + "-".join(map(str, (os.getuid(), *namespaces)))
    return Path("/tmp") / directory


STATE_LEAVES = {
    "CHROME_AGENT_DIR": "registry",
    "CHROME_AGENT_DISPLAY_DIR": "displays",
    "XDG_STATE_HOME": "state",
    "XDG_DATA_HOME": "data",
    "XDG_CONFIG_HOME": "config",
    "XDG_CACHE_HOME": "cache",
    "XDG_RUNTIME_DIR": "runtime",
    "CHROME_CONFIG_HOME": "config",
}


def private_test_environment(root: Path) -> dict[str, str]:
    settings = {key: str(root / leaf) for key, leaf in STATE_LEAVES.items()}
    for path in set(settings.values()):
        folder = Path(path)
        if folder.is_symlink() or folder.resolve() != folder:
            pytest.exit("Refusing linked test state directories.", returncode=4)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return settings


def require_cli_seal() -> None:
    """Fail at collection even if pytest was told not to load conftest."""
    if sys.platform.startswith("linux"):
        root = linux_seal_root()
        for key in (*STATE_LEAVES, "HOME", "TMPDIR"):
            if not (path := os.environ.get(key)) or not Path(path).resolve().is_relative_to(root):
                pytest.exit(f"Refusing CLI tests without private {key}; use tests/isolated.sh.", returncode=4)
    else:
        # The CLI fixture supplies all subprocess roots on non-Linux. An
        # explicit application state setting must not point at a live default.
        for key, shared in (("CHROME_AGENT_DIR", "chrome-agent"), ("CHROME_AGENT_DISPLAY_DIR", "chrome-agent-displays")):
            if (path := os.environ.get(key)) and Path(path).resolve() in {
                Path("/tmp", shared).resolve(),
                (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / shared).resolve(),
            }:
                pytest.exit(f"Refusing CLI tests with a live {key}.", returncode=4)
