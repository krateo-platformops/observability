"""One way for tests and hack scripts to read a file from outside (raw.githubusercontent.com and the like) during a run.

    from fetch_url import fetch
    body = fetch(url)                       # bytes
    body = fetch(url, sha256="ab12...")     # and the content is the pinned one

A server that is busy for a moment must not turn a run red, and an answer that will not change must not be asked for again:
  tried again   429, every 5xx, and a connection that fails, is cut or runs out of time: 5 tries with pauses of 2, 5, 15 and 30 seconds
  final         every other status (a 404 is an answer), a certificate that is not valid, and content that does not have the pinned sha256
Every failed try prints one line. The end is SystemExit with "FAIL cannot fetch URL: ..." naming the last status and the server's own words.

FETCH_PAUSES="0 0" replaces the pauses (one try more than there are pauses), as in .github/actions/install-kind/fetch-release-asset.sh.
A small file at a pinned commit does not need this: a copy in tests/fixtures says the same without the network.
Self-test: tests/fetch-url-test.py, which also finds a script that reads raw.githubusercontent.com in another way.
"""
import hashlib
import http.client
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

PAUSES = (2, 5, 15, 30)


def _words(raw):
    return " ".join(raw.decode("utf-8", "replace").split())[:200]


def fetch(url, sha256=None, timeout=30):
    env = os.environ.get("FETCH_PAUSES")
    pauses = tuple(float(x) for x in env.split()) if env is not None else PAUSES
    tries = len(pauses) + 1
    for n in range(1, tries + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            try:
                said = _words(e.read(2000))
            except (OSError, http.client.HTTPException):
                said = ""
            why, again = f"HTTP {e.code} {e.reason}" + (f" ({said})" if said else ""), e.code == 429 or e.code >= 500
        except (OSError, http.client.HTTPException) as e:   # URLError and TimeoutError are OSErrors
            cause = getattr(e, "reason", e)
            why, again = f"{type(cause).__name__}: {cause}", not isinstance(cause, ssl.SSLCertVerificationError)
        else:
            got = hashlib.sha256(body).hexdigest()
            if sha256 and got != sha256:
                raise SystemExit(f"FAIL cannot fetch {url}: the content has sha256 {got}, the pinned one is {sha256}")
            return body
        if not again:
            raise SystemExit(f"FAIL cannot fetch {url}: {why}; not tried again")
        if n == tries:
            raise SystemExit(f"FAIL cannot fetch {url}: {why}, after {tries} tries")
        print(f"fetch {url}: {why} (try {n} of {tries}), again in {pauses[n - 1]:g} s", file=sys.stderr, flush=True)
        time.sleep(pauses[n - 1])
