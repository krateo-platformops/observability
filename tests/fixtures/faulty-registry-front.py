#!/usr/bin/env python3
"""A registry front that answers 502 to a number of whole pull attempts of each repository, then forwards everything to a real registry.

tests/image-pull-registry-kind.py puts it between a node's runtime and a registry:2 that holds the images. One pull attempt of a runtime asks
for the manifest of a tag (a HEAD, and a GET when the HEAD does not settle it, and a retry of its own): so the fault is a WINDOW, not one request.
The first manifest request of a repository opens window 1 of WINDOW seconds and every manifest request inside it is answered 502; the next manifest
request after it has closed (the kubelet's next attempt comes 10 seconds or more later) opens window 2, and so on up to the repository's number of
windows, then everything is forwarded. Blobs and /v2/ are always forwarded. Every window is logged ("WINDOW repo n start") with each request it
refused ("REFUSED repo METHOD path"), so the test can tell from the log how many attempts were refused.

Environment: UPSTREAM (http://host:port), FAULTS ("one=1,two=2": repository=number of windows), WINDOW (seconds, default 5), PORT (default 5000).
"""
import http.client
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UP = urllib.parse.urlparse(os.environ["UPSTREAM"])
BUDGET = {k: int(v) for k, v in (p.split("=") for p in os.environ.get("FAULTS", "").split(",") if p)}
WINDOW = float(os.environ.get("WINDOW", "5"))
STATE = {}          # repo -> {"n": windows opened, "until": end of the open window}
LOCK = threading.Lock()
MANIFEST = re.compile(r"^/v2/(.+)/manifests/[^/]+$")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def refuse(self, repo):
        with LOCK:
            st = STATE.setdefault(repo, {"n": 0, "until": 0.0})
            now = time.time()
            if now < st["until"]:
                refuse = True
            elif st["n"] < BUDGET.get(repo, 0):
                st["n"] += 1
                st["until"] = now + WINDOW
                log("WINDOW", repo, st["n"], "start")
                refuse = True
            else:
                refuse = False
        return refuse

    def handle_any(self):
        m = MANIFEST.match(self.path.split("?")[0])
        if m and self.refuse(m.group(1)):
            log("REFUSED", m.group(1), self.command, self.path)
            body = b'{"errors":[{"code":"UNAVAILABLE","message":"registry fault for the test"}]}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n) if n else None
        c = http.client.HTTPConnection(UP.hostname, UP.port, timeout=120)
        hdr = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
        c.request(self.command, self.path, body=data, headers=hdr)
        r = c.getresponse()
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in ("transfer-encoding", "connection"):
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        self.close_connection = True
        c.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    log("front up", {"upstream": os.environ["UPSTREAM"], "faults": BUDGET, "window": WINDOW})
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "5000"))), H).serve_forever()
