#!/usr/bin/env python3
"""A stand-in for the Kubernetes API's list of MaintenanceWindow objects, for tests/maintenance-sync-docker.py. Standard library only:
it runs in a bare python image.

Serves HTTPS on the port given (argv[1]) with the certificate and key in the directory argv[2] (<name>.crt and <name>.key, the name
being argv[3]: `good` or `bad`, the CA the client trusts being the first's). What it copies from the API server:
  - GET /apis/observability.krateo.io/v1alpha1/maintenancewindows needs `Authorization: Bearer <content of /ktok/token>`; another
    token is a 401 with a Status object;
  - the answer is a MaintenanceWindowList {apiVersion, kind, metadata, items: [...]}, compact JSON;
  - any other path is a 404 with a Status object (a kind that is not served answers the same way).
  - discovery: GET /apis is an APIGroupList and GET /apis/observability.krateo.io/v1alpha1 an APIResourceList;
  - a paged list: `limit` and `continue` in the query, metadata.continue on every page but the last.
What it adds for the test: /state/scenario.json, re-read on every request, with
  "status": <int, default 200>        the list answers this status (a Status body) instead of the list
  "items": [...]                      the list, one page
  "pages": [[...], [...]]            the list in pages (continue tokens are opaque strings that need URL-encoding)
  "fail_page": N                      the page with this 0-based index answers 500
  "raw": "<body>"                     a body sent instead of the list (with "status")
  "served": false                     the group is not in discovery and the list is a 404 (a CRD that is gone)
  "resource_missing": true            the group is served but its resource list lacks maintenancewindows (the list is a 404)
  "discovery_status": <int>           /apis and /apis/<group>/<version> answer this status
  "discovery_raw": "<body>"           ... or this body with a 200
  "hang": <seconds>                   every answer waits this long first
and /state/requests.jsonl, one line per request (path, whether the token was right).
"""
import json
import os
import ssl
import sys
import time
import urllib.parse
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
        try:
            sc = json.load(open(f"{STATE}/scenario.json"))
        except Exception:  # noqa: BLE001
            sc = {}
        if sc.get("hang"):
            time.sleep(sc["hang"])
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        group, version = "observability.krateo.io", "v1alpha1"
        served = sc.get("served", True)
        if url.path in ("/apis", f"/apis/{group}/{version}"):
            if sc.get("discovery_status"):
                return self.send(sc["discovery_status"], {**status, "code": sc["discovery_status"]})
            if "discovery_raw" in sc:
                return self.send(200, sc["discovery_raw"])
            if url.path == "/apis":
                groups = [{"name": "apps", "versions": [{"groupVersion": "apps/v1", "version": "v1"}]}]
                if served:
                    groups.append({"name": group, "versions": [{"groupVersion": f"{group}/{version}", "version": version}]})
                return self.send(200, {"kind": "APIGroupList", "apiVersion": "v1", "groups": groups})
            if not served:
                return self.send(404, {**status, "reason": "NotFound", "code": 404})
            res = [] if sc.get("resource_missing") else [{"name": "maintenancewindows", "kind": "MaintenanceWindow", "namespaced": False}]
            return self.send(200, {"kind": "APIResourceList", "apiVersion": "v1", "groupVersion": f"{group}/{version}", "resources": res})
        if url.path != PATH:
            return self.send(404, {**status, "reason": "NotFound", "code": 404})
        if not served or sc.get("resource_missing"):
            return self.send(404, {**status, "reason": "NotFound", "code": 404})
        code = sc.get("status", 200)
        if "raw" in sc:
            return self.send(code, sc["raw"])
        if code != 200:
            return self.send(code, {**status, "code": code})
        meta = {"resourceVersion": "1"}
        if "pages" in sc:
            tok = q.get("continue", [""])[0]
            idx = 0 if not tok else int(tok.split("-")[1])
            if sc.get("fail_page") == idx:
                return self.send(500, {**status, "code": 500})
            items = sc["pages"][idx]
            if idx + 1 < len(sc["pages"]):
                meta["continue"] = f"page-{idx + 1}-/+= x"
        else:
            items = sc.get("items", [])
        self.send(200, {"apiVersion": "observability.krateo.io/v1alpha1", "kind": "MaintenanceWindowList", "metadata": meta, "items": items})


if __name__ == "__main__":
    port, d, name = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(f"{d}/{name}.crt", f"{d}/srv.key")
    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()
