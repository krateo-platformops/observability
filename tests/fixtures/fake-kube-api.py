#!/usr/bin/env python3
"""A stand-in for the Kubernetes API's list of MaintenanceWindow objects, for tests/maintenance-sync-docker.py. Standard library only:
it runs in a bare python image.

Serves HTTPS on the port given (argv[1]) with the certificate and key in the directory argv[2] (<name>.crt and <name>.key, the name
being argv[3]: `good` or `bad`, the CA the client trusts being the first's). What it copies from the API server:
  - GET /apis/observability.krateo.io/v1alpha1/maintenancewindows needs `Authorization: Bearer <content of /ktok/token>`; another
    token is a 401 with a Status object;
  - the answer is a MaintenanceWindowList {apiVersion, kind, metadata, items: [...]}, compact JSON;
  - any other path is a 404 with a Status object (a kind that is not served answers the same way).
What it adds for the test: /state/scenario.json {"status": <int, default 200>, "items": [...], "raw": "<a body sent instead of the list>"},
re-read on every request, and /state/requests.jsonl, one line per request (path, whether the token was right).
"""
import json
import os
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PATH = "/apis/observability.krateo.io/v1alpha1/maintenancewindows"
STATE = "/state"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body):
        data = body.encode() if isinstance(body, str) else json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        want = open("/ktok/token").read().strip()
        got = self.headers.get("Authorization", "")
        with open(f"{STATE}/requests.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path, "token_ok": got == f"Bearer {want}"}) + "\n")
        status = {"kind": "Status", "apiVersion": "v1", "status": "Failure"}
        if got != f"Bearer {want}":
            return self.send(401, {**status, "reason": "Unauthorized", "code": 401})
        if self.path.split("?")[0] != PATH:
            return self.send(404, {**status, "reason": "NotFound", "code": 404})
        try:
            sc = json.load(open(f"{STATE}/scenario.json"))
        except Exception:  # noqa: BLE001
            sc = {}
        code = sc.get("status", 200)
        if "raw" in sc:
            return self.send(code, sc["raw"])
        if code != 200:
            return self.send(code, {**status, "code": code})
        self.send(200, {"apiVersion": "observability.krateo.io/v1alpha1", "kind": "MaintenanceWindowList",
                        "metadata": {"resourceVersion": "1"}, "items": sc.get("items", [])})


if __name__ == "__main__":
    port, d, name = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(f"{d}/{name}.crt", f"{d}/srv.key")
    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()
