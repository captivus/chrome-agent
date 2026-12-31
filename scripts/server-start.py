"""How long a small Python web server on 127.0.0.1 takes to answer, started again and again on one port."""
import pathlib, signal, socket, subprocess, sys, tempfile, time, urllib.request

CHILD = pathlib.Path(tempfile.mkdtemp()) / "child.py"
CHILD.write_text('''
import http.server, socket, sys, time
plain = sys.argv[1] == "plain"
class S(http.server.ThreadingHTTPServer):
    def server_bind(self):
        t = time.time(); http.server.socketserver.TCPServer.server_bind(self); print(f"bind {time.time()-t:.2f}", end=" ", flush=True)
        if plain: t = time.time(); self.server_name = socket.getfqdn("127.0.0.1"); print(f"getfqdn {time.time()-t:.2f} {self.server_name}", end=" ", flush=True)
        else: self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]
S(("127.0.0.1", 8025), http.server.SimpleHTTPRequestHandler).serve_forever()
''')
def answers():
    try: return urllib.request.urlopen("http://localhost:8025/child.py", timeout=3).status == 200
    except OSError: return False
for kind in ("plain", "no-name"):
    for i in range(8):
        held = None; start = time.time()
        p = subprocess.Popen([sys.executable, str(CHILD), kind], cwd=CHILD.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        while not answers() and time.time() - start < 60 and p.poll() is None: time.sleep(.2)
        took = time.time() - start
        if i % 2 and p.poll() is None: held = socket.create_connection(("127.0.0.1", 8025)); held.send(b"GET /child.py HTTP/1.1\r\nHost: x\r\n\r\n")
        p.send_signal(signal.SIGTERM); out, err = p.communicate(timeout=10); time.sleep(2)
        print(f"SERVER {kind} {i}: answered after {took:.1f} s | {out.strip()} | {err.strip().splitlines()[-1][:120] if err.strip() and 'Error' in err else ''}", flush=True)
        if held: held.close()
