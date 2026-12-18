#!/usr/bin/python3
"""Serves the input-injection probe page and records every event it reports.

Usage: probe_server.py --events FILE [--port N] [--page PATH]

Prints `PORT=<n>` once listening. Each POST /event body is appended to FILE as one
JSON line, which is what tests/run_probe_tests.py reads to see what the page received.
"""

from __future__ import annotations

import argparse
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe", "index.html")


class ProbeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, events_path: str):
        super().__init__(address, ProbeHandler)
        self.events_path = events_path
        self.lock = threading.Lock()


class ProbeHandler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            with open(PAGE, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        if self.path != "/event":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        line = self.rfile.read(length).decode("utf-8", "replace").strip()
        if line:
            with self.server.lock, open(self.server.events_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args) -> None:  # keep the test output clean
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = ProbeServer(("127.0.0.1", args.port), args.events)
    print(f"PORT={server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
