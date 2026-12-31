"""How long one chrome-agent command takes on this computer, and where the time goes."""
import json, os, socket, subprocess, sys, time

env = {"CHROME_AGENT_DISPLAY": "desktop", **os.environ}
def timed(*args):
    start = time.time(); r = subprocess.run(["chrome-agent", *args], capture_output=True, text=True, env=env)
    return time.time() - start, r
def connect(host, port):
    start = time.time()
    try: socket.create_connection((host, port), 10).close()
    except OSError as problem: return f"{time.time() - start:.2f} s ({problem})"
    return f"{time.time() - start:.2f} s"
_, r = timed("launch", "--", "about:blank")
b = json.loads(r.stdout); time.sleep(3)
one = [timed(b["name"], "Runtime.evaluate", '{"expression":"1"}') for _ in range(6)]
print("SPEED", sys.argv[1], "| a command", " ".join(f"{t:.1f}" for t, _ in one), "s, all answered", all('"value": 1' in r.stdout for _, r in one),
      "| status", f"{timed('status', b['name'])[0]:.1f} s", "| --version", f"{timed('--version')[0]:.1f} s",
      "| connect to localhost", connect("localhost", b["port"]), "| to 127.0.0.1", connect("127.0.0.1", b["port"]), flush=True)
timed("stop", b["name"])
