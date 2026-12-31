"""Run in a notebook cell with %run: does a browser launched from a notebook open where a person sees it?

Two ways to launch (subprocess and the notebook's own "!"), each with and without --display desktop. For each it prints
what chrome-agent says, whether the port answers and, on Linux, how many windows are on this screen. Pictures go to
~/out. The last line is PASS when both launches with --display desktop opened a browser on the screen.
"""
import json, os, pathlib, subprocess, sys, time, urllib.request
from IPython import get_ipython

OUT = pathlib.Path.home() / "out"; OUT.mkdir(exist_ok=True)
NAME, PAGE = "web-agents-01", "https://agentsfortheweb.com"


def run(*command):
    r = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.strip(), r.stderr.strip(), r.returncode


def picture(name):
    path = str(OUT / f"{name}.png")
    if sys.platform == "darwin":
        run("screencapture", "-x", path)
    elif sys.platform == "win32":
        run("powershell", "-ExecutionPolicy", "ByPass", "-File", str(pathlib.Path.home() / "shot.ps1"), path)
    else:
        run("import", "-window", "root", path)


def answers():
    try:
        return json.load(urllib.request.urlopen("http://localhost:9222/json/version", timeout=3))["Browser"]
    except Exception:
        return None


good = []
for how in ("subprocess", "!"):
    for option in (["--display", "desktop"], []):
        command = ["chrome-agent", "launch", "--port", "9222", *option, "--", PAGE]
        print(f"\n== {how}: {' '.join(command)}", flush=True)
        if how == "!":
            get_ipython().system(" ".join(command))
        else:
            print(*run(*command)[:2], sep="\n")
        time.sleep(5)
        browser = answers()
        try:
            it = [i for i in json.loads(run("chrome-agent", "status")[0]) if i["name"] == NAME][0]
        except (ValueError, IndexError):
            it = {}
        windows = "not counted"
        if sys.platform.startswith("linux"):
            pids = run("pgrep", "-f", "remote-debugging-port=9222")[0].split()
            windows = sum(len(run("xdotool", "search", "--onlyvisible", "--pid", p)[0].split()) for p in pids)
        seen = bool(browser) and windows != 0
        print(f"-- port answers: {browser}; display: {it.get('display')}; windows on this screen: {windows}", flush=True)
        picture(f"notebook-{'bang' if how == '!' else how}-{'desktop' if option else 'plain'}")
        if option:
            good.append(seen)
        if it:
            run("chrome-agent", "stop", NAME)
        time.sleep(2)
print("\nNOTEBOOK LAUNCH", "PASS" if good == [True, True] else "FAIL")
