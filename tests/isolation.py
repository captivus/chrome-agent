"""Test-only isolation checks shared by conftest and CLI integration modules."""

import os
import sys
from pathlib import Path

import pytest


def _refuse_seal(condition: str, observed, expected) -> None:
    pytest.exit(
        f"Run Linux tests with tests/isolated.sh. Seal failed: {condition}; "
        f"observed={observed!r}, expected={expected!r}.",
        returncode=4,
    )


def _mount_id(path: str) -> int:
    """Read the mount actually reached by lookup, even with older mounts underneath it."""
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY)
    try:
        info = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        return int(next(line.split()[1] for line in info if line.startswith("mnt_id:")))
    finally:
        os.close(fd)


def _check_namespaces(caller: list[str], current: list[str]) -> None:
    for kind, before, after in zip(("pid", "net", "mnt"), caller, current, strict=True):
        if after == before:
            _refuse_seal(f"{kind} namespace", after, f"different from caller {before}")


def _check_mounts(mounts, tmp_id, origin_id, x_id, caller_tmp, marker_device, tmp_device) -> None:
    tmp_mount = mounts.get(tmp_id)
    if not tmp_mount or tmp_mount[1:3] != ("/", "tmpfs"):
        _refuse_seal("/tmp mount id, root and type",
                     (tmp_id, tmp_mount[1:3] if tmp_mount else None), ("any id", "/", "tmpfs"))
    marker_mount = mounts.get(origin_id)
    if not marker_mount or "ro" not in marker_mount[3]:
        _refuse_seal("origin marker mount", (origin_id, bool(marker_mount and "ro" in marker_mount[3])),
                     "read-only mount")
    if marker_device != caller_tmp or tmp_device == marker_device:
        _refuse_seal("/tmp and origin devices", (tmp_device, marker_device),
                     f"test device different from caller device {caller_tmp}, marker on caller device")
    if x_id != tmp_id:
        _refuse_seal("X socket directory mount", x_id, tmp_id)
    children = sorted(mount_id for mount_id, entry in mounts.items() if entry[0] == tmp_id)
    if children:
        _refuse_seal(f"mounts under the active /tmp mount {tmp_id}", children, [])


def linux_seal_root() -> Path:
    origin = "/run/chrome-agent-test-origin"
    try:
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields, info = line.split(" - ", 1)
            columns = fields.split()
            mounts[int(columns[0])] = (int(columns[1]), columns[3], info.split()[0], columns[5].split(","))

        origin_mount = _mount_id(origin)
        if "ro" not in mounts[origin_mount][3]:
            _refuse_seal("origin marker mount", origin_mount, "read-only mount")
        marker = Path(origin, "caller").read_text().splitlines()
        if len(marker) != 4:
            _refuse_seal("origin marker fields", len(marker), 4)
        current = [os.readlink(f"/proc/self/ns/{kind}") for kind in ("pid", "net", "mnt")]
        _check_namespaces(marker[:3], current)
        _check_mounts(mounts, _mount_id("/tmp"), origin_mount, _mount_id("/tmp/.X11-unix"),
                      int(marker[3]), os.stat(origin).st_dev, os.stat("/tmp").st_dev)
    except (OSError, KeyError, ValueError, IndexError, StopIteration) as exc:
        _refuse_seal("kernel metadata and caller marker readable",
                     (type(exc).__name__, getattr(exc, "errno", None)), "readable mount IDs and caller marker")

    # Keep pytest's nested Unix socket paths within the kernel's length limit.
    return Path("/tmp/ca-test")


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
