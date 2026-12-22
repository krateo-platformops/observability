#!/usr/bin/env python3
"""A forwarding proxy in front of the S3 server that answers every object DELETE with 403 AccessDenied, as a store with a
bucket retention lock does for an object still under it. Everything else passes through with its headers as they came, so
the request's signature (which covers the Host header) stays valid. Test double only.

usage: deny-delete-proxy.py UPSTREAM_HOST UPSTREAM_PORT LISTEN_PORT
"""
import http.client
import http.server
import sys
import threading

UP_HOST, UP_PORT, LISTEN = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
DENIED = (b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>AccessDenied</Code>'
          b'<Message>Object is under a retention lock.</Message></Error>')
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        if self.command == "DELETE" and self.path.count("/") >= 2:
            self.send_response(403)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(DENIED)))
            self.end_headers()
            self.wfile.write(DENIED)
            return
        c = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=120)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        c.request(self.command, self.path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in HOP and k.lower() != "content-length":
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any

    def log_message(self, *a):
        pass


http.server.ThreadingHTTPServer(("0.0.0.0", LISTEN), H).serve_forever()
