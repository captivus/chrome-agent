"""Do real clicks reach a page whose window another window covers, and does Page.bringToFront bring it back?

Opens a green page with chrome-agent, puts a red one in front of it, and clicks the green one in each state.
Run it with:  uv run --no-project --with pillow python scripts/covered-window.py
"""
import json, os, pathlib, subprocess, sys, tempfile, time

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
PAGE = """<title>%s</title><body style="margin:0;background:%s"><button style="position:fixed;left:40px;top:40px;width:200px;height:80px">Press</button>
<script>n=0;frames=0;document.querySelector("button").onclick=e=>{n+=e.isTrusted};(function f(){frames++;requestAnimationFrame(f)})()</script>"""


def run(*args, timeout=30):
    return subprocess.run(["chrome-agent", *args], capture_output=True, text=True, timeout=timeout)


def launch(name, colour):
    folder = pathlib.Path(tempfile.mkdtemp()) / name
    folder.mkdir()
    (folder / "page.html").write_text(PAGE % (name, colour))
    r = subprocess.run(["chrome-agent", "launch", "--keep", "--no-window-border", "--", "--window-position=0,0", "--window-size=1000,700",
                        (folder / "page.html").as_uri()], cwd=folder, capture_output=True, text=True, env={"CHROME_AGENT_DISPLAY": "desktop", **os.environ})
    print(name, "launched", r.stdout.strip()[:120], r.stderr.strip()[:300])
    return json.loads(r.stdout)["name"]


def value(browser, expression):
    r = run(browser, "Runtime.evaluate", json.dumps({"expression": expression, "returnByValue": True, "awaitPromise": True}))
    return json.loads(r.stdout)["result"].get("value") if r.returncode == 0 else r.stderr.strip()[:200]


def in_front(name):
    """The colour in the middle of the screen's top left part says which window is in front."""
    try:
        from PIL import ImageGrab
        time.sleep(1)
        picture = ImageGrab.grab().convert("RGB")
        picture.save(OUT / f"{name}.png")
        scale = picture.width / float(SCREEN)
        r, g, b = picture.getpixel((int(500 * scale), int(450 * scale)))
        return "green" if g > r + 60 else "red" if r > g + 60 else f"something else {r, g, b}"
    except Exception as problem:
        return f"no picture: {problem}"


def state(name, green):
    front = in_front(name)
    shown = value(green, "document.visibilityState")
    frames = value(green, "new Promise(r=>{const a=frames;setTimeout(()=>r(frames-a),1000)})")
    before, start = value(green, "n"), time.time()
    try:
        for kind in ("mousePressed", "mouseReleased"):
            r = run(green, "Input.dispatchMouseEvent", json.dumps({"type": kind, "x": 100, "y": 80, "button": "left", "clickCount": 1}))
            if r.returncode:
                print("  ", kind, r.stderr.strip()[:200])
        took = f"{time.time() - start:.1f} s"
    except subprocess.TimeoutExpired:
        took = "no answer in 30 s"
    time.sleep(.3)
    after = value(green, "n")
    print(f"STATE {name}: in front {front}; page says {shown}; {frames} frames a second; click arrived {after != before}, {took}", flush=True)


green = launch("green", "#0a0")
SCREEN = value(green, "screen.width")
time.sleep(2)
state("1-uncovered", green)
red = launch("red", "#d00")
time.sleep(3)
state("2-covered", green)
time.sleep(20)
state("3-covered-for-25-seconds", green)
run(green, "Page.bringToFront", "{}")
state("4-after-bringToFront", green)
window = json.loads(run(green, "Browser.getWindowForTarget", "{}").stdout or "{}").get("windowId")
run(green, "Browser.setWindowBounds", json.dumps({"windowId": window, "bounds": {"windowState": "minimized"}}))
state("5-minimized", green)
run(green, "Page.bringToFront", "{}")
state("6-minimized-then-bringToFront", green)
for browser in (green, red):
    run("stop", browser)
print("COVERED WINDOW TEST: finished")
