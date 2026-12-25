#!/usr/bin/env python3
"""tests/fixtures/sandbox-verdict-clickhouse/ works as a consumer would use it: nothing but the fixture's files.

Starts the pinned ClickHouse (26.10.3.7) with the fixture's users.d and config.d mounted as the README says, runs ddl.sql,
inserts a minimal sandbox run (two gauges and a health row), and GETs /sandbox-verdict as sandbox-reader over HTTP:
  - the deadline ahead: pending (every criterion is met, never an early pass); the deadline passed: pass;
  - a run with no rows after the deadline: fail, with health_missing and declared_missing;
  - a wrong password is refused (HTTP 401 or 403), and sandbox-reader cannot write.
The row/health helpers are the ones of tests/sandbox-verdict-docker.py (imported, not copied).
Run: python3 tests/sandbox-verdict-fixture-docker.py [repo-root]   (needs docker; no helm)
"""
import datetime as dt
import hashlib
import importlib.util
import json
import os
import pathlib
import secrets
import socket
import subprocess
import sys
import tempfile
import urllib.parse
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    spec = importlib.util.spec_from_file_location("svd", root / "tests/sandbox-verdict-docker.py")
    svd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(svd)
    fx = root / "tests/fixtures/sandbox-verdict-clickhouse"
    pw = secrets.token_urlsafe(24)
    work = tempfile.mkdtemp(prefix="ch-fixture-")
    os.chmod(work, 0o700)
    envfile = os.path.join(work, "env")
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:  # the variable the fixture's users.d names; the SHA-256 of the password, never the password
        f.write(f"CLICKHOUSE_USER_SANDBOX_READER_SHA256={hashlib.sha256(pw.encode()).hexdigest()}\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
    port = free_port()
    name = f"ch-fixture-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "--env-file", envfile,
                    "-v", f"{fx}/users.d/sandbox-reader.yaml:/etc/clickhouse-server/users.d/sandbox-reader.yaml:ro",
                    "-v", f"{fx}/config.d/sandbox-verdict.yaml:/etc/clickhouse-server/config.d/sandbox-verdict.yaml:ro",
                    svd.IMAGE], check=True, capture_output=True)
    srv = svd.Server(name, port, {"sandbox-reader": pw, "default": ""})
    try:
        if not check(svd.wait_ready(srv), "ClickHouse answered"):
            return 1
        p = subprocess.run(["docker", "exec", "-i", name, "clickhouse-client", "--multiquery"], input=(fx / "ddl.sql").read_text(),
                           capture_output=True, text=True)  # as the README does
        tables = srv.cli("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default'")
        check(p.returncode == 0 and tables == (True, "otel_metrics_gauge,otel_metrics_histogram,otel_metrics_sum"),
              f"ddl.sql creates the three metric tables ({p.stderr[:200]} {tables})")
        check(srv.cli("SELECT currentUser()", "sandbox-reader", pw) == (True, "sandbox-reader"), "sandbox-reader logs in with the env-supplied password")

        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0, tzinfo=None)
        t, fut, past = now - dt.timedelta(minutes=10), now + dt.timedelta(hours=1), now - dt.timedelta(minutes=2)
        run, bp = "fx-" + secrets.token_hex(3), "bp-a"
        declared = [("instances.count", "count", "gauge")]
        srv.plant([svd.row("otel_metrics_gauge", run, bp, "instances.count", "count", "gauge", t, 3), svd.health(run, bp, "_service", "OK", t)])

        def get(r, dl):
            q = svd.qs(("run_id", "blueprint", "declared", "deadline"), r, bp, svd.lit(declared), dl.strftime("%Y-%m-%d %H:%M:%S"))
            st, _, body = srv.http("/sandbox-verdict?" + q)
            return st, svd.one_row(body) if st == 200 else None

        st, got = get(run, fut)
        check(st == 200 and got and got["verdict"] == "pending" and got["reasons"] == [] and got["observed_metrics"] == 1,
              f"deadline ahead, every criterion met: pending, no reasons ({st} {got and (got['verdict'], got['reasons'])})")
        st, got = get(run, past)
        check(st == 200 and got and got["verdict"] == "pass" and got["reasons"] == [] and got["run_id"] == run and got["blueprint"] == bp,
              f"deadline passed: pass, one row, run and blueprint echoed ({st} {got and (got['verdict'], got['reasons'])})")
        st, got = get("fx-" + secrets.token_hex(3), past)
        check(st == 200 and got and got["verdict"] == "fail"
              and sorted(x["reason"] for x in got["reasons"]) == ["declared_missing", "health_missing"],
              f"a run with no rows after the deadline: fail, declared_missing and health_missing ({st} {got and got['reasons']})")
        st, _, _ = srv.http("/sandbox-verdict?" + urllib.parse.urlencode({"param_run_id": run}), pw="wrong")
        check(st in (401, 403, 516), f"a wrong password is refused ({st})")
        ok, code = srv.cli("INSERT INTO default.otel_metrics_gauge (MetricName) VALUES ('x')", "sandbox-reader", pw, stdin="")
        check(not ok and code in ("164", "497"), f"sandbox-reader cannot write (READONLY or ACCESS_DENIED, code {code})")
    finally:
        if failures:
            subprocess.run(["docker", "logs", "--tail", "40", name])
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        os.unlink(envfile)
        os.rmdir(work)
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
