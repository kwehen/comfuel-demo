"""Targeted check: under S4, spooler-restart clears the jam and the printer stays clear for the rest of
that S4 run; a new S4 run brings the fault back. Runs label-printer-sim against a stub chaos API."""
import json, os, subprocess, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"S4": True}


class Chaos(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"scenarios": [{"id": k, "enabled": v} for k, v in STATE.items()]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # orchestrator line-state calls land here too
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def get(path):
    with urllib.request.urlopen(f"http://127.0.0.1:18084{path}", timeout=5) as r:
        return json.load(r)


def post(path):
    req = urllib.request.Request(f"http://127.0.0.1:18084{path}", method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def wait_state(want, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        p = get("/printers/toledo-line1-p2")
        if p["state"] == want:
            return p, round(time.time() - t0, 1)
        time.sleep(0.5)
    return get("/printers/toledo-line1-p2"), None


srv = HTTPServer(("0.0.0.0", 18999), Chaos)
threading.Thread(target=srv.serve_forever, daemon=True).start()
image = os.environ["IMAGE"]
cid = subprocess.check_output([
    "docker", "run", "-d", "--rm", "--network", "host",
    "-e", "PORT=18084", "-e", "METRICS_PORT=19100", "-e", "PRINTER_TICK_SECONDS=0.5",
    "-e", "CHAOS_URL=http://127.0.0.1:18999", "-e", "CHAOS_POLL_SECONDS=1",
    "-e", "ORCHESTRATOR_URL=http://127.0.0.1:18999", "-e", "DD_TRACE_ENABLED=false",
    "-e", "DD_PROFILING_ENABLED=false", "-e", "DD_RUNTIME_METRICS_ENABLED=false", image]).decode().strip()
ok = True
try:
    for _ in range(60):
        try:
            get("/healthz"); break
        except Exception:
            time.sleep(1)
    p, t = wait_state("jam", 60)
    print("1. jams under S4:", p["state"], "after", t, "s, ribbon", p["ribbon_pct"]); ok &= p["state"] == "jam"
    p = post("/printers/toledo-line1-p2/spooler-restart")
    print("2. spooler-restart:", p["state"], "ribbon", p["ribbon_pct"], "queue", p["queue_depth"]); ok &= p["state"] == "ready"
    time.sleep(20)  # 40 ticks: the old behaviour re-jams within about 25 ticks
    p = get("/printers/toledo-line1-p2")
    print("3. 20 s later, S4 still on:", p["state"], "ribbon", p["ribbon_pct"]); ok &= p["state"] != "jam" and p["ribbon_pct"] > 55
    STATE["S4"] = False; time.sleep(3); STATE["S4"] = True
    p, t = wait_state("jam", 60)
    print("4. new S4 run brings the fault back:", p["state"], "after", t, "s"); ok &= p["state"] == "jam"
finally:
    subprocess.run(["docker", "stop", cid], capture_output=True)
print("RESULT", "PASS" if ok else "FAIL")
