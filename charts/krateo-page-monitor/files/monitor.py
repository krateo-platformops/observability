#!/usr/bin/env python3
"""krateo-page-monitor: an openly declared monitoring user that opens portal pages with a real browser.

It speaks the W3C WebDriver protocol over HTTP to the browser's driver (chromedriver itself, no Selenium Grid) on localhost and uses the Python
standard library only. What it does, in order:

  * keeps ONE browser session open and reuses it until it ends (one sign-in per session, not per round);
  * every `intervalSeconds` runs a ROUND: for each configured path a full load (the driver's URL command),
    waits until the page is ready, stays `staySeconds` more, then opens the next one; at the end of the
    round it waits `endWaitSeconds` so the browser can send its own telemetry, then opens a blank page;
  * signs in only on the portal's own sign-in page, when the portal sends the browser there, with the user
    name and password read from files (a Secret) at the moment of each sign-in; the form may be on an
    identity provider on another origin (signIn.formOrigin), reached by one click on signIn.startSelector, and
    the user name and the password are typed ONLY at that origin (compared directly before each field);
  * is READ ONLY: the only elements it ever clicks are the sign-in start button and the form's button, and it
    submits no other form;
  * writes its own result as one JSON line per page, per round and per sign-in event to stdout, and
    optionally the same lines as OTLP logs over HTTP.

The credentials are never written anywhere: not to a log line, an argument, an environment variable or an
error text (every text that leaves this process passes through scrub()).

Run:   python3 monitor.py [--config /scripts/config.json]
Probe: python3 monitor.py --healthcheck [--config ...]   exit 0 when the main loop ticked recently.
"""
import datetime
import hashlib
import http.client
import json
import os
import secrets
import signal
import sys
import time
import urllib.parse
import urllib.request

# Every text that leaves the process is scrubbed of these (the user name and the password once read).
_SECRETS = set()

# Driver error codes that mean the browser session is gone: a new one is started and the page tried once more.
SESSION_LOST = {"invalid session id", "no such window", "session not created", "disconnected", "connection"}

POLL_JS = """
var busySel = arguments[0], readySel = arguments[1];
try { performance.setResourceTimingBufferSize(100000); } catch (e) {}
var es = performance.getEntriesByType('resource'), last = 0;
for (var i = 0; i < es.length; i++) { var t = es[i].responseEnd || es[i].startTime; if (t > last) { last = t; } }
var nav = performance.getEntriesByType('navigation')[0];
return {state: document.readyState,
        busy: busySel ? !!document.querySelector(busySel) : false,
        ready: readySel ? !!document.querySelector(readySel) : true,
        idle: performance.now() - last,
        status: (nav && nav.responseStatus) ? nav.responseStatus : 0};
"""


def scrub(text, limit=200):
    s = str(text)
    for v in _SECRETS:
        if v:
            s = s.replace(v, "***")
    return s[:limit]


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Stop(BaseException):
    """SIGTERM: leave the loops, close the session, exit 0."""


def _on_term(signum, frame):
    raise Stop()


class Beat:
    """The main loop's heartbeat file; the liveness probe reads its modification time."""

    def __init__(self, path):
        self.path = path
        self.last = -10.0

    def tick(self):
        now = time.monotonic()
        if now - self.last < 1.0:
            return
        self.last = now
        try:
            with open(self.path, "a"):
                pass
            os.utime(self.path, None)
        except OSError:
            pass


def nap(beat, seconds):
    """Sleep in short steps so the heartbeat keeps ticking and SIGTERM is honoured."""
    end = time.monotonic() + seconds
    while True:
        beat.tick()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(1.0, left))


class SignInRefused(Exception):
    """The sign-in was not carried on: nothing was typed (unexpected_origin) or the page asks for more."""

    def __init__(self, code, detail=""):
        self.code, self.detail = code, detail
        super().__init__(code)


class WDError(Exception):
    def __init__(self, code, detail=""):
        self.code = code
        self.detail = scrub(detail)
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class Driver:
    """The few WebDriver commands this program needs."""

    def __init__(self, base, page_load_s):
        u = urllib.parse.urlsplit(base)
        self.host, self.port = u.hostname, u.port or 80
        self.sid = None
        self.page_load_s = page_load_s

    def call(self, method, path, body=None, timeout=60):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            payload = None if body is None else json.dumps(body)
            conn.request(method, path, body=payload, headers={"Content-Type": "application/json"} if payload else {})
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (OSError, http.client.HTTPException) as e:
            raise WDError("connection", type(e).__name__)
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            raise WDError("bad_response", f"http {status}")
        val = data.get("value") if isinstance(data, dict) else None
        if status >= 400 or (isinstance(val, dict) and "error" in val):
            err = val if isinstance(val, dict) else {}
            raise WDError(str(err.get("error", f"http_{status}")), str(err.get("message", "")))
        return val

    def ready(self):
        try:
            val = self.call("GET", "/status", timeout=5)
        except WDError:
            return False
        return isinstance(val, dict) and bool(val.get("ready"))

    def start(self, chrome_args, suffix, binary=""):
        opts = {"args": chrome_args}
        if binary:
            opts["binary"] = binary
        caps = {"capabilities": {"alwaysMatch": {
            "browserName": "chrome",
            "pageLoadStrategy": "normal",
            "unhandledPromptBehavior": "dismiss",
            "goog:chromeOptions": opts,
        }}}
        val = self.call("POST", "/session", caps, timeout=120)
        self.sid = val["sessionId"]
        self.call("POST", f"/session/{self.sid}/timeouts",
                  {"pageLoad": int(self.page_load_s * 1000), "script": 10000, "implicit": 0})
        # Say what this is in the user agent where the browser allows it; best effort, never fatal.
        try:
            ua = self.execute("return navigator.userAgent;")
            self.call("POST", f"/session/{self.sid}/goog/cdp/execute",
                      {"cmd": "Network.setUserAgentOverride", "params": {"userAgent": f"{ua} {suffix}"}})
        except WDError:
            pass

    def stop(self):
        sid, self.sid = self.sid, None
        if sid:
            try:
                self.call("DELETE", f"/session/{sid}", timeout=10)
            except WDError:
                pass

    def _s(self, tail):
        if not self.sid:
            raise WDError("invalid session id")
        return f"/session/{self.sid}{tail}"

    def navigate(self, url):
        self.call("POST", self._s("/url"), {"url": url}, timeout=self.page_load_s + 30)

    def current_url(self):
        return str(self.call("GET", self._s("/url"), timeout=20))

    def execute(self, script, args=None):
        return self.call("POST", self._s("/execute/sync"), {"script": script, "args": args or []}, timeout=30)

    def elements(self, css):
        found = self.call("POST", self._s("/elements"), {"using": "css selector", "value": css}, timeout=20)
        return [next(iter(e.values())) for e in found]

    def clear(self, el):
        self.call("POST", self._s(f"/element/{el}/clear"), {}, timeout=20)

    def keys(self, el, text):
        self.call("POST", self._s(f"/element/{el}/value"), {"text": text}, timeout=20)

    def click(self, el):
        self.call("POST", self._s(f"/element/{el}/click"), {}, timeout=self.page_load_s + 30)


class Monitor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.beat = Beat(cfg["heartbeatFile"])
        self.drv = Driver(cfg["webdriverUrl"], cfg["ready"]["timeoutSeconds"])
        u = urllib.parse.urlsplit(cfg["portalUrl"])
        self.origin = (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))
        self.base = f"{u.scheme}://{u.netloc}"
        # The ONLY origin at which the user name and the password may be typed (default: the portal's own).
        f = urllib.parse.urlsplit(cfg["signIn"]["formOrigin"] or cfg["portalUrl"])
        self.form_origin = (f.scheme, f.hostname, f.port or (443 if f.scheme == "https" else 80))
        # sign-in state
        self.failures = 0
        self.next_try = 0.0
        self.stopped = False
        self.failed_hash = None

    # ---- output ----------------------------------------------------------------------------------------

    def emit(self, event, **fields):
        rec = {"event": event, "time": now_iso()}
        rec.update(fields)
        line = scrub(json.dumps(rec, separators=(",", ":")), limit=100000)
        print(line, flush=True)
        self.otlp(rec, line)

    def otlp(self, rec, line):
        ep = self.cfg["otlp"]["endpoint"]
        if not ep:
            return
        url = ep if ep.rstrip("/").endswith("/v1/logs") else ep.rstrip("/") + "/v1/logs"
        body = {"resourceLogs": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": self.cfg["otlp"]["serviceName"]}}]},
            "scopeLogs": [{"scope": {"name": "krateo-page-monitor"}, "logRecords": [{
                "timeUnixNano": str(time.time_ns()),
                "severityText": "INFO",
                "body": {"stringValue": line},
                "attributes": [{"key": "event", "value": {"stringValue": rec["event"]}}],
            }]}],
        }]}
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:  # a missing collector never stops the monitor
            print(scrub(json.dumps({"event": "krateo.page.monitor.otlp", "result": "failed",
                                    "error": type(e).__name__})), flush=True)

    # ---- where the browser is --------------------------------------------------------------------------

    def origin_of(self, url):
        u = urllib.parse.urlsplit(url)
        return (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))

    def where(self, url):
        """portal | sign-in (the portal's sign-in page) | form (the form origin, when it is not the portal) | other."""
        o = self.origin_of(url)
        if o == self.origin:
            u = urllib.parse.urlsplit(url)
            sp = self.cfg["signIn"]["path"]
            return "sign-in" if (u.path == sp or u.path.rstrip("/") == sp.rstrip("/")) else "portal"
        if o == self.form_origin:
            return "form"
        return "other"

    def require_form_origin(self):
        """The most important rule: the user name and the password are typed at the form origin and nowhere else.
        Called directly before EACH of the two fields is typed, on the URL the browser has at that moment."""
        cur = self.drv.current_url()
        if self.origin_of(cur) != self.form_origin:  # FORM-ORIGIN-COMPARISON
            raise SignInRefused("unexpected_origin", "")

    def read_creds(self):
        si = self.cfg["signIn"]
        try:
            with open(si["userFile"], encoding="utf-8") as f:
                user = f.read().rstrip("\r\n")
            with open(si["passwordFile"], encoding="utf-8") as f:
                pw = f.read().rstrip("\r\n")
        except OSError:
            return None
        if not user or not pw:
            return None
        _SECRETS.update((user, pw))
        return user, pw

    @staticmethod
    def cred_hash(user, pw):
        return hashlib.sha256((user + "\0" + pw).encode()).hexdigest()

    def signin_state(self):
        if self.stopped:
            return "stopped"
        return "waiting" if self.failures else "ok"

    def blocked(self):
        """True while a sign-in must not be tried: in a waiting period, or stopped, with the same Secret."""
        if not self.failures:
            return False
        creds = self.read_creds()
        if creds and self.cred_hash(*creds) != self.failed_hash:
            return False  # the Secret changed: a fresh start
        return self.stopped or time.monotonic() < self.next_try

    def leave(self):
        """Nowhere: after a refused sign-in the browser is not left on a provider's page."""
        try:
            if self.drv.sid:
                self.drv.navigate("about:blank")
        except WDError:
            pass

    def ensure_signed_in(self):
        """None when signed in; otherwise the page's result: signed_out, unexpected_origin or sign_in_needs_attention."""
        creds = self.read_creds()
        if creds is None:
            self.emit("krateo.page.monitor.signin", result="no_credentials")
            return "signed_out"
        h = self.cred_hash(*creds)
        if self.failures and h != self.failed_hash:
            self.failures, self.stopped, self.next_try = 0, False, 0.0
            self.emit("krateo.page.monitor.signin", result="secret_changed")
        if self.stopped or time.monotonic() < self.next_try:
            return "signed_out"
        try:
            code, detail = self.do_sign_in(*creds)
        except SignInRefused as e:
            code, detail = e.code, e.detail
        except WDError as e:
            if e.code in SESSION_LOST:
                raise
            code, detail = "failed", e.code
        if code == "ok":
            self.failures, self.stopped = 0, False
            self.emit("krateo.page.monitor.signin", result="ok")
            return None
        self.leave()
        self.failures += 1
        self.failed_hash = h
        extra = {"path": detail} if code == "sign_in_needs_attention" else ({"reason": detail} if detail else {})
        waits = self.cfg["signIn"]["backoffMinutes"]
        if self.failures > len(waits):
            self.stopped = True
            self.emit("krateo.page.monitor.signin", result="stopped", attempts=self.failures, last=code, **extra,
                      message="no further sign-in is tried until the Secret changes")
        else:
            w = waits[self.failures - 1]
            self.next_try = time.monotonic() + w * 60
            self.emit("krateo.page.monitor.signin", result=code if code != "failed" else "failed", attempts=self.failures,
                      waitMinutes=w, **extra)
        return code if code in ("unexpected_origin", "sign_in_needs_attention") else "signed_out"

    def stable_on_portal(self):
        """The browser is back on the portal (not its sign-in page): wait until the page settled, so a callback that
        sets the session has finished before the wanted page is opened."""
        last = None
        for _ in range(40):
            nap(self.beat, 0.5)
            cur = self.drv.current_url()
            if self.where(cur) != "portal":
                return False
            done = self.drv.execute("return document.readyState;") == "complete"
            if done and cur == last:
                return True
            last = cur
        return True

    def do_sign_in(self, user, pw):
        """Signs in through the portal's sign-in page. Returns (code, detail): ok, failed, unexpected_origin or
        sign_in_needs_attention. The portal's page may lead (signIn.startSelector, the second and last thing this program
        ever clicks) to an identity provider on the form origin and back; its form may take the user name on one page and
        the password on the next. During the sign-in the browser is on the portal or on the form origin, nowhere else."""
        si = self.cfg["signIn"]
        sel = si["selectors"]
        d = self.drv
        deadline = time.monotonic() + si["timeoutSeconds"]
        clicked_start = typed_user = typed_pw = submitted = False
        bare = 0
        while time.monotonic() < deadline:
            nap(self.beat, 0.5)
            where = self.where(d.current_url())
            if where == "other":  # ORIGIN-GUARD-IN-LOOP
                raise SignInRefused("unexpected_origin", "")
            if where == "portal":
                return ("ok", None) if self.stable_on_portal() else ("failed", "left_the_portal")
            has_u = bool(d.elements(sel["user"]))
            has_p = bool(d.elements(sel["password"]))
            if where == "sign-in" and si["startSelector"] and not clicked_start and not (has_u or has_p):
                start = d.elements(si["startSelector"])
                if start:
                    d.click(start[0])
                    clicked_start = True
                    continue
            if has_u or has_p:
                bare = 0
                if typed_pw or (typed_user and has_u and not has_p):
                    return "failed", "rejected"
                if has_u and not typed_user:
                    self.require_form_origin()
                    d.clear(d.elements(sel["user"])[0])
                    d.keys(d.elements(sel["user"])[0], user)
                    typed_user = True
                if has_p:
                    self.require_form_origin()
                    d.clear(d.elements(sel["password"])[0])
                    d.keys(d.elements(sel["password"])[0], pw)
                    typed_pw = True
                button = d.elements(sel["button"])
                if not button:
                    return "failed", "button_not_found"
                d.click(button[0])
                submitted = True
                continue
            # no field on this page
            if submitted and d.execute("return document.readyState;") == "complete":
                bare += 1
                if bare >= 3:
                    # An extra page after the sign-in (terms, a new password, a second factor) is never filled in: its
                    # path is reported, nothing of its content.
                    return "sign_in_needs_attention", urllib.parse.urlsplit(d.current_url()).path
        return "failed", "timeout"

    def load(self, url, t0_holder):
        t0_holder[0] = time.monotonic()
        try:
            self.drv.navigate(url)
        except WDError as e:
            if e.code == "timeout":
                return "timeout", None
            if e.code in SESSION_LOST:
                raise
            return "error", e.code
        return None, None

    def visit_once(self, page):
        cfg = self.cfg
        url = self.base + page["path"]
        t0 = [0.0]
        res, detail = self.load(url, t0)
        ms = lambda: int((time.monotonic() - t0[0]) * 1000)
        if res:
            return res, ms(), detail
        signed_in_here = False
        while True:
            where = self.where(self.drv.current_url())
            if where in ("other", "form"):
                return "error", ms(), "other_origin"
            if where == "sign-in" and page["path"].split("?")[0].rstrip("/") != cfg["signIn"]["path"].rstrip("/"):
                if signed_in_here:
                    return "signed_out", ms(), "sign-in page again after a sign-in"
                refused = self.ensure_signed_in()
                if refused:
                    return refused, ms(), self.signin_state()
                signed_in_here = True
                res, detail = self.load(url, t0)
                if res:
                    return res, ms(), detail
                continue
            break
        rd = cfg["ready"]
        deadline = t0[0] + rd["timeoutSeconds"]
        while True:
            self.beat.tick()
            try:
                p = self.drv.execute(POLL_JS, [rd["busySelector"], rd["readySelector"]])
            except WDError as e:
                if e.code in SESSION_LOST:
                    raise
                return "error", ms(), e.code
            if p.get("status", 0) >= 400:
                return "error", ms(), f"http_{p['status']}"
            if (p.get("state") == "complete" and not p.get("busy") and p.get("ready")
                    and p.get("idle", 0) >= rd["quietSeconds"] * 1000):
                dur = ms()
                nap(self.beat, page.get("stay", cfg["staySeconds"]))
                return "ready", dur, None
            if time.monotonic() >= deadline:
                return "timeout", ms(), None
            nap(self.beat, 0.5)

    def visit(self, page):
        for attempt in (1, 2):
            try:
                if not self.drv.sid:
                    self.drv.start(self.cfg["chromeArgs"], self.cfg["userAgentSuffix"], self.cfg.get("chromeBinary", ""))
                return self.visit_once(page)
            except WDError as e:
                if e.code in SESSION_LOST and attempt == 1:
                    self.emit("krateo.page.monitor.session", result="lost", reason=e.code)
                    self.drv.sid = None
                    continue
                return "error", 0, e.code
        return "error", 0, "session"

    # ---- one round -------------------------------------------------------------------------------------

    def run_round(self):
        cfg = self.cfg
        rid = f"{int(time.time())}-{secrets.token_hex(3)}"
        started = time.monotonic()
        pages = cfg["pages"]
        ready = 0
        opened = False
        if self.blocked():
            for p in pages:
                self.emit("krateo.page.monitor.page", round=rid, path=p["path"], result="signed_out", durationMs=0,
                          signIn=self.signin_state())
        else:
            for p in pages:
                result, dur, detail = self.visit(p)
                opened = True
                extra = {"detail": detail} if detail else {}
                self.emit("krateo.page.monitor.page", round=rid, path=p["path"], result=result, durationMs=dur, **extra)
                ready += result == "ready"
            if opened:
                # Leaving a page early makes the portal's own measurement count it as abandoned.
                nap(self.beat, cfg["endWaitSeconds"])
                try:
                    if self.drv.sid:
                        self.drv.navigate("about:blank")
                except WDError:
                    pass
        self.emit("krateo.page.monitor.round", round=rid, pages=len(pages), ready=ready, failed=len(pages) - ready,
                  durationMs=int((time.monotonic() - started) * 1000), signIn=self.signin_state())

    def run(self):
        self.beat.tick()
        while not self.drv.ready():
            nap(self.beat, 2)
        next_start = time.monotonic()
        try:
            while True:
                while time.monotonic() < next_start:
                    nap(self.beat, min(5.0, next_start - time.monotonic()))
                start = time.monotonic()
                self.run_round()
                # A round never overlaps with the next: when it ran long, the next one starts right after it.
                next_start = max(start + self.cfg["intervalSeconds"], time.monotonic())
        finally:
            self.drv.stop()


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def healthcheck(cfg):
    try:
        age = time.time() - os.stat(cfg["heartbeatFile"]).st_mtime
    except OSError:
        return 1
    return 0 if age <= cfg["livenessMaxStaleSeconds"] else 1


def main(argv):
    path = "/scripts/config.json"
    if "--config" in argv:
        path = argv[argv.index("--config") + 1]
    cfg = load_config(path)
    if "--healthcheck" in argv:
        return healthcheck(cfg)
    signal.signal(signal.SIGTERM, _on_term)
    print(json.dumps({"event": "krateo.page.monitor.start", "time": now_iso(), "pages": len(cfg["pages"]),
                      "intervalSeconds": cfg["intervalSeconds"], "chart": cfg["chartVersion"]}), flush=True)
    try:
        Monitor(cfg).run()
    except Stop:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
