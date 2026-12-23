"""Tiny DogStatsD sink for the smoke test.

Receives UDP packets on 8125 and serves what it received as JSON on
GET http://statsd:8080/packets?since=<unix_ts> for smoke_check.py.
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LINES = []  # (received_at, line)
LOCK = threading.Lock()


def receive() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 8125))
    while True:
        data, _ = sock.recvfrom(65535)
        now = time.time()
        with LOCK:
            for line in data.decode(errors="replace").splitlines():
                if line:
                    LINES.append((now, line))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        query = parse_qs(urlparse(self.path).query)
        since = float(query.get("since", ["0"])[0])
        with LOCK:
            body = json.dumps([item for item in LINES if item[0] >= since]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


threading.Thread(target=receive, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
