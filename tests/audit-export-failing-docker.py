#!/usr/bin/env python3
"""sre-audit-export-failing: the rendered Alert, and its where run in ClickHouse over the two lines a program writes.

From core-provider 2.13.185 (and every composition controller) a program whose audit records cannot reach the OTLP endpoint
writes ERROR "audit records are not reaching the OTLP endpoint" (endpoint, error, since) when it starts and at most once an
hour while it lasts, and INFO "audit records reach the OTLP endpoint again" (endpoint, since, failedExports) when it ends.
The alert fires while a failure line of the last 2 hours is NEWER than the latest recovery line of the SAME service, and only a failure line older than 5 minutes counts (0.1.128): a failure and its recovery a few seconds apart never fire.
A second vocabulary (authn 0.84.0): JSON lines "OTLP export failed" / "OTLP export works again" (only signal audit counts, compared per
service, namespace and signal) and "audit records dropped: the export queue was full" (red for 24 hours). The runbook's two sum queries
are run too: recordsLost is the total of the whole outage (highest per outage, never added), recordsDropped is added up.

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
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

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
    check(where.startswith("((SELECT count() FROM (SELECT ServiceName, namespace, sig, maxIf(ts, is_fail = 1 AND ts < now() - INTERVAL 300 SECOND) AS failing_at, max(rec_at) AS again_at FROM (")
          and "PARTITION BY ServiceName, namespace, sig" in where and "HAVING failing_at > again_at)) > 0 OR (SELECT count() FROM otel_logs WHERE" in where
          and where.endswith("INTERVAL 86400 SECOND) > 0)"),
          f"{NAME}: the where compares the lines per ServiceName, namespace and signal, lets a failure line count once it is 5 minutes old, and counts the dropped lines of a day")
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
    lost = re.search(r"(SELECT ServiceName, namespace, sum\(lost\).*?) \. ", rb)
    drop = re.search(r"(SELECT ServiceName, ResourceAttributes\['k8s.namespace.name'\] AS namespace, sum\(JSONExtractUInt\(Body, 'recordsDropped'\).*?) \. ", rb)
    check(lost is not None and drop is not None, f"{NAME}: the runbook carries the two queries that add the records up")
    return spec, (m.group(1) if m else None), (lost.group(1) if lost else None), (drop.group(1) if drop else None)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def row(ts, msg, service, source="", namespace=NS, pod="pod-1", **fields):
    body = {"timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "level": "INFO", "msg": msg, **fields}
    res = {"k8s.namespace.name": namespace, "service.name": service, "telemetry.source": source, "k8s.pod.name": pod}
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
        spec, query, q_lost, q_drop = got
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
                axf = lambda ts, lost, signal="audit", ns=NS, svc="authn": row(
                    ts, "OTLP export failed", svc, "", ns, signal=signal, endpoint="https://collector.example:4318",
                    errorClass="connection", failures=3, recordsLost=lost, recordsRejected=0)
                axo = lambda ts, lost, signal="audit", ns=NS, svc="authn": row(
                    ts, "OTLP export works again", svc, "", ns, signal=signal, endpoint="https://collector.example:4318",
                    downFor="30m", recordsLost=lost)
                drop = lambda ts, n, src="", ns=NS, svc="authn": row(
                    ts, "audit records dropped: the export queue was full", svc, src, ns, recordsDropped=n)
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
                    # the second vocabulary (authn): "OTLP export failed" / "OTLP export works again" / "dropped: the export queue was full"
                    ("authn: the audit export fails", [axf(ago(minutes=10), 10)], True),
                    ("authn: the audit export failed and works again", [axf(ago(minutes=40), 10), axo(ago(minutes=10), 10)], False),
                    ("authn: only the traces export fails", [axf(ago(minutes=10), 10, signal="traces")], False),
                    ("authn: the traces export fails, the audit one works again", [axf(ago(minutes=40), 10), axo(ago(minutes=30), 10),
                                                                                  axf(ago(minutes=10), 10, signal="traces")], False),
                    ("authn: the traces recovery does not close an audit failure", [axf(ago(minutes=40), 10), axo(ago(minutes=10), 10, signal="traces")], True),
                    ("authn: a failure line of another namespace stays open", [axf(ago(minutes=40), 10, ns="tenant-a"), axo(ago(minutes=10), 10)], True),
                    # five minutes (0.1.128): only a failure line older than 300 seconds counts; the latest recovery counts at any age
                    ("grace: failed 20 s ago, no recovery yet (checked between the failure and its recovery)", [fail(ago(seconds=20), "ctrl-a")], False),
                    ("grace: failed 4 minutes ago, no recovery", [fail(ago(minutes=4), "ctrl-a")], False),
                    ("grace: failed 6 minutes ago, no recovery", [fail(ago(minutes=6), "ctrl-a")], True),
                    ("grace: failed 6 minutes ago, recovered 20 s later (checked after both)", [fail(ago(minutes=6), "ctrl-a"), ok(ago(minutes=5, seconds=40), "ctrl-a")], False),
                    ("grace: failed 6 minutes ago, recovered 1 minute ago", [fail(ago(minutes=6), "ctrl-a"), ok(ago(minutes=1), "ctrl-a")], False),
                    ("grace: failed 6 and 1 minutes ago, no recovery", [fail(ago(minutes=6), "ctrl-a"), fail(ago(minutes=1), "ctrl-a")], True),
                    ("grace: failed 6 minutes ago, the recovery is another service's", [fail(ago(minutes=6), "ctrl-a"), ok(ago(minutes=1), "ctrl-b")], True),
                    ("grace: failed 6 minutes ago, the recovery is another namespace's", [fail(ago(minutes=6), "core-provider", ns="tenant-a"), ok(ago(minutes=1), "core-provider", ns="krateo-system")], True),
                    ("grace: failed, recovered, failed again 30 s ago", [fail(ago(minutes=20), "ctrl-a"), ok(ago(minutes=10), "ctrl-a"), fail(ago(seconds=30), "ctrl-a")], False),
                    ("grace: failed, recovered, failed again 6 minutes ago", [fail(ago(minutes=20), "ctrl-a"), ok(ago(minutes=10), "ctrl-a"), fail(ago(minutes=6), "ctrl-a")], True),
                    ("grace: failed, recovered, failed again 2 minutes ago", [fail(ago(minutes=20), "ctrl-a"), ok(ago(minutes=10), "ctrl-a"), fail(ago(minutes=2), "ctrl-a")], False),
                    ("grace: two namespaces, one failed 6 minutes ago, one 30 s ago", [fail(ago(minutes=6), "core-provider", ns="tenant-a"), fail(ago(seconds=30), "core-provider", ns="krateo-system")], True),
                    ("grace: two namespaces, one failed 30 s ago, one failed 6 minutes ago and recovered", [fail(ago(seconds=30), "core-provider", ns="tenant-a"),
                                                                                                       fail(ago(minutes=6), "core-provider", ns="krateo-system"), ok(ago(minutes=1), "core-provider", ns="krateo-system")], False),
                    ("grace: two services, both failed 30 s ago", [fail(ago(seconds=30), "ctrl-a"), fail(ago(seconds=30), "ctrl-b")], False),
                    ("grace: the hourly line, outage began 70 minutes ago, newest line 20 s ago", [fail(ago(minutes=70), "ctrl-a"), fail(ago(seconds=20), "ctrl-a")], True),
                    ("grace: the hourly line, first line ever 20 s ago", [fail(ago(seconds=20), "ctrl-a")], False),
                    ("grace: the hourly line, recovered 80 minutes ago, first line after it 70 minutes ago", [ok(ago(minutes=80), "ctrl-a"), fail(ago(minutes=70), "ctrl-a")], True),
                    ("grace: authn, failed 30 s ago", [axf(ago(seconds=30), 1)], False),
                    ("grace: authn, failed 6 minutes ago", [axf(ago(minutes=6), 1)], True),
                    ("grace: authn, failed 6 minutes ago, works again 1 minute ago", [axf(ago(minutes=6), 1), axo(ago(minutes=1), 1)], False),
                    ("grace: authn, failed 20 s ago, works again 10 s ago", [axf(ago(seconds=20), 1), axo(ago(seconds=10), 1)], False),
                    ("grace: authn, the traces export fails for 6 minutes (does not count)", [axf(ago(minutes=6), 1, signal="traces")], False),
                    ("grace: the dropped-records arm is not delayed (written 10 s ago)", [drop(ago(seconds=10), 5)], True),
                    ("dropped lines: the queue was full", [drop(ago(minutes=10), 5)], True),
                    ("dropped lines: 23 hours ago still fires", [drop(ago(hours=23), 5)], True),
                    ("dropped lines: 25 hours ago does not fire", [drop(ago(hours=25), 5)], False),
                    ("dropped lines: the same text on another source", [drop(ago(minutes=10), 5, src="k8s-events")], False),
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
                if q_lost and q_drop:
                    def table(sql):
                        return [r.split("\t") for r in ch(port, sql + " FORMAT TSV").strip().split("\n") if r]
                    ch(port, "TRUNCATE TABLE otel_logs")
                    rows = [axf(ago(minutes=50), 10), axf(ago(minutes=49), 25), axf(ago(minutes=48), 40), axo(ago(minutes=47), 40)]
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_rows = table(q_lost)
                    check(got_rows == [["authn", NS, "40"]], f"one outage, three failed lines (10, 25, 40) and works again (40): {got_rows}, not 115")
                    rows += [axf(ago(minutes=30), 7), axf(ago(minutes=29), 9), axo(ago(minutes=28), 9)]
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_rows = table(q_lost)
                    check(got_rows == [["authn", NS, "49"]], f"two outages (40 and 9) add up to 49: {got_rows}")
                    rows = [axf(ago(minutes=30), 7), axf(ago(minutes=29), 12, signal="traces")]
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_rows = table(q_lost)
                    check(got_rows == [["authn", NS, "7"]], f"an outage with no works-again line counts its last value, and a traces line not at all: {got_rows}")
                    rows = [axf(ago(minutes=30), 7, svc="authn"), axf(ago(minutes=20), 3)]
                    rows[1]["ResourceAttributes"]["k8s.pod.name"] = "pod-2"
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_rows = table(q_lost)
                    check(got_rows == [["authn", NS, "10"]], f"a pod that ended in an outage and its successor's outage add up (7 + 3): {got_rows}")
                    rows = [drop(ago(minutes=30), 5), drop(ago(minutes=20), 7), drop(ago(hours=30), 100), drop(ago(minutes=10), 1, src="k8s-events")]
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_rows = table(q_drop)
                    check(got_rows == [["authn", NS, "12"]], f"two dropped lines (5, 7) add up to 12, not the old one or the other source: {got_rows}")
            finally:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
