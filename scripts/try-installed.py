"""Use the installed chrome-agent as a person does, on this computer: launch, look, click, watch, stop.

Not a unit test: it runs the `chrome-agent` command found on PATH and opens a real browser window.
Run by .github/workflows/mac-and-windows.yml, where no /proc and no virtual display exist.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PORT = 9222
PAGE = "data:text/html,<title>Try</title><button style='position:fixed;inset:0' onclick='document.title=`Clicked`'>press</button>"
failures = []


def run(*args, stdin=None, env=None, timeout=90):
    done = subprocess.run(["chrome-agent", *args], capture_output=True, input=stdin, timeout=timeout,
                          env={**os.environ, **(env or {})})
    out, err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
    print(f"$ chrome-agent {' '.join(args)[:150]}\n{(out + err).strip()[:1200]}\n[{done.returncode}]\n", flush=True)
    return done.returncode, out, err


def check(what, ok):
    print(("ok      " if ok else "FAILED  ") + what + "\n", flush=True)
    if not ok:
        failures.append(what)


def answers(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as reply:
            return json.load(reply)
    except OSError:
        return None


def title(name):
    code, out, _ = run(name, "Runtime.evaluate", '{"expression": "document.title", "returnByValue": true}')
    return json.loads(out)["result"]["value"].lstrip("\U0001F916 ") if code == 0 else None  # without the robot of the label


def main():
    os.chdir(tempfile.mkdtemp(prefix="try-"))
    os.mkdir("web agents")  # a folder with a space
    os.chdir("web agents")

    code, out, _ = run("guide")
    check("guide prints all of itself through a pipe", code == 0 and "≠" in out)

    code, _, _ = run("launch", "--port", str(PORT), "--", PAGE)
    check("launch", code == 0 and answers(PORT) is not None)
    name = "web-agents-01"
    code, out, _ = run("status", name)
    check("status lists it", code == 0 and name in out and "DEAD" not in out)

    code, _, err = run("launch", "--port", str(PORT))
    check("a second launch on a busy port is refused", code != 0 and "different browser" in err)
    code, out, _ = run("launch")
    second = "web-agents-02"
    check("a launch without a port takes a free one", code == 0 and second in out and answers(PORT + 1) is not None)

    check("a page's title is read", title(name) == f"{name} — Try")
    for kind in ("mousePressed", "mouseReleased"):
        run(name, "Input.dispatchMouseEvent",
            json.dumps({"type": kind, "x": 200, "y": 200, "button": "left", "clickCount": 1}))
    check("a real click lands", title(name) == f"{name} — Clicked")
    run(name, "Page.navigate", json.dumps({"url": PAGE}))
    run("human", name, "click", "200", "200")
    check("a human click lands", title(name) == f"{name} — Clicked")
    code, out, _ = run(name, "Page.captureScreenshot", '{"format": "png"}')
    check("a screenshot is taken", code == 0 and len(json.loads(out)["data"]) > 1000)

    log = Path("events.log")
    with log.open("wb") as sink:
        watcher = subprocess.Popen(["chrome-agent", "attach", name, "+Page.loadEventFired"], stdin=subprocess.PIPE,
                                   stdout=sink, stderr=subprocess.STDOUT)
        for _ in range(100):
            if b"ready" in log.read_bytes():
                break
            time.sleep(0.1)
        run(name, "Page.navigate", json.dumps({"url": PAGE}))
        time.sleep(3)
        check("attach streams an event", b"loadEventFired" in log.read_bytes() and watcher.poll() is None)
        watcher.stdin.write(b"+Page.frameNavigated\n")
        watcher.stdin.flush()
        time.sleep(1)
        run(name, "Page.navigate", json.dumps({"url": PAGE}))
        time.sleep(2)
        check("attach takes one more event while it runs", b"frameNavigated" in log.read_bytes())
        watcher.stdin.close()
        try:
            watcher.wait(timeout=10)
        except subprocess.TimeoutExpired:
            watcher.kill()
            check("attach ends when its input closes", False)
        print(log.read_text(encoding="utf-8")[:800], flush=True)
    watcher = subprocess.Popen(["chrome-agent", "attach", name, "+Page.loadEventFired"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL)
    time.sleep(6)
    check("attach without an input goes on", watcher.poll() is None)

    code, out, _ = run("launch", env={"CLAUDECODE": "1"})
    check("an agent's launch opens a window on the desktop", code == 0 and '"desktop"' in out)
    run("stop", "web-agents-03")
    code, _, err = run(name, "Runtime.evaluate", "{expression:1}")
    check("bad JSON is named", code != 0 and "invalid JSON" in err)
    if sys.platform == "win32":
        typed = f'chrome-agent {name} Runtime.evaluate {{"expression":"`a b` + 1","returnByValue":true}}'  # as PowerShell 5 hands it over
        print(typed)
        check("JSON is read as typed, whatever became of its quotes", b"a b1" in subprocess.run(typed, capture_output=True).stdout)

    run("stop", name)
    check("stop ends that browser", answers(PORT) is None)
    try:
        watcher.wait(timeout=30)
    except subprocess.TimeoutExpired:
        watcher.kill()
        check("attach ends with its browser", False)
    check("and leaves the other one", answers(PORT + 1) is not None and title(second) is not None)

    # Somebody closes the window: the browser must leave the list by itself.
    run(second, "Browser.close")
    for _ in range(40):
        code, out, _ = run("status")
        if second not in out:
            break
        time.sleep(1)
    check("a browser that was closed leaves the list", second not in out)

    code, _, _ = run("cleanup")
    check("cleanup", code == 0)

    from_home = Path(os.environ.get("CHROME_AGENT_DIR") or (
        Path.home() / ".local/state/chrome-agent" if sys.platform == "win32" else "/tmp/chrome-agent"))
    left = [p.name for p in from_home.glob("session-*")]
    check(f"no profile is left behind in {from_home}: {left}", from_home.is_dir() and not left)

    print("\n".join(["", f"{len(failures)} failed", *failures]))
    return bool(failures)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
