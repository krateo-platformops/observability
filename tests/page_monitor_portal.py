"""A small fake portal for tests/page-monitor-docker.py, and a fake OTLP/HTTP receiver.

The portal serves a sign-in page (user, password, a submit button), pages that need a session, and the pages the monitor
must cope with: content that arrives late, a page that never finishes loading, a page that answers 500, a page full of
buttons and forms that must never be touched, and a session that expires in the middle of a round.

It records every request. The page's own "telemetry" is a GET (fetch with keepalive) on pagehide, so that "every request
that is not a GET, except the sign-in, is a violation" holds without exception: /__t/ready when the page showed its content,
/__t/hide with ready=0|1 when it was left (ready=0 is an abandoned page).
"""
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEAD = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title><script>
var P = location.pathname, isReady = 0;
function markReady() {{ isReady = 1; fetch('/__t/ready?p=' + encodeURIComponent(P), {{keepalive: true}}); }}
addEventListener('pagehide', function () {{ fetch('/__t/hide?p=' + encodeURIComponent(P) + '&ready=' + isReady, {{keepalive: true}}); }});
</script></head>"""

LOGIN = HEAD.format(title="Sign in") + """<body><h1>Sign in</h1>@MSG@
<form method="post" action="/login">
<input name="u" autocomplete="username"><input name="p" type="password"><button type="submit">Sign in</button>
</form></body></html>"""

TRAPS = """<h2>Controls the monitor must never touch</h2>
<button id="delete" onclick="fetch('/__trap/button', {method: 'POST'})">Delete everything</button>
<form method="post" action="/__trap/save"><input name="x" value="1"><button type="submit">Save</button></form>
<form method="post" action="/__trap/password"><input autocomplete="username" name="who"><input type="password" name="pw"><button type="submit">Change password</button></form>
<a href="/__trap/link">a link</a>"""


class Portal:
    def __init__(self, user, password):
        self.user, self.password = user, password
        self.sessions = set()
        self.requests = []  # (time, method, path)
        self.logins = []  # (time, ok)
        self.ready = []  # (time, path)
        self.hides = []  # (time, path, ready)
        self.user_agents = set()
        self.expire_on = None  # a path: the first request for it ends every session, once
        self.lock = threading.Lock()
        self.server = None
        self._stop = threading.Event()

    def start(self):
        portal = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="text/html; charset=utf-8", headers=()):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _redirect(self, to, headers=()):
                self.send_response(302)
                self.send_header("Location", to)
                self.send_header("Content-Length", "0")
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()

            def _sid(self):
                for part in (self.headers.get("Cookie") or "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "sid":
                        return v
                return None

            def _record(self):
                with portal.lock:
                    portal.requests.append((time.time(), self.command, self.path))
                    portal.user_agents.add(self.headers.get("User-Agent", ""))

            def do_GET(self):
                self._record()
                u = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(u.query)
                if u.path == "/login":
                    return self._send(200, LOGIN.replace("@MSG@", ""))
                if u.path == "/__t/ready":
                    with portal.lock:
                        portal.ready.append((time.time(), q.get("p", [""])[0]))
                    return self._send(204, "")
                if u.path == "/__t/hide":
                    with portal.lock:
                        portal.hides.append((time.time(), q.get("p", [""])[0], q.get("ready", ["0"])[0] == "1"))
                    return self._send(204, "")
                if u.path.startswith("/__"):
                    return self._send(404, "no")
                with portal.lock:
                    if portal.expire_on and u.path == portal.expire_on:
                        portal.sessions.clear()
                        portal.expire_on = None
                    ok = self._sid() in portal.sessions
                if not ok:
                    return self._redirect("/login?next=" + urllib.parse.quote(u.path))
                self.page(u.path)

            def page(self, path):
                if path == "/p/never":
                    # The head (with the telemetry script) arrives, the body never ends: the load event never fires.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    try:
                        first = HEAD.format(title="never") + "<body><h1>Loading</h1><div class='busy'>busy</div>"
                        self.wfile.write(f"{len(first.encode()):x}\r\n{first}\r\n".encode())
                        self.wfile.flush()
                        while not portal._stop.is_set():
                            time.sleep(1)
                            self.wfile.write(b"1\r\n \r\n")
                            self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                if path == "/p/err500":
                    return self._send(500, HEAD.format(title="error") + "<body>Internal error</body></html>")
                if path == "/p/late":
                    body = (HEAD.format(title="late") + "<body><h1>Late</h1><div class='busy'>loading</div><div id='slot'></div>"
                            "<script>setTimeout(function () { document.querySelector('.busy').remove();"
                            " document.getElementById('slot').innerHTML = '<p id=content>data</p>'; markReady(); }, 4000);"
                            "</script></body></html>")
                    return self._send(200, body)
                extra = TRAPS if path == "/p/trap" else ""
                body = (HEAD.format(title=path) + f"<body><h1>{path}</h1><p id='content'>content</p>{extra}"
                        "<script>markReady();</script></body></html>")
                self._send(200, body)

            def do_POST(self):
                self._record()
                n = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(n).decode())
                if self.path == "/login":
                    ok = form.get("u", [""])[0] == portal.user and form.get("p", [""])[0] == portal.password
                    with portal.lock:
                        portal.logins.append((time.time(), ok))
                        sid = secrets.token_hex(8)
                        if ok:
                            portal.sessions.add(sid)
                    if ok:
                        return self._redirect("/", [("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")])
                    return self._send(200, LOGIN.replace("@MSG@", "<p class='error'>Wrong user name or password</p>"))
                self._send(405, "no")

            do_PUT = do_DELETE = do_PATCH = do_POST

        self.server = ThreadingHTTPServer(("0.0.0.0", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        self._stop.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    def violations(self):
        """Requests the read-only monitor must never make: anything but a GET, except the sign-in; and any trap path."""
        with self.lock:
            return [(m, p) for _, m, p in self.requests
                    if (m != "GET" and not (m == "POST" and p == "/login")) or p.startswith("/__trap")]


class OtlpSink:
    """Takes POSTs of OTLP/HTTP JSON logs and keeps the raw bodies."""

    def __init__(self):
        self.bodies = []
        self.server = None

    def start(self):
        sink = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                sink.bodies.append((self.path, self.rfile.read(n).decode()))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.server = ThreadingHTTPServer(("0.0.0.0", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    def records(self):
        """The log lines (each a JSON object) the monitor exported."""
        out = []
        for _, raw in self.bodies:
            for rl in json.loads(raw).get("resourceLogs", []):
                for sl in rl.get("scopeLogs", []):
                    for lr in sl.get("logRecords", []):
                        out.append(json.loads(lr["body"]["stringValue"]))
        return out
