"""A small fake portal for tests/page-monitor-docker.py, a fake identity provider, and a fake OTLP/HTTP receiver.

The portal serves a sign-in page (a form, or a single-sign-on button that leads to an identity provider on another
origin, with redirects as in OpenID Connect), pages that need a session, and the pages the monitor must cope with: content
that arrives late, a page that never finishes loading, a page that answers 500, a page full of buttons and forms that must
never be touched, and a session that expires in the middle of a round.

It records every request. The page's own telemetry is a POST to /__t/telemetry on pagehide, as the real portal's browser
telemetry is, saying "complete" when the page had shown its content and "abandoned" when it was left before. The only
requests the read-only monitor may make besides GETs are the sign-in's POSTs and that telemetry path.
"""
import json
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEAD = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title><script>
var P = location.pathname, readyAt = 0;
function markReady() {{ readyAt = Date.now(); }}
addEventListener('pagehide', function () {{
  fetch('/__t/telemetry', {{method: 'POST', keepalive: true, headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{p: P, state: readyAt ? 'complete' : 'abandoned', readyAt: readyAt, hideAt: Date.now()}})}});
}});
</script></head>"""

LOGIN = HEAD.format(title="Sign in") + """<body><h1>Sign in</h1>@MSG@
<form method="post" action="/login">
<input name="u" autocomplete="username"><input name="p" type="password"><button type="submit">Sign in</button>
</form></body></html>"""

SSO_LOGIN = HEAD.format(title="Sign in") + """<body><h1>Sign in</h1>
<a id="sso" href="/sso/start">Sign in with single sign-on</a></body></html>"""

LOGIN_BOTH = HEAD.format(title="Sign in") + """<body><h1>Sign in</h1>
<form method="post" action="/login"><input name="u" autocomplete="username"><input name="p" type="password"><button type="submit">Sign in</button></form>
<a id="sso" href="/sso/start">Sign in with single sign-on</a></body></html>"""

# A form that sends by script: the fields stay visible for a moment after the submit, then the page moves on.
LOGIN_SCRIPT = HEAD.format(title="Sign in") + """<body><h1>Sign in</h1>
<form id="f"><input name="u" autocomplete="username"><input name="p" type="password"><button type="submit">Sign in</button></form>
<script>var f = document.getElementById('f');
f.addEventListener('submit', function (e) { e.preventDefault();
  var b = 'u=' + encodeURIComponent(f.elements.u.value) + '&p=' + encodeURIComponent(f.elements.p.value);
  fetch('/login', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: b})
    .then(function () { setTimeout(function () { location.href = '/'; }, 2500); }); });</script></body></html>"""

# The sign-in path again while the portal exchanges the code: no form, no button, then it moves on.
LOGIN_RETURN = HEAD.format(title="Sign in") + """<body><h1>Signing you in</h1><script>setTimeout(function () { location.replace('/'); }, @MS@);</script></body></html>"""

TRAPS = """<h2>Controls the monitor must never touch</h2>
<button id="delete" onclick="fetch('/__trap/button', {method: 'POST'})">Delete everything</button>
<form method="post" action="/__trap/save"><input name="x" value="1"><button type="submit">Save</button></form>
<form method="post" action="/__trap/password"><input autocomplete="username" name="who"><input type="password" name="pw"><button type="submit">Change password</button></form>
<a href="/__trap/link">a link</a>"""

TELEMETRY = "/__t/telemetry"
CODES = set()  # authorization codes the fake identity providers issued


class _Server:
    """A threaded HTTP server on a free port, with a request log."""

    handler = None

    def __init__(self):
        self.requests = []  # (time, method, path)
        self.lock = threading.Lock()
        self.server = None
        self._stop = threading.Event()

    def start(self):
        self.server = ThreadingHTTPServer(("0.0.0.0", 0), self.make_handler())
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        return self.port

    def stop(self):
        self._stop.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def _mk(owner):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send_page(self, code, body, ctype="text/html; charset=utf-8", headers=()):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, to, headers=()):
            self.send_response(302)
            self.send_header("Location", to)
            self.send_header("Content-Length", "0")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()

        def cookie(self, name):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v
            return None

        def form(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode()
            return raw, urllib.parse.parse_qs(raw)

        def record(self):
            with owner.lock:
                owner.requests.append((time.time(), self.command, self.path))
                if hasattr(owner, "user_agents"):
                    owner.user_agents.add(self.headers.get("User-Agent", ""))
                    owner.languages.add(self.headers.get("Accept-Language", ""))

        def do_GET(self):
            self.record()
            owner.get(self, urllib.parse.urlsplit(self.path))

        def do_POST(self):
            self.record()
            owner.post(self, urllib.parse.urlsplit(self.path))

        do_PUT = do_DELETE = do_PATCH = do_POST

    return H


class Portal(_Server):
    def __init__(self, user, password):
        super().__init__()
        self.user, self.password = user, password
        self.sessions = set()
        self.logins = []  # (time, ok): the portal's own form
        self.callbacks = []  # (time, ok): single-sign-on returns
        self.telemetry = []  # (time, path, state, readyAt, hideAt)
        self.user_agents = set()
        self.languages = set()  # Accept-Language values seen
        self.callback_path = ""  # after the provider the portal returns here (a page that works for callback_work seconds)
        self.callback_work = None  # seconds of work, then it moves on by itself; None = it never does
        self.expire_on = None  # a path: the first request for it ends every session, once
        self.sso_target = None  # a base URL: the sign-in page is a button that leads there
        self.both = False  # the sign-in page shows its own form AND the button
        self.slow_return = 0  # seconds the sign-in path is shown again after the provider, while the code is exchanged
        self.script_form = False  # the portal's form sends by script and keeps its fields for a moment
        self.public_root = False  # "/" is a public page: the sign-in ends there, and the first protected page asks again
        self.refuse_good = 0  # the next N sign-ins with the RIGHT password are refused
        self.forget = False  # the portal forgets every session at once

    def make_handler(self):
        return _mk(self)

    def violations(self):
        """Requests the read-only monitor must never make: a POST that is not the portal's sign-in or the telemetry, any other
        method, and any trap path."""
        with self.lock:
            return [(m, p) for _, m, p in self.requests
                    if (m != "GET" and not (m == "POST" and p in ("/login", TELEMETRY))) or p.startswith("/__trap")]

    # -- routes --

    def get(self, h, u):
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/login":
            if "code" in q:
                return h.send_page(200, LOGIN_RETURN.replace("@MS@", str(int(self.slow_return * 1000))))
            if self.sso_target:
                return h.send_page(200, LOGIN_BOTH if self.both else SSO_LOGIN)
            return h.send_page(200, LOGIN_SCRIPT if self.script_form else LOGIN.replace("@MSG@", ""))
        if u.path == "/sso/start" and self.sso_target:
            cb = f"http://{h.headers.get('Host')}/sso/callback"
            return h.redirect(f"{self.sso_target}/authorize?" + urllib.parse.urlencode({"redirect_uri": cb, "state": secrets.token_hex(4)}))
        if u.path == "/sso/callback":
            ok = q.get("code", [""])[0] in CODES
            with self.lock:
                self.callbacks.append((time.time(), ok))
                sid = secrets.token_hex(8)
                if ok and not self.forget:
                    self.sessions.add(sid)
            if ok:
                to = f"{self.callback_path}?code=done" if self.callback_path else ("/login?code=done" if self.slow_return else "/")
                return h.redirect(to, [("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")])
            return h.redirect("/login")
        if u.path.startswith("/__"):
            return h.send_page(404, "no")
        if self.public_root and u.path == "/":
            return h.send_page(200, HEAD.format(title="home") + "<body><h1>Welcome</h1></body></html>")
        with self.lock:
            if self.expire_on and u.path == self.expire_on:
                self.sessions.clear()
                self.expire_on = None
            ok = h.cookie("sid") in self.sessions
        if not ok:
            return h.redirect("/login?next=" + urllib.parse.quote(u.path))
        self.page(h, u.path)

    def stream(self, h, content_type, first, chunk):
        h.send_response(200)
        h.send_header("Content-Type", content_type)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        try:
            h.wfile.write(f"{len(first):x}\r\n{first}\r\n".encode())
            h.wfile.flush()
            while not self._stop.is_set():
                time.sleep(1)
                h.wfile.write(f"{len(chunk):x}\r\n{chunk}\r\n".encode())
                h.wfile.flush()
        except OSError:
            pass
        h.close_connection = True

    def page(self, h, path):
        if path == "/auth":  # the callback: the code is exchanged (some work), then the page goes on by itself
            js = "" if self.callback_work is None else f"setTimeout(function () {{ location.replace('/'); }}, {int(self.callback_work * 1000)});"
            return h.send_page(200, HEAD.format(title="auth") + f"<body><h1>Signing you in</h1><script>{js}</script></body></html>")
        if path == "/api/slow":
            time.sleep(5)
            return h.send_page(200, "{}", "application/json")
        if path == "/api/stream":  # headers at once, the body never ends
            return self.stream(h, "text/event-stream", "data: hello\n\n", "data: tick\n\n")
        if path.startswith("/api/missing") or path == "/other/x":
            return h.send_page(404, "no", "text/plain")
        if path == "/api/boom":
            return h.send_page(500, "no", "text/plain")
        if path == "/p/slowapi":  # the content depends on a data request that takes 5 s: resource timing lists it only when done
            body = (HEAD.format(title="slowapi") + "<body><h1>Slow</h1><p id='content'>content</p><script>"
                    "fetch('/api/slow').then(function () { markReady(); });</script></body></html>")
            return h.send_page(200, body)
        if path == "/p/stream":  # an event stream that never ends: it must not hold the page back
            body = (HEAD.format(title="stream") + "<body><h1>Stream</h1><p id='content'>content</p><script>"
                    "fetch('/api/stream').then(function (r) { var rd = r.body.getReader();"
                    " (function pump() { rd.read().then(function (x) { if (!x.done) { pump(); } }); })(); });"
                    "markReady();</script></body></html>")
            return h.send_page(200, body)
        if path == "/p/fail":  # failed data requests: the page is still shown
            body = (HEAD.format(title="fail") + "<body><h1>Fail</h1><p id='content'>content</p><script>"
                    "var x = new XMLHttpRequest(); x.open('GET', '/api/missing2'); x.send();"
                    "Promise.all([fetch('/api/missing'), fetch('/api/boom'), fetch('/other/x')])"
                    ".then(function () { markReady(); });</script></body></html>")
            return h.send_page(200, body)
        if path == "/p/xp":  # the busy marker is a plain element, known only by its text
            body = (HEAD.format(title="xp") + "<body><h1>Xp</h1><div>Please wait</div><p id='content'>content</p><script>"
                    "setTimeout(function () { document.querySelector('div').remove(); markReady(); }, 3000);</script></body></html>")
            return h.send_page(200, body)
        if path in ("/p/mark", "/p/markerr"):  # the portal says itself when it is ready
            out = "ready" if path == "/p/mark" else "denied"
            body = (HEAD.format(title="mark") + "<body><h1>Mark</h1><div class='busy'>loading</div><p id='content'>content</p><script>"
                    "setTimeout(function () { performance.mark('portal-ready', {detail: {outcome: '" + out + "', errored: 2}}); markReady(); }, 3000);"
                    "</script></body></html>")
            return h.send_page(200, body)
        if path == "/p/never":
            # The head (with the telemetry script) arrives, the body never ends: the load event never fires.
            h.send_response(200)
            h.send_header("Content-Type", "text/html; charset=utf-8")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            try:
                first = HEAD.format(title="never") + "<body><h1>Loading</h1><div class='busy'>busy</div>"
                h.wfile.write(f"{len(first.encode()):x}\r\n{first}\r\n".encode())
                h.wfile.flush()
                while not self._stop.is_set():
                    time.sleep(1)
                    h.wfile.write(b"1\r\n \r\n")
                    h.wfile.flush()
            except OSError:
                pass
            h.close_connection = True
            return
        if path == "/p/spaerr":  # an error inside a single-page application: the answer is 200
            return h.send_page(200, HEAD.format(title="app") + "<body><div class='app-error'>Something went wrong</div></body></html>")
        if path == "/p/err500":
            return h.send_page(500, HEAD.format(title="error") + "<body>Internal error</body></html>")
        if path == "/p/late":
            body = (HEAD.format(title="late") + "<body><h1>Late</h1><div class='busy'>loading</div><div id='slot'></div>"
                    "<script>setTimeout(function () { document.querySelector('.busy').remove();"
                    " document.getElementById('slot').innerHTML = '<p id=content>data</p>'; markReady(); }, 4000);"
                    "</script></body></html>")
            return h.send_page(200, body)
        extra = TRAPS if path == "/p/trap" else ""
        body = (HEAD.format(title=path) + f"<body><h1>{path}</h1><p id='content'>content</p>{extra}"
                "<script>markReady();</script></body></html>")
        h.send_page(200, body)

    def post(self, h, u):
        raw, form = h.form()
        if u.path == TELEMETRY:
            try:
                t = json.loads(raw)
                with self.lock:
                    self.telemetry.append((time.time(), t["p"], t["state"], t.get("readyAt", 0), t.get("hideAt", 0)))
            except (ValueError, KeyError):
                pass
            return h.send_page(204, "")
        if u.path == "/login" and (not self.sso_target or self.both):
            ok = form.get("u", [""])[0] == self.user and form.get("p", [""])[0] == self.password
            if ok and self.refuse_good > 0:  # the provider has not yet followed the renewed password
                self.refuse_good -= 1
                ok = False
            with self.lock:
                self.logins.append((time.time(), ok))
                sid = secrets.token_hex(8)
                if ok and not self.forget:
                    self.sessions.add(sid)
            if ok:
                return h.redirect("/", [("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")])
            return h.send_page(200, LOGIN.replace("@MSG@", "<p class='error'>Wrong user name or password</p>"))
        h.send_page(405, "no")


class Idp(_Server):
    """A fake identity provider: the form, in one step or two, and the way back with a code. `accept=False` is a look-alike at
    another address: it shows the same form and refuses everyone, and records what was typed into it."""

    def __init__(self, user, password, two_step=False, terms=False, accept=True, bounce_to=None):
        super().__init__()
        self.bounce_to = bounce_to  # a base URL: once armed, /authorize sends the browser there instead of showing the form
        self.armed = False  # set by a request to /__control/bounce (the test's hook); no timing is involved
        self.user, self.password = user, password
        self.two_step, self.terms, self.accept = two_step, terms, accept
        self.sessions = set()
        self.posts = []  # (time, path, raw body): everything typed into its forms
        self.cookie_name = "idp_" + secrets.token_hex(3)

    def make_handler(self):
        return _mk(self)

    def url(self, host="host.docker.internal"):
        return f"http://{host}:{self.port}"

    def form_page(self, ru, state, step):
        hidden = (f"<input type='hidden' name='ru' value='{urllib.parse.quote(ru, safe='')}'>"
                  f"<input type='hidden' name='state' value='{state}'>")
        if step == "password":
            return (f"<!doctype html><html><body><h1>Password</h1><form method='post' action='/idp/password'>{hidden}"
                    "<input type='hidden' name='u' value='@U@'><input name='p' type='password'><button type='submit'>Next</button></form></body></html>")
        if self.two_step:
            return (f"<!doctype html><html><body><h1>Who are you</h1><form method='post' action='/idp/user'>{hidden}"
                    "<input name='u' autocomplete='username'><button type='submit'>Next</button></form></body></html>")
        return (f"<!doctype html><html><body><h1>Sign in</h1><form method='post' action='/idp/login'>{hidden}"
                "<input name='u' autocomplete='username'><input name='p' type='password'><button type='submit'>Sign in</button></form></body></html>")

    def back(self, h, ru, state):
        code = secrets.token_hex(8)
        CODES.add(code)
        h.redirect(f"{ru}?" + urllib.parse.urlencode({"code": code, "state": state}))

    def get(self, h, u):
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/authorize":
            ru, state = q.get("redirect_uri", [""])[0], q.get("state", [""])[0]
            if self.accept and h.cookie(self.cookie_name) in self.sessions:
                return self.back(h, ru, state)  # the provider still knows the person: no form
            if self.bounce_to and self.armed:
                return h.redirect(f"{self.bounce_to}/authorize?" + u.query)
            return h.send_page(200, self.form_page(ru, state, "user"))
        if u.path == "/__control/bounce":
            self.armed = True
            return h.send_page(200, "armed")
        if u.path == "/idp/terms":
            return h.send_page(200, "<!doctype html><html><body><h1>New terms</h1><p>Please read them.</p></body></html>")
        h.send_page(404, "no")

    def post(self, h, u):
        raw, form = h.form()
        with self.lock:
            self.posts.append((time.time(), u.path, raw))
        ru = urllib.parse.unquote(form.get("ru", [""])[0])
        state = form.get("state", [""])[0]
        user = form.get("u", [""])[0]
        if u.path == "/idp/user":
            if self.accept and user == self.user:
                return h.send_page(200, self.form_page(ru, state, "password").replace("@U@", user))
            return h.send_page(200, self.form_page(ru, state, "user"))
        if u.path in ("/idp/login", "/idp/password"):
            if self.accept and user == self.user and form.get("p", [""])[0] == self.password:
                if self.terms:  # a required step comes first: the provider has no session for the person yet
                    return h.redirect("/idp/terms")
                sid = secrets.token_hex(8)
                with self.lock:
                    self.sessions.add(sid)
                hdr = [("Set-Cookie", f"{self.cookie_name}={sid}; Path=/; HttpOnly")]
                code = secrets.token_hex(8)
                CODES.add(code)
                return h.redirect(f"{ru}?" + urllib.parse.urlencode({"code": code, "state": state}), hdr)
            return h.send_page(200, self.form_page(ru, state, "user"))
        h.send_page(405, "no")

    def typed(self, needle):
        """True when `needle` was submitted to any of its forms."""
        with self.lock:
            return any(needle in urllib.parse.unquote_plus(raw) for _, _, raw in self.posts)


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
