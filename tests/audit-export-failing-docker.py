#!/usr/bin/env python3
"""sre-audit-export-failing: the rendered Alert, and its where run in ClickHouse over the two lines a program writes.

From core-provider 2.13.185 (and every composition controller) a program whose audit records cannot reach the OTLP endpoint
writes ERROR "audit records are not reaching the OTLP endpoint" (endpoint, error, since) when it starts and at most once an
hour while it lasts, and INFO "audit records reach the OTLP endpoint again" (endpoint, since, failedExports) when it ends.
The alert fires while a failure line of the last 2 hours is NEWER than the latest recovery line of the SAME service.

1. Render: core tier, signal containerLogs, High, above 1 over 15m, a runbook HyperDX accepts, a description that starts by
   saying the evidence is the runbook query.
2. Run, in a throwaway ClickHouse over otel_logs from a production cluster's own DDL, the where as a whole (it counts services,
   so it is run as it is, with the clock moved where a case needs it):
   only failing                  fires
   failing, then recovered       does not fire
   two services, one recovered   fires (the other one still fails)
   a failure line 3 hours old    does not fire
   the hourly repeat             fires, also when the recovery line is older than the repeat
   a recovery older than the newest failure, same service: fires (recovered, then failed again)
   same service in two namespaces, one recovered: fires (the tenant's failure is not hidden by the main platform's recovery)
   not counted: the same text on another telemetry.source; a different sentence
3. The runbook query, run on the same rows, names the service, the endpoint and the since of the failure line.

Run: python3 tests/audit-export-failing-docker.py [repo-root]
Needs docker and helm. Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
CHART = "charts/krateo-observability"
NAME = "sre-audit-export-failing"
NS = "krateo-system"
BAD = "audit records are not reaching the OTLP endpoint"
OK = "audit records reach the OTLP endpoint again"
WANT = {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "High"}
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", NS],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == NAME]
    check(len(docs) == 1, f"{NAME} renders once with the default values ({len(docs)}): the core tier")
    if not docs:
        return None
    spec = docs[0]["spec"]
    for k, want in WANT.items():
        check(spec.get(k) == want, f"{NAME}: spec.{k} = {spec.get(k)!r}" + ("" if spec.get(k) == want else f", want {want!r}"))
    check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "value", "source", "consecutiveWindows")),
          f"{NAME}: a plain count of log rows")
    where = spec.get("where", "")
    check(where.startswith("(SELECT count() FROM (SELECT ServiceName, ResourceAttributes['k8s.namespace.name'] AS namespace, maxIf(") and where.endswith("GROUP BY ServiceName, namespace HAVING failing_at > again_at)) > 0"),
          f"{NAME}: the where compares the two lines per ServiceName and namespace")
    check("ResourceAttributes['telemetry.source'] = ''" in where, f"{NAME}: the where reads the filelog source")
    check("ServiceName =" not in where, f"{NAME}: not tied to one service name")
    check("INTERVAL 7200 SECOND" in where, f"{NAME}: the window is 2 hours")
    rb = spec.get("runbook", "")
    check(bool(rb) and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb)
          and len(spec.get("description", "")) + 2 + len(rb) <= 4096, f"{NAME}: runbook is set and HyperDX-safe ({len(rb)} characters)")
    check(spec.get("description", "").startswith("The query in this alert's where only checks"),
          f"{NAME}: the description starts by saying the evidence is the runbook query")
    m = re.search(r"(SELECT Timestamp, ServiceName, .*? LIMIT 20) \.", rb)
    check(m is not None, f"{NAME}: the runbook carries a ready-to-paste query")
    return spec, (m.group(1) if m else None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def row(ts, msg, service, source="", namespace=NS, **fields):
    body = {"timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "level": "INFO", "msg": msg, **fields}
    res = {"k8s.namespace.name": namespace, "service.name": service, "telemetry.source": source}
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service, "Body": json.dumps(body),
            "ResourceAttributes": res, "SeverityText": "", "LogAttributes": {}}


def start(root):
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    port = free_port()
    name = f"audit-export-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
    for _ in range(90):
        try:
            if ch(port, "SELECT 1").strip() == "1":
                break
        except Exception:
            time.sleep(1)
    else:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        return None, None
    ch(port, ddl)
    return port, name


def fires(port, where, rows):
    ch(port, "TRUNCATE TABLE otel_logs")
    if rows:
        ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
    return int(ch(port, f"SELECT count() FROM otel_logs WHERE {where}").strip()) > 0


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    got = render(root)
    if got:
        spec, query = got
        where = spec["where"]
        port, name = start(root)
        if port is None:
            check(False, "ClickHouse never answered")
        else:
            try:
                now = dt.datetime.now(dt.timezone.utc)
                ago = lambda **k: now - dt.timedelta(**k)
                fail = lambda ts, svc, src="", ep="https://collector.example:4318", ns=NS: row(
                    ts, BAD, svc, src, ns, endpoint=ep, error="connection refused", since=ts.strftime("%Y-%m-%dT%H:%M:%SZ"))
                ok = lambda ts, svc, src="", ns=NS: row(ts, OK, svc, src, ns, endpoint="https://collector.example:4318",
                                                  since=ts.strftime("%Y-%m-%dT%H:%M:%SZ"), failedExports=7)
                cases = [
                    ("only failing", [fail(ago(minutes=10), "ctrl-a")], True),
                    ("failing, then recovered", [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=10), "ctrl-a")], False),
                    ("two services, one recovered", [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=10), "ctrl-a"),
                                                     fail(ago(minutes=30), "ctrl-b")], True),
                    ("a failure line 3 hours old", [fail(ago(hours=3), "ctrl-a")], False),
                    ("the hourly repeat, recovery older than the repeat", [fail(ago(minutes=100), "ctrl-a"), ok(ago(minutes=80), "ctrl-a"),
                                                                           fail(ago(minutes=70), "ctrl-a"), fail(ago(minutes=10), "ctrl-a")], True),
                    ("recovered, then failed again", [ok(ago(minutes=60), "ctrl-a"), fail(ago(minutes=20), "ctrl-a")], True),
                    ("the hourly repeat, then recovered", [fail(ago(minutes=70), "ctrl-a"), fail(ago(minutes=10), "ctrl-a"),
                                                           ok(ago(minutes=5), "ctrl-a")], False),
                    ("same service, two namespaces, one recovered", [fail(ago(minutes=40), "core-provider", ns="tenant-a"),
                                                                     ok(ago(minutes=10), "core-provider", ns="krateo-system")], True),
                    ("same service, two namespaces, both recovered", [fail(ago(minutes=40), "core-provider", ns="tenant-a"),
                                                                      ok(ago(minutes=10), "core-provider", ns="tenant-a"),
                                                                      ok(ago(minutes=9), "core-provider", ns="krateo-system")], False),
                    ("the same text on another source", [fail(ago(minutes=10), "ctrl-a", src="k8s-events")], False),
                    ("a different sentence", [row(ago(minutes=10), "audit records are being sent", "ctrl-a")], False),
                    ("nothing at all", [], False),
                ]
                for label, rows, want in cases:
                    check(fires(port, where, rows) == want, f"{label}: {'fires' if want else 'does not fire'}")
                if query:
                    ch(port, "TRUNCATE TABLE otel_logs")
                    rows = [fail(ago(minutes=10), "ctrl-a", ns="tenant-a", ep="https://collector.example:4318"), ok(ago(minutes=5), "ctrl-b")]
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    out = ch(port, query + " FORMAT TSV").strip().split("\n")
                    check(len(out) == 1 and "ctrl-a" in out[0] and "tenant-a" in out[0] and "https://collector.example:4318" in out[0]
                          and "connection refused" in out[0], f"the runbook query names the failing service, namespace, endpoint and error ({out})")
            finally:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
