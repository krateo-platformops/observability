#!/usr/bin/env python3
"""krateo-store-backup: a short refusal by the store (needs docker, helm, PyYAML; Linux: the proxy listens on the host and the containers reach it by the
network's gateway address).

A proxy in front of the lab's MinIO answers 503 for a while and then passes everything on. Whole runs of the chart's own scripts go through it:
  a. the proxy refuses for 12 s from the FIRST request (the plan stage's list), ten runs in a row: the loop by time rides it out, ALL ten succeed. Also
     refusals of 45 s (passes: below the 60 s default) and of 90 s (ends red, store_unreachable, nothing written, the seconds printed).
  b. AccessDenied (a key with no rights): the run ends at once with store_credentials; the seconds are printed.
  c. the proxy refuses for good: the run ends red (store_unreachable), nothing is written, the seconds are printed.
  d. the mutant: our loop switched off (STORE_RETRY_SECONDS=0) and the CLI alone at 10 attempts: the test PRINTS how many of ten runs of case a fail;
     with the CLI at 3 attempts and no loop case a must end red.
  e. the ClickHouse upload: the proxy refuses for 12 s from the first WRITE (the BACKUP's own upload; the plan's reads already went through). Whether
     the real BACKUP gets through, yes or no, and in how many seconds, is PRINTED; it is not asserted either way, because it decides what the README says.
     The control is that the proxy really refused (a count of 503s above 0), so the case cannot pass without a refusal.
  Also printed: every server setting whose name contains 'retry' with its value and whether it was changed.
Usage: store-refusal-docker.py       Exit 0 = every assertion passed (e is information).
"""
import http.client
import http.server
import json
import pathlib
import socketserver
import subprocess
import sys
import threading
import time
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "full", "retentionDays": 30}
P = "pre/audit/"
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade"}


class Proxy:
    """mode: first (503 for `window` s from the first request), write (from the first PUT or POST), down (always), pass (never)."""

    def __init__(self, upstream_port, mode, window=12.0):
        self.mode, self.window, self.up = mode, window, upstream_port
        self.t0 = None
        self.refused = 0
        self.passed = 0
        self.lock = threading.Lock()
        pr = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def body(self):
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    out = b""
                    while True:
                        n = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if n == 0:
                            while self.rfile.readline().strip():
                                pass
                            return out
                        out += self.rfile.read(n)
                        self.rfile.read(2)
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def handle_any(self):
                data = self.body()
                with pr.lock:
                    now = time.time()
                    starts = pr.mode == "first" or (pr.mode == "write" and self.command in ("PUT", "POST"))
                    if pr.t0 is None and starts:
                        pr.t0 = now
                    refuse = pr.mode == "down" or (pr.t0 is not None and pr.mode in ("first", "write") and now - pr.t0 < pr.window)
                    if refuse:
                        pr.refused += 1
                    else:
                        pr.passed += 1
                if refuse:
                    b = b"<Error><Code>ServiceUnavailable</Code><Message>try again</Message></Error>"
                    self.send_response(503)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                c = http.client.HTTPConnection("127.0.0.1", pr.up, timeout=600)
                hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "expect"}
                if data:
                    hdr["Content-Length"] = str(len(data))
                c.request(self.command, self.path, body=data or None, headers=hdr)
                r = c.getresponse()
                rb = r.read()
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in HOP and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(rb)) if self.command != "HEAD" else (r.getheader("Content-Length") or "0"))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(rb)
                c.close()

            do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_any

        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.srv = S(("0.0.0.0", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def gateway():
    return lab.sh("docker", "network", "inspect", L.net, "-f", "{{(index .IPAM.Config 0).Gateway}}").stdout.strip()


def run_through(docs_for, mode, window=12.0, key=None, secret=None, env_extra=None):
    px = Proxy(int(L.port), mode, window)
    try:
        docs = L.render(L.sets_values([SET], s3={"endpoint": f"http://{gateway()}:{px.port}", "bucket": L.bucket, "prefix": "pre"}))
        t = time.time()
        rc, outs, ln = L.run(docs, "audit", key=key, secret=secret, env_extra=env_extra, allow_retries=True)
        return rc, ln, time.time() - t, px.refused, px.passed, "\n".join(o[2] for o in outs)
    finally:
        px.close()


try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(300)")
    print("INFO  server settings with 'retry' in the name (name, value, changed):", flush=True)
    for line in L.ch("SELECT name, value, changed FROM system.settings WHERE name LIKE '%retry%' ORDER BY name FORMAT TSV").splitlines():
        print("INFO    " + line.replace("\t", "  "), flush=True)
    before = sorted(L.keys(P))

    # a
    passes = 0
    for n in range(10):
        rc, ln, sec, refused, passed, err = run_through(None, "first")
        good = refused >= 1 and rc == 0 and bool(ln) and ln["result"] == "success"
        passes += good
        print(f"a.{n + 1} refusal of 12 s from the first request: rc {rc}, {sec:.1f} s in all, {refused} refused, {passed} passed, line {ln}", flush=True)
        if not good:
            print("DIAG  " + err[-600:], flush=True)
    ok(passes == 10, f"a. a refusal of 12 s on the plan stage's first call is ridden out ten times in ten ({passes} of 10)")
    ok(any(k.endswith("metadata.json") for k in L.keys(P)), "a. and the backup has its metadata.json")
    rc, ln, sec, refused, passed, err = run_through(None, "first", window=15.0)
    print(f"a. refusal of 15 s: rc {rc}, {sec:.1f} s in all, {refused} refused, line {ln}", flush=True)
    ok(rc == 0 and ln and ln["result"] == "success", "a. a refusal of 15 s (the least a client must survive, as measured on the real store by its owner) is ridden out", (rc, ln))
    rc, ln, sec, refused, passed, err = run_through(None, "first", window=45.0)
    print(f"a. refusal of 45 s: rc {rc}, {sec:.1f} s in all, {refused} refused, line {ln}", flush=True)
    ok(rc == 0 and ln and ln["result"] == "success", "a. a refusal of 45 s is ridden out too (below the 60 s default)", (rc, ln))
    mid0 = sorted(L.keys(P))
    rc, ln, sec, refused, passed, err = run_through(None, "first", window=90.0)
    print(f"a. refusal of 90 s: rc {rc}, {sec:.1f} s in all, {refused} refused, line {ln}", flush=True)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "store_unreachable" and ln["store_retries"] >= 3, "a. a refusal of 90 s (above the 60 s limit) ends red with store_unreachable and the repeats counted", (rc, ln))
    ok(sorted(L.keys(P)) == mid0, "a. and nothing new is in the store")
    # b
    nk, ns, _ = L.make_user("nothing", ["s3:GetBucketLocation"])
    rc, ln, sec, refused, passed, err = run_through(None, "pass", key=nk, secret=ns)
    print(f"b. AccessDenied: rc {rc}, {sec:.1f} s in all, line {ln}", flush=True)
    ok(rc != 0 and ln and ln["reason"] == "store_credentials" and sec < 90, f"b. AccessDenied is a final answer: the run ends with store_credentials, {sec:.1f} s (limit 90 s, most of it the containers' start)", (rc, ln))
    ok("AccessDenied" in err or "Access Denied" in err, "b. the reason is in the log")
    # c
    mid = sorted(L.keys(P))
    rc, ln, sec, refused, passed, err = run_through(None, "down")
    print(f"c. the store refuses for good: rc {rc}, {sec:.1f} s in all, {refused} refused, line {ln}", flush=True)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "store_unreachable", "c. a refusal that outlasts the retries ends the run red with store_unreachable", (rc, ln))
    ok(sorted(L.keys(P)) == mid, "c. and nothing new is in the store")
    ok(refused >= 3, f"c. the CLI really repeated the call ({refused} refused requests)")
    # d
    fail10 = 0
    for n in range(10):
        rc, ln, sec, refused, passed, err = run_through(None, "first", env_extra={"STORE_RETRY_SECONDS": "0", "AWS_MAX_ATTEMPTS": "10"})
        fail10 += rc != 0
    print(f"d. mutant, the CLI alone with 10 attempts and no loop: case a failed {fail10} of 10 runs", flush=True)
    rc, ln, sec, refused, passed, err = run_through(None, "first", env_extra={"STORE_RETRY_SECONDS": "0", "AWS_MAX_ATTEMPTS": "3"})
    print(f"d. mutant, 3 attempts and no loop: rc {rc}, {sec:.1f} s in all, {refused} refused, line {ln}", flush=True)
    ok(refused >= 1 and rc != 0, "d. the mutant (3 attempts, no loop) fails case a: the test can turn red", (rc, ln))
    # e
    rc, ln, sec, refused, passed, err = run_through(None, "write")
    print(f"e. refusal of 12 s from the first write (ClickHouse's own upload): rc {rc}, {sec:.1f} s in all, {refused} refused, {passed} passed, line {ln}", flush=True)
    print("INFO  e. the BACKUP " + ("GOT THROUGH" if rc == 0 and ln and ln["result"] == "success" else "DID NOT GET THROUGH") + f" in {sec:.1f} s; reason {ln and ln.get('reason')!r}", flush=True)
    ok(refused >= 1, "e. control: the proxy really refused while the backup wrote (a refusal was served)", (refused, passed))
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
