#!/usr/bin/env python3
"""The export's store requests ride out a refusal for a short time, by TIME (needs docker, helm, PyYAML; Linux, because the stand-in is reached on the host network).

A stand-in for the object store answers from a script, and the REAL S3() of export-ship.sh (the store loop and the CLI call, cut out of the script itself)
sends one put-object through the REAL aws CLI image of the chart, with the environment the chart renders for the ship container. Cases:
  a. 503 ServiceUnavailable for 12 s from the first request, then 200: ten runs in a row, ALL ten must succeed (the loop repeats by time, not by count);
     also 503 SlowDown and 500 InternalError for 12 s once each (the three error forms), and 45 s, which is below the 60 s of the default.
  b. AccessDenied ends at once: one request, the reason on the error output; the seconds are printed.
  c. a refusal for 90 s (above the 60 s limit) ends red with the store's own error, nothing is stored, and the time it took is printed.
  d. the mutant: our loop switched off (STORE_RETRY_SECONDS=0) with the CLI alone at 10 attempts: the test PRINTS how many of ten runs of case a it fails; with
     3 attempts and no loop case a must end red on every run.
  Also: the rendered defaults, the schema, and the render guard.
Usage: s3-retry-docker.py [repo-root]
"""
import base64
import hashlib
import http.server
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import exportlab  # noqa: E402  (pull_images: the AWS CLI image from its second source when the first refuses)

ROOT = pathlib.Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[3]
CHART = ROOT / "charts/krateo-audit-worm"
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
IMAGE = "{repository}:{tag}".format(**VALUES["export"]["image"])
FAILS = []


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        FAILS.append(what)


def render(*sets):
    cmd = ["helm", "template", "t", str(CHART), "--set", "export.enabled=true", "--set", "export.networkPolicy.enabled=false",
           "--set", "export.s3.endpoint=http://x:9000", "--set", "export.s3.bucket=b", "--set", "export.s3.prefix=p",
           "--set", "export.credentials.existingSecret.name=s"]
    for s in sets:
        cmd += ["--set", s]
    return subprocess.run(cmd, capture_output=True, text=True)


def ship_env(manifest):
    out = {}
    for d in yaml.safe_load_all(manifest):
        if d and d.get("kind") == "CronJob" and d["metadata"]["name"].endswith("-export"):
            for c in d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]:
                if c["name"] == "ship":
                    out = {e["name"]: e.get("value") for e in c["env"]}
    return out


class Store:
    """The scripted store. mode: window (503 for `window` s from the first request, then 200), denied, down."""

    def __init__(self, mode, window=12.0, form=(503, "ServiceUnavailable")):
        self.mode, self.window, self.form = mode, window, form
        self.first = None
        self.requests = 0
        self.stored = 0
        self.times = []
        self.posts = 0
        self.lock = threading.Lock()
        store = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def drain(self):
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    while True:
                        n = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if n == 0:
                            while self.rfile.readline().strip():
                                pass
                            return
                        self.rfile.read(n + 2)
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)

            def do_POST(self):
                self.drain()
                store.posts += 1  # CreateMultipartUpload and friends: a plain put-object must send none
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_PUT(self):
                if self.headers.get("Expect", "").lower() == "100-continue":
                    pass  # BaseHTTPRequestHandler has already sent 100 Continue
                self.drain()
                with store.lock:
                    store.requests += 1
                    now = time.time()
                    store.times.append(now)
                    if store.first is None:
                        store.first = now
                    if store.mode == "denied":
                        code, body = 403, "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
                    elif store.mode == "down" or (store.mode == "window" and now - store.first < store.window):
                        code, body = store.form[0], f"<Error><Code>{store.form[1]}</Code><Message>try again</Message></Error>"
                    else:
                        code, body = 200, ""
                        store.stored += 1
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                if code == 200:
                    self.send_header("ETag", '"x"')
                self.end_headers()
                self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def header_of_script(tmp):
    """The script's own start: everything up to the end of the S3() function (its environment lines, the store loop and the CLI call)."""
    lines = (CHART / "files/export-ship.sh").read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("S3() {"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    p = tmp / "header.sh"
    p.write_text("\n".join(lines[: end + 1]) + "\n")
    return p


def started(r):
    """Exit code 125 is docker's own: the container never started (an image that could not be pulled, a refused option). It is not a result of the product and never counts as a case."""
    if r.returncode == 125:
        raise RuntimeError("the container did not start: " + ((r.stderr or "") + (r.stdout or "")).strip()[-400:])


def put_once(store, env, tmp, size=100):
    """One put-object through the script's S3(); returns (returncode, seconds, stderr)."""
    body = tmp / "body.bin"
    body.write_bytes(b"x" * size)
    b64 = base64.b64encode(hashlib.sha256(body.read_bytes()).digest()).decode()
    work = tmp / "work"
    work.mkdir(exist_ok=True)
    work.chmod(0o777)
    cmd = ["docker", "run", "--rm", "--network", "host", "--entrypoint", "bash", "--user", f"{os.getuid()}:{os.getgid()}",
           "-e", f"S3_ENDPOINT=http://127.0.0.1:{store.port}", "-e", "S3_BUCKET=b", "-e", "S3_PREFIX=p", "-e", "S3_REGION=",
           "-e", "S3_PATH_STYLE=true", "-e", "AWS_ACCESS_KEY_ID=test", "-e", "AWS_SECRET_ACCESS_KEY=test"]
    for k, v in env.items():
        if k.startswith(("AWS_", "STORE_RETRY")) and v is not None:
            cmd += ["-e", f"{k}={v}"]
    cmd += ["-v", f"{tmp}:/t:ro", "-v", f"{work}:/work", IMAGE, "-c",
            f"source /t/header.sh; S3 s3api put-object --bucket b --key p/k --body /t/body.bin --checksum-algorithm SHA256 --checksum-sha256 {b64}"]
    t = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True)
    started(r)
    return r.returncode, time.time() - t, r.stderr


def main():
    # ---- the image first, from its second source when the first refuses (a refusal here is a failed start, not eight failed cases)
    exportlab.pull_images([IMAGE])
    # control: a planted refusal (docker's own exit code 125 with the registry's words) must stop the test, never read as a case
    try:
        started(subprocess.CompletedProcess([], 125, "", "docker: Error response from daemon: Data limit exceeded."))
        check(False, "control: a planted exit code 125 stops the test")
    except RuntimeError as e:
        check("did not start" in str(e) and "Data limit exceeded" in str(e), "control: a planted exit code 125 stops the test and carries docker's words")
    # ---- rendered defaults, schema, guard
    r = render()
    check(r.returncode == 0, "the chart renders with the export on" + ("" if r.returncode == 0 else ": " + r.stderr[-300:]))
    env = ship_env(r.stdout)
    want = {"AWS_MAX_ATTEMPTS": "3", "STORE_RETRY_SECONDS": "60", "STORE_RETRY_PAUSE": "3"}
    check(all(env.get(k) == v for k, v in want.items()), f"the ship container gets the defaults {want} ({ {k: env.get(k) for k in want} })")
    check(ship_env(render("export.s3.retry.seconds=120", "export.s3.retry.pauseSeconds=5").stdout).get("STORE_RETRY_SECONDS") == "120", "the values reach the container")
    check(render("export.s3.retry.seconds=5000").returncode != 0, "the schema refuses a retry time above 1800 s")
    check(render("export.s3.retry.mode=legacy").returncode != 0, "the CLI's mode is not a value any more (legacy does not repeat a 503)")
    g = render("export.activeDeadlineSeconds=300")
    check(g.returncode != 0 and "longest store call" in g.stderr, "a Job deadline of 300 s (below the longest store call) is refused at render")
    g = render("export.verify.activeDeadlineSeconds=300")
    check(g.returncode != 0 and "longest store call" in g.stderr, "the same for the export check's deadline")
    if FAILS:
        return 1
    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td)
        tmp.chmod(0o755)
        header_of_script(tmp)

        def case(mode, window, form=(503, "ServiceUnavailable"), env_over=None):
            s = Store(mode, window, form)
            e = dict(env)
            e.update(env_over or {})
            rc, sec, err = put_once(s, e, tmp)
            s.close()
            offs = [round(t - s.times[0], 1) for t in s.times]
            return s, rc, sec, err, offs

        # a. ten in a row
        res = []
        for i in range(10):
            s, rc, sec, err, offs = case("window", 12.0)
            res.append(rc == 0 and s.stored == 1)
            print(f"a.{i + 1} 503 for 12 s: rc {rc}, {sec:.1f} s, {s.requests} requests at {offs}, {s.stored} stored", flush=True)
        check(all(res), f"a. a refusal of 12 s is ridden out ten times in ten ({sum(res)} of 10)")
        for name, form in (("SlowDown", (503, "SlowDown")), ("InternalError", (500, "InternalError"))):
            s, rc, sec, err, offs = case("window", 12.0, form)
            print(f"a. {form[0]} {name} for 12 s: rc {rc}, {sec:.1f} s, {s.requests} requests at {offs}", flush=True)
            check(rc == 0 and s.stored == 1, f"a. the form {form[0]} {name} is ridden out too")
        s, rc, sec, err, offs = case("window", 45.0)
        print(f"a. 503 for 45 s: rc {rc}, {sec:.1f} s, {s.requests} requests", flush=True)
        check(rc == 0 and s.stored == 1, "a. a refusal of 45 s is ridden out (below the 60 s of the default)")
        s, rc, sec, err, offs = case("window", 15.0)
        print(f"a. 503 for 15 s (the least a client must survive, measured on the real store by its owner): rc {rc}, {sec:.1f} s, {s.requests} requests", flush=True)
        check(rc == 0 and s.stored == 1, "a. a refusal of 15 s is ridden out")
        # a large file: put-object is ONE request whatever the size, never a multipart upload, so a refusal repeats the whole object, never a part
        sbig = Store("window", 12.0)
        rc, sec, err = put_once(sbig, env, tmp, size=20 * 1024 * 1024)
        sbig.close()
        print(f"a. 20 MB (above the CLI's multipart threshold) with 503 for 12 s: rc {rc}, {sec:.1f} s, {sbig.requests} requests, {sbig.posts} POSTs", flush=True)
        check(rc == 0 and sbig.stored == 1 and sbig.posts == 0, "a. a file above the multipart threshold goes as one put-object (no multipart) and rides out the refusal")
        # b
        s, rc, sec, err, offs = case("denied", 0)
        print(f"b. AccessDenied: rc {rc}, {sec:.1f} s, {s.requests} requests", flush=True)
        check(rc != 0 and s.requests == 1 and "AccessDenied" in err and sec < 20, f"b. AccessDenied is an answer: one request, the reason on the output, {sec:.1f} s (most of it the CLI's start)")
        # c
        s, rc, sec, err, offs = case("window", 90.0)
        print(f"c. 503 for 90 s: rc {rc}, {sec:.1f} s, {s.requests} requests, {s.stored} stored", flush=True)
        check(rc != 0 and s.stored == 0 and "ServiceUnavailable" in err and sec < 130,
              f"c. a refusal above the limit ends red with the store's own error and nothing stored ({sec:.1f} s)")
        # d
        fail10 = 0
        for i in range(10):
            s, rc, sec, err, offs = case("window", 12.0, env_over={"STORE_RETRY_SECONDS": "0", "AWS_MAX_ATTEMPTS": "10"})
            fail10 += rc != 0
        print(f"d. mutant, the CLI alone with 10 attempts and no loop: case a failed {fail10} of 10 runs", flush=True)
        s, rc, sec, err, offs = case("window", 12.0, env_over={"STORE_RETRY_SECONDS": "0", "AWS_MAX_ATTEMPTS": "3"})
        check(rc != 0, "d. the mutant without the loop and with 3 attempts fails case a: the test can turn red")
    print(f"\n{len(FAILS)} failed", flush=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
