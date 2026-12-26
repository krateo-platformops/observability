#!/usr/bin/env python3
"""Self-test of tests/fetch_url.py against a small server on this machine, and a look that nothing reads raw.githubusercontent.com past it.

Needs python3 only (no network). Run: python3 tests/fetch-url-test.py        Exit 0 = every check passed.
"""
import contextlib
import hashlib
import http.server
import io
import os
import pathlib
import re
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fetch_url  # noqa: E402

BODY = b"the file\n"
SHA = hashlib.sha256(BODY).hexdigest()
# path -> what each request gets, in order; the last one repeats. "cut" closes the connection without an answer, "short" in the middle of the body.
PLAN = {"/busy": [503, 503, 200], "/gone": [404], "/down": [503], "/limit": [429, 200], "/cut": ["cut", 200], "/short": ["short", 200], "/good": [200], "/denied": [403]}
HITS = {}
fails = 0


def check(ok, what, detail=""):
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:600]}", flush=True)
    fails += not ok


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        n = HITS[self.path] = HITS.get(self.path, 0) + 1
        plan = PLAN[self.path]
        what = plan[min(n, len(plan)) - 1]
        self.close_connection = True
        if what == "cut":
            return
        body = BODY if what in (200, "short") else b"Backend.max_conn reached"
        self.send_response(what if isinstance(what, int) else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[:3] if what == "short" else body)

    def log_message(self, *a):
        pass


def get(url, pauses="0 0", **kw):
    """(the content or None, the text of SystemExit, what was printed, seconds)"""
    if pauses is None:
        os.environ.pop("FETCH_PAUSES", None)
    else:
        os.environ["FETCH_PAUSES"] = pauses
    err, t0 = io.StringIO(), time.monotonic()
    try:
        with contextlib.redirect_stderr(err):
            return fetch_url.fetch(url, timeout=5, **kw), "", err.getvalue(), time.monotonic() - t0
    except SystemExit as e:
        return None, str(e), err.getvalue(), time.monotonic() - t0


os.environ["no_proxy"] = "127.0.0.1"
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"

body, end, out, took = get(base + "/busy", pauses="0.2 0.5")
check(body == BODY and HITS["/busy"] == 3, "503, 503, 200: the third try gives the file", (body, end, HITS))
check(out.count("HTTP 503") == 2 and took >= 0.7, f"each failed try prints a line, and the pauses are kept ({took:.1f} s)", out)
body, end, out, _ = get(base + "/gone")
check(body is None and HITS["/gone"] == 1 and base + "/gone" in end and "HTTP 404" in end, "404: red after one request, naming the URL and the status", (end, HITS))
body, end, out, _ = get(base + "/denied")
check(body is None and HITS["/denied"] == 1 and "HTTP 403" in end, "403: red after one request", (end, HITS))
body, end, out, _ = get(base + "/down")
check(body is None and HITS["/down"] == 3 and base + "/down" in end and "HTTP 503" in end and "Backend.max_conn reached" in end and "after 3 tries" in end,
      "always 503: red after the last try, naming the URL, the status, the server's words and the number of tries", (end, HITS))
for path, what in (("/limit", "429"), ("/cut", "a connection closed without an answer"), ("/short", "a body that stops in the middle")):
    body, end, out, _ = get(base + path)
    check(body == BODY and HITS[path] == 2, f"{what}: tried again", (body, end, HITS))
body, end, out, _ = get(base + "/good", sha256=SHA)
check(body == BODY, "the pinned sha256 fits", end)
HITS.clear()
body, end, out, _ = get(base + "/good", sha256="0" * 64)
check(body is None and HITS["/good"] == 1 and SHA in end and "0" * 64 in end, "another sha256: red after one request, naming both", (end, HITS))
srv.shutdown()
srv.server_close()
body, end, out, _ = get(base + "/good")
check(body is None and "after 3 tries" in end and "Refused" in end, "nobody listens: tried again, then red", end)
check(fetch_url.PAUSES == (2, 5, 15, 30), "the pauses without FETCH_PAUSES are 2, 5, 15 and 30 seconds", fetch_url.PAUSES)

# Who reads raw.githubusercontent.com uses the helper.
USES = re.compile(r"^\s*from fetch_url import fetch\b", re.M)
NAMES = re.compile(r"\braw\.githubusercontent\.com\b")


def past_the_helper(files):
    return sorted(n for n, text in files.items() if NAMES.search(text) and not USES.search(text))


root = HERE.parent
files = {str(p.relative_to(root)): p.read_text() for pat in ("tests/*.py", "hack/*.py", "charts/*/tests/*.py") for p in root.glob(pat)
         if p.name not in ("fetch_url.py", "fetch-url-test.py")}
check(past_the_helper({"a.py": 'URL = "https://raw.githubusercontent.com/x"\nurlopen(URL)\n', "b.py": 'from fetch_url import fetch\nU = "https://raw.githubusercontent.com/x"\n', "c.py": ""}) == ["a.py"],
      "control: a script that names raw.githubusercontent.com and does not import the helper is found")
bad = past_the_helper(files)
check(len(files) > 50 and not bad, f"{len(files)} scripts read; every one that names raw.githubusercontent.com uses the helper", bad)

print(f"\n{fails} failure(s)")
sys.exit(1 if fails else 0)
