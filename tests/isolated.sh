#!/bin/sh
# Run the Linux suite with its own processes, loopback, /tmp and X sockets.
set -eu

root=$(CDPATH="" cd -- "$(dirname -- "$0")/.." && pwd)
python=${CHROME_AGENT_TEST_PYTHON:-"$root/.venv/bin/python"}
case "$python" in
    /*) ;;
    *) echo "CHROME_AGENT_TEST_PYTHON must be an absolute interpreter path" >&2; exit 2 ;;
esac

if [ "$(uname -s)" != Linux ] || ! command -v bwrap >/dev/null || [ ! -x "$python" ]; then
    echo "Linux tests require bubblewrap and the project virtual environment" >&2
    exit 2
fi

origin=$(mktemp -d /tmp/chrome-agent-test-origin.XXXXXXXX)
trap 'rm -f -- "$origin/caller"; rmdir -- "$origin"' EXIT
{
    readlink /proc/self/ns/pid
    readlink /proc/self/ns/net
    readlink /proc/self/ns/mnt
    stat -c '%d' /tmp
} > "$origin/caller"
bwrap --unshare-all --die-with-parent --new-session --ro-bind / / \
    --dev /dev --tmpfs /dev/shm --proc /proc --tmpfs /run --tmpfs /tmp \
    --ro-bind "$origin" /run/chrome-agent-test-origin \
    --setenv PYTHONPATH "$root/src" --chdir "$root" \
    /bin/sh -eu -c '
        mkdir -m 1777 /tmp/.X11-unix
        if [ -f /usr/share/glvnd/egl_vendor.d/50_mesa.json ]; then
            export __EGL_VENDOR_LIBRARY_FILENAMES=/usr/share/glvnd/egl_vendor.d/50_mesa.json
        fi
        exec "$@"' isolated "$python" -m pytest -p no:cacheprovider "$@"
