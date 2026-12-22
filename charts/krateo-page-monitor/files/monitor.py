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
import re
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
# Driver errors that are only a page changing under the script: during a sign-in the loop goes on until its time limit.
TRANSIENT = {"stale element reference", "element not interactable", "element click intercepted", "no such element",
             "no such frame", "javascript error", "unknown error"}

# Counts the page's OPEN data requests (fetch and XMLHttpRequest), which the browser's resource timing does not list until they have
# finished: a request that takes 4 s is invisible there, "two quiet seconds" are reached, and the page would be left early. It is
# installed before the page's own scripts (Page.addScriptToEvaluateOnNewDocument) and changes neither arguments nor results. A request
# counts as open from the call until the HEADERS of the answer are there (or it fails), so a stream that never ends does not block.
# It also counts the answers with a status of 400 or more, by status, for the portal's own origin (optionally only paths holding a
# given text).
WRAP_JS = """
(function () {
  if (window.__pm) { return; }
  var cfg = __PM_CFG__;
  var pm = window.__pm = {open: 0, lastChange: performance.now(), failed: {}, failedN: 0};
  function change(d) { pm.open += d; pm.lastChange = performance.now(); }
  function rec(status, url) {
    try {
      if (!(status >= 400)) { return; }
      var u = new URL(url, location.href);
      if (u.origin !== location.origin) { return; }
      if (cfg.path && u.pathname.indexOf(cfg.path) < 0) { return; }
      pm.failed[status] = (pm.failed[status] || 0) + 1;
      pm.failedN += 1;
    } catch (e) {}
  }
  var of = window.fetch;
  if (of) {
    window.fetch = function () {
      var c = {v: true}, url = '';
      try { url = (arguments[0] && arguments[0].url) || String(arguments[0]); } catch (e) {}
      change(1);
      function done() { if (c.v) { c.v = false; change(-1); } }
      var p;
      try { p = of.apply(this, arguments); } catch (e) { done(); throw e; }
      p.then(function (r) { done(); rec(r.status, url); }, function () { done(); });
      return p;
    };
  }
  var xo = XMLHttpRequest.prototype.open, xs = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { try { this.__pmUrl = String(u); } catch (e) {} return xo.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function () {
    var x = this, c = {v: true};
    change(1);
    function done() { if (c.v) { c.v = false; change(-1); } }
    x.addEventListener('readystatechange', function () { if (x.readyState >= 2 && c.v) { done(); rec(x.status, x.__pmUrl || ''); } });
    x.addEventListener('error', done); x.addEventListener('abort', done); x.addEventListener('timeout', done);
    return xs.apply(this, arguments);
  };
})();
"""

POLL_JS = """
var busySel = arguments[0], readySel = arguments[1], errSel = arguments[2], markName = arguments[3];
function q(s) {
  if (!s) { return null; }
  if (s.indexOf('xpath=') === 0) { return document.evaluate(s.slice(6), document, null, 9, null).singleNodeValue; }
  return document.querySelector(s);
}
try { performance.setResourceTimingBufferSize(100000); } catch (e) {}
var es = performance.getEntriesByType('resource'), last = 0;
for (var i = 0; i < es.length; i++) { var t = es[i].responseEnd || es[i].startTime; if (t > last) { last = t; } }
var nav = performance.getEntriesByType('navigation')[0];
var pm = window.__pm, mark = null;
if (markName) {
  var ms = performance.getEntriesByName(markName, 'mark');
  if (ms.length) {
    var m = ms[ms.length - 1], d = m.detail;
    mark = {t: m.startTime, outcome: (d && typeof d.outcome === 'string') ? d.outcome : null,
            errored: (d && typeof d.errored === 'number') ? d.errored : null};
  }
}
return {state: document.readyState,
        busy: !!q(busySel),
        ready: readySel ? !!q(readySel) : true,
        error: errSel ? !!q(errSel) : false,
        idle: performance.now() - last,
        status: (nav && nav.responseStatus) ? nav.responseStatus : 0,
        open: pm ? pm.open : -1,
        openIdle: pm ? performance.now() - pm.lastChange : -1,
        mark: mark};
"""

FAILED_JS = "var pm = window.__pm; return pm ? {n: pm.failedN, by: pm.failed} : null;"


def scrub(text, limit=200):
    s = str(text)
    for v in _SECRETS:
        if v:
            # the raw value, and the forms it takes inside a JSON line (quotes and non-ASCII characters escaped)
            for form in (v, json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]):
                if form:
                    s = s.replace(form, "***")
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
        self.counter = False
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
        # A WebDriver error is an answer of 4xx/5xx; a script's own result may well hold a key called "error".
        if status >= 400:
            err = val if isinstance(val, dict) else {}
            raise WDError(str(err.get("error", f"http_{status}")), str(err.get("message", "")))
        return val

    def ready(self):
        try:
            val = self.call("GET", "/status", timeout=5)
        except WDError:
            return False
        return isinstance(val, dict) and bool(val.get("ready"))

    def start(self, chrome_args, suffix, binary="", lang="", wrap=""):
        opts = {"args": chrome_args}
        if binary:
            opts["binary"] = binary
        if lang:
            opts["prefs"] = {"intl.accept_languages": lang}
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
        if suffix:
            try:
                ua = self.execute("return navigator.userAgent;")
                self.call("POST", f"/session/{self.sid}/goog/cdp/execute",
                          {"cmd": "Network.setUserAgentOverride", "params": {"userAgent": f"{ua} {suffix}"}})
            except WDError:
                pass
        # The counter of open requests, before the first page's own scripts; without it the rule is the resource timing alone.
        self.counter = False
        if wrap:
            try:
                self.call("POST", f"/session/{self.sid}/goog/cdp/execute",
                          {"cmd": "Page.addScriptToEvaluateOnNewDocument", "params": {"source": wrap}})
                self.counter = True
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

    def elements(self, sel):
        """Elements by a CSS selector, or by XPath when the selector starts with "xpath=" (a button known only by its name)."""
        using, value = ("xpath", sel[6:]) if sel.startswith("xpath=") else ("css selector", sel)
        found = self.call("POST", self._s("/elements"), {"using": using, "value": value}, timeout=20)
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
        self.cur_hash = None
        self.counter_warned = False
        self.extra = {}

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
        """portal | sign-in (the portal's sign-in page) | callback (its code-exchange path) | form (the form origin, when it
        is not the portal) | other."""
        o = self.origin_of(url)
        if o == self.origin:
            u = urllib.parse.urlsplit(url)
            sp = self.cfg["signIn"]["path"]
            if u.path == sp or u.path.rstrip("/") == sp.rstrip("/"):
                return "sign-in"
            cb = self.cfg["signIn"].get("callbackPath", "")
            if cb and (u.path == cb or u.path.startswith(cb.rstrip("/") + "/")):
                return "callback"  # the portal's own path where the provider's code is exchanged
            return "portal"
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
        """ok | waiting (in one of the backoffMinutes waits) | slow_retry (the waits are used up; one try every
        retryAfterMinutes) | stopped (no more tries until the Secret changes)."""
        if self.stopped:
            return "stopped"
        if self.failures > len(self.cfg["signIn"]["backoffMinutes"]):
            return "slow_retry"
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
        """None when the sign-in went through; otherwise the page's result: signed_out, unexpected_origin or
        sign_in_needs_attention. A sign-in that went through is only believed once a page of the portal has loaded
        (confirm_signed_in); until then the failures stay."""
        creds = self.read_creds()
        if creds is None:
            self.emit("krateo.page.monitor.signin", result="no_credentials")
            return "signed_out"
        h = self.cred_hash(*creds)
        self.cur_hash = h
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
            self.emit("krateo.page.monitor.signin", result="ok")
            return None
        return self.fail_sign_in(code, detail)

    def fail_sign_in(self, code, detail):
        """One failed sign-in: the browser leaves the provider's page, the waits apply, and after the last one a try every
        signIn.retryAfterMinutes (0 = none until the Secret changes). Returns the page's result."""
        self.leave()
        self.failures += 1
        self.failed_hash = self.cur_hash
        extra = {"path": detail} if code == "sign_in_needs_attention" else ({"reason": detail} if detail else {})
        waits = self.cfg["signIn"]["backoffMinutes"]
        slow = self.cfg["signIn"].get("retryAfterMinutes", 0)
        if self.failures > len(waits) and slow > 0:
            # The account's password renews itself and the provider may follow later: one try per step, never several in a
            # round (next_try is in the future for the rest of the round), and a changed Secret is tried at once.
            self.next_try = time.monotonic() + slow * 60
            self.emit("krateo.page.monitor.signin", result="slow_retry", attempts=self.failures, last=code, waitMinutes=slow, **extra,
                      message="the waits are used up: one more try every retryAfterMinutes, until it works or the Secret changes")
        elif self.failures > len(waits):
            self.stopped = True
            self.emit("krateo.page.monitor.signin", result="stopped", attempts=self.failures, last=code, **extra,
                      message="no further sign-in is tried until the Secret changes")
        else:
            w = waits[self.failures - 1]
            self.next_try = time.monotonic() + w * 60
            self.emit("krateo.page.monitor.signin", result=code, attempts=self.failures, waitMinutes=w, **extra)
        return code if code in ("unexpected_origin", "sign_in_needs_attention") else "signed_out"

    def confirm_signed_in(self):
        """A page of the portal loaded after a sign-in: it is real."""
        if self.failures or self.stopped:
            self.failures, self.stopped, self.next_try = 0, False, 0.0

    def stable_on_portal(self):
        """The browser is back on the portal (not its sign-in page): wait until the page settled, so a callback that
        sets the session has finished before the wanted page is opened."""
        last = None
        for _ in range(40):
            nap(self.beat, 0.5)
            cur = self.drv.current_url()
            w = self.where(cur)
            if w == "callback":
                last = None
                continue
            if w != "portal":
                return False
            done = self.drv.execute("return document.readyState;") == "complete"
            if done and cur == last:
                return True
            last = cur
        return True

    def type_into(self, el, text):
        """Types into an element that was looked up FIRST. The origin is compared after the lookup and directly before
        the clear and again before the typing: if the page changed in between, the driver answers "stale element
        reference" and nothing is typed."""
        self.require_form_origin()
        self.drv.clear(el)
        self.require_form_origin()
        self.drv.keys(el, text)

    def do_sign_in(self, user, pw):
        """Signs in through the portal's sign-in page. Returns (code, detail): ok, failed, unexpected_origin or
        sign_in_needs_attention. The portal's page may lead (signIn.startSelector, the second and last thing this program
        ever clicks) to an identity provider on the form origin and back; its form may take the user name on one page and
        the password on the next. During the sign-in the browser is on the portal or on the form origin, nowhere else.
        With a form origin that is not the portal's, fields on the portal's own sign-in page are ignored: there only the
        start button counts, and the sign-in page seen again after the provider means "wait"."""
        si = self.cfg["signIn"]
        sel = si["selectors"]
        d = self.drv
        foreign = self.form_origin != self.origin
        deadline = time.monotonic() + si["timeoutSeconds"]
        clicked_start = typed_user = typed_pw = pending_click = in_cb = False
        last_submit = None
        bare_url, bare_since = None, 0.0
        while time.monotonic() < deadline:
            nap(self.beat, 0.5)
            try:
                where = self.where(d.current_url())
                in_cb = where == "callback"
                if where == "callback":
                    continue  # the portal exchanges the code and goes on by itself: wait
                if where == "other":  # ORIGIN-GUARD-IN-LOOP
                    raise SignInRefused("unexpected_origin", "")
                if where == "portal":
                    return ("ok", None) if self.stable_on_portal() else ("failed", "left_the_portal")
                if where == "sign-in" and foreign:
                    if si["startSelector"] and not clicked_start:
                        start = d.elements(si["startSelector"])
                        if start:
                            d.click(start[0])
                            clicked_start = True
                    continue  # coming back from the provider, the sign-in page is only a page that waits
                # AFTER-LOOP-LOOK
                user_els = d.elements(sel["user"])
                pw_els = d.elements(sel["password"])
                if not (user_els or pw_els) and where == "sign-in" and si["startSelector"] and not clicked_start:
                    start = d.elements(si["startSelector"])
                    if start:
                        d.click(start[0])
                        clicked_start = True
                        continue
                if user_els or pw_els:
                    bare_url = None
                    waiting = typed_pw or (typed_user and user_els and not pw_els)
                    if waiting:
                        # The form is still there after it was submitted: a portal that sends it by script keeps the
                        # fields for a moment. Only the same fields for 5 s after the submit are a refusal.
                        if last_submit is not None and time.monotonic() - last_submit >= 5:
                            return "failed", "rejected"
                        continue
                    if user_els and not typed_user:
                        self.type_into(user_els[0], user)
                        typed_user = pending_click = True
                    if pw_els and not typed_pw:
                        self.type_into(pw_els[0], pw)
                        typed_pw = pending_click = True
                    if pending_click:
                        button = d.elements(sel["button"])
                        if not button:
                            return "failed", "button_not_found"
                        d.click(button[0])
                        pending_click = False
                        last_submit = time.monotonic()
                    continue
                # no field on this page
                if last_submit is not None and d.execute("return document.readyState;") == "complete":
                    cur = d.current_url()
                    if cur != bare_url:
                        bare_url, bare_since = cur, time.monotonic()
                    elif time.monotonic() - bare_since >= 5:
                        # An extra page after the sign-in (terms, a new password, a second factor) is never filled in: its
                        # path is reported, nothing of its content.
                        return "sign_in_needs_attention", urllib.parse.urlsplit(cur).path
            except WDError as e:
                if e.code in SESSION_LOST:
                    raise
                if e.code not in TRANSIENT:
                    return "failed", e.code
                # a page changing under the script: go on until the time limit; what was submitted is not submitted twice
        return "failed", ("callback_not_completed" if in_cb else "timeout")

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
                    # A sign-in that went through, and the sign-in page again at once: the portal did not keep the session.
                    # That is a failed sign-in, with its waits, or the next page would sign in again, round after round.
                    return self.fail_sign_in("failed", "session_not_kept"), ms(), self.signin_state()
                refused = self.ensure_signed_in()
                if refused:
                    return refused, ms(), self.signin_state()
                signed_in_here = True
                res, detail = self.load(url, t0)
                if res:
                    return res, ms(), detail
                continue
            break
        if signed_in_here:
            self.confirm_signed_in()
        rd = cfg["ready"]
        deadline = t0[0] + rd["timeoutSeconds"]
        other_since = None
        while True:
            self.beat.tick()
            try:
                p = self.drv.execute(POLL_JS, [rd["busySelector"], rd["readySelector"], rd.get("errorSelector", ""),
                                               rd.get("userTimingMark", "")])
            except WDError as e:
                if e.code in SESSION_LOST:
                    raise
                return "error", ms(), e.code
            tp = time.monotonic()
            if p.get("status", 0) >= 400:
                return "error", ms(), f"http_{p['status']}"
            if p.get("error"):
                return "error", ms(), "error_selector"
            mark = p.get("mark")
            if mark:
                # The portal says itself when it is ready (a User Timing mark): no quiet wait, its word counts.
                self.collect_failed(mark.get("errored"))
                if mark.get("outcome") not in (None, "ready"):
                    return "error", ms(), "outcome_" + re.sub(r"[^A-Za-z0-9_.-]", "_", mark["outcome"])[:40]
                dur = max(0, int((tp - t0[0]) * 1000))
                nap(self.beat, page.get("stay", cfg["staySeconds"]))
                self.collect_failed(mark.get("errored"))
                return "ready", dur, None
            others = p.get("state") == "complete" and not p.get("busy") and p.get("ready") and p.get("open", -1) <= 0
            if rd.get("userTimingMark"):
                others = False  # with a mark named, only the portal's own word makes the page ready
            other_since = (other_since or tp) if others else None
            quiet_ms = rd["quietSeconds"] * 1000
            if others and p.get("idle", 0) >= quiet_ms and (p.get("open", -1) < 0 or p.get("openIdle", 0) >= quiet_ms):
                # The time the page was ready, not counting the quiet wait: the later of the moment everything else held and the
                # moment of the last resource, so that it compares with the portal's own measurement.
                ready_at = min(tp, max(other_since, tp - p.get("idle", 0) / 1000.0, tp - max(p.get("openIdle", 0), 0) / 1000.0))
                dur = max(0, int((ready_at - t0[0]) * 1000))
                nap(self.beat, page.get("stay", cfg["staySeconds"]))
                self.collect_failed(None)
                return "ready", dur, None
            if time.monotonic() >= deadline:
                return "timeout", ms(), None
            nap(self.beat, 0.5)

    def collect_failed(self, errored):
        """Answers of 400 or more seen on this page (by status, never an address), and what the portal's mark counted itself."""
        try:
            f = self.drv.execute(FAILED_JS)
        except WDError:
            f = None
        if f and f.get("n"):
            self.extra["failedRequests"] = f["n"]
            self.extra["failedByStatus"] = {str(k): v for k, v in sorted(f["by"].items())}
        elif f is not None:
            self.extra["failedRequests"] = 0
        if errored is not None:
            self.extra["portalErrored"] = errored

    def start_session(self):
        cfg = self.cfg
        lang = cfg.get("browserLanguage", "")
        args = list(cfg["chromeArgs"]) + ([f"--lang={lang}"] if lang else [])
        wrap = WRAP_JS.replace("__PM_CFG__", json.dumps({"path": cfg["ready"].get("failedRequestPath", "")}))
        self.drv.start(args, cfg.get("userAgentSuffix", ""), cfg.get("chromeBinary", ""), lang, wrap)
        if not self.drv.counter and not self.counter_warned:
            self.counter_warned = True
            self.emit("krateo.page.monitor.session", result="open_request_counter_unavailable",
                      message="the browser refused the script that counts open requests: pages are ready by the resource timing alone")

    def visit(self, page):
        for attempt in (1, 2):
            try:
                if not self.drv.sid:
                    self.start_session()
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
                self.extra = {}
                result, dur, detail = self.visit(p)
                opened = True
                extra = {"detail": detail} if detail else {}
                extra.update(self.extra)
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
