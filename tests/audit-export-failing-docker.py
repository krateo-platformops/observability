#!/usr/bin/env python3
"""sre-audit-export-failing: the rendered Alert, and its where run in ClickHouse over the two lines a program writes.

From core-provider 2.13.185 (and every composition controller) a program whose audit records cannot reach the OTLP endpoint
writes ERROR "audit records are not reaching the OTLP endpoint" (endpoint, error, since) when it starts and at most once an
hour while it lasts, and INFO "audit records reach the OTLP endpoint again" (endpoint, since, failedExports) when it ends.
The alert fires while a failure line of the last 2 hours is NEWER than the latest recovery line of the SAME pod (paired by the pod's name), and only a failure line older than 5 minutes counts (0.1.128): a failure and its recovery a few seconds apart never fire.
A second vocabulary (authn 0.84.0): JSON lines "OTLP export failed" / "OTLP export works again" (only signal audit counts, compared per
pod and signal; msg and signal are read and no other field, so any program that writes the two sentences counts) and "audit records dropped: the export queue was full" (red for 24 hours). The runbook's two sum queries
are run too: recordsLost is the total of the whole outage (highest per outage, never added), recordsDropped is added up.
A third one (0.1.139), of a program that sends with the OpenTelemetry SDK's own sender: "otel export/sdk error", with the cause in err. The sender gives the
request up and writes no recovery line, so one line whose err names an address that ends in /v1/logs counts at once, for 24 hours. The lines are a program's own
(tests/fixtures/otel-export-error-lines.jsonl: seven, written while its collector was replaced; three are about /v1/logs, four about /v1/traces).
A fourth one (0.1.139): "audit records were not delivered before the process exited", written by core-provider and the composition controllers when they stop with records left. Bound to their containers, only with
notDelivered above 0, for 24 hours. tests/fixtures/audit-export-shutdown-lines.jsonl is MADE FROM THE SOURCE (core-provider 2.13.203), not read from a running program: replace it when there is a real line.

A fifth one (0.1.139): the plain line Go's log writes for an SDK sender without an error handler, 2026/12/29 07:30:23 Post "http://.../v1/logs": CAUSE. A rest-dynamic-controller sends only audit records over OTLP logs, so from its
image the line counts at once, for 24 hours. core-provider writes the same line about its ordinary log export: that one must stay silent. tests/fixtures/rest-controller-export-lines.jsonl: two lines of a real rest-dynamic-controller 1.24.2
whose collector was away, two of a real core-provider, as written. tests/fixtures/rest-controller-export-forms.jsonl: the other wordings (no answer, busy, a wrong address, stored in part) are MADE FROM THE SOURCE
(otlploghttp v0.23.0 client.go and internal/retry, sdk/log v1.47.0 exporter.go, the versions of rest-dynamic-controller 1.24.2), not read from a running program; so are the forms of its traces and metrics, which must stay silent.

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
4. Per pod (0.1.130): the lines of one pod are paired by the pod's name, per signal, so one instance's recovery does not hide another's failure
   (service and namespace separate two lines only when both lines carry them and they differ; a line without a pod name is never closed by a pod's line), and a
   pod the cluster collector proves GONE (k8s.pod.phase reported in the last 2 hours, not in the last 15 minutes, other pods of its
   namespace reported in the last 15 minutes) stops counting. Every other case keeps the 2 hours: no reading of the pod, a cluster collector
   that is down, a namespace with no other pod reporting, a pod name the log row does not carry. The cases are below; the cost of the where
   is measured on a table of 12.1 million gauge points (400 pods every 30 s for 7 days, and another metric) and bounded.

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
import chart_schema
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
SDK_LINES = "tests/fixtures/otel-export-error-lines.jsonl"  # as the program wrote them, not made up
EXIT_LINES = "tests/fixtures/audit-export-shutdown-lines.jsonl"  # text from the source, no real line yet
PLAIN_LINES = "tests/fixtures/rest-controller-export-lines.jsonl"  # as the programs wrote them
PLAIN_FORMS = "tests/fixtures/rest-controller-export-forms.jsonl"  # made from the source
CHART = "charts/krateo-observability"
NAME = "sre-audit-export-failing"
NS = "krateo-system"
BAD = "audit records are not reaching the OTLP endpoint"
OK = "audit records reach the OTLP endpoint again"
WANT = {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "High"}
# the part of the where that says which recovery line fits a failure line
TOLERANT = "(pod != '' AND (r.1 = ServiceName OR r.1 = '' OR ServiceName = '') AND (r.2 = namespace OR r.2 = '' OR namespace = ''))"
FAILS = 0
# The control: the same two kinds of line grouped by service, namespace and signal, without the pod. A line that lacks one of the two is another group there.
BY_SERVICE = (
    "(SELECT count() FROM (SELECT ServiceName, ResourceAttributes['k8s.namespace.name'] AS namespace, maxIf(Timestamp, (JSONExtractString(Body, 'msg') = 'audit records are not reaching the OTLP endpoint' OR (JSONExtractString(Body, 'msg') = 'OTLP export failed' AND JSONExtractString(Body, 'signal') = 'audit'))) "
    "AS failing_at, maxIf(Timestamp, (JSONExtractString(Body, 'msg') = 'audit records reach the OTLP endpoint again' OR (JSONExtractString(Body, 'msg') = 'OTLP export works again' AND JSONExtractString(Body, 'signal') = 'audit'))) AS again_at "
    "FROM otel_logs WHERE ResourceAttributes['telemetry.source'] = '' AND (hasAllTokens(lower(Body), ['audit', 'records', 'otlp', 'endpoint']) OR hasAllTokens(lower(Body), ['otlp', 'export'])) "
    "AND ((JSONExtractString(Body, 'msg') IN ('audit records are not reaching the OTLP endpoint', 'audit records reach the OTLP endpoint again')) OR (JSONExtractString(Body, 'msg') IN ('OTLP export failed', 'OTLP export works again') AND JSONExtractString(Body, 'signal') = 'audit')) "
    "AND Timestamp >= now() - INTERVAL 7200 SECOND GROUP BY ServiceName, namespace, JSONExtractString(Body, 'signal') "
    "HAVING failing_at > again_at)) > 0")


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def names_a_service(where):
    """Whether the where compares ServiceName (or r.1, the service of a recovery in the list) with a text that is not empty."""
    col, op = r"\b(?:ServiceName|r\.1)", r"(?:=|!=|<>|(?:NOT\s+)?(?:IN|I?LIKE))"
    return bool(re.search(rf"{col}\s*{op}\s*[(\[]?\s*'[^']|\w'\s*(?:=|!=|<>)\s*{col}|\w+\(\s*{col}\s*,\s*'[^']", where))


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
    check(where.startswith("((SELECT count() FROM (SELECT ServiceName, namespace, pod, failing_at, groupArray((ServiceName, namespace, again_at)) OVER (PARTITION BY pod, sig) AS recoveries FROM (")
          and "AND Timestamp < now() - INTERVAL 300 SECOND) AS failing_at" in where and TOLERANT in where and "recoveries) AND (namespace, pod) NOT IN (SELECT n, p FROM (" in where
          and ")) > 0 OR (SELECT count() FROM otel_logs WHERE" in where and where.endswith("INTERVAL 86400 SECOND) > 0)"),
          f"{NAME}: the where pairs the lines of one pod by the pod's name (and the signal), lets a failure line count once it is 5 minutes old, drops a pod that is gone, and counts the dropped lines of a day")
    check("MetricName = 'k8s.pod.phase'" in where and "INTERVAL 7200 SECOND GROUP BY ns, p" in where and "last_seen < now() - INTERVAL 900 SECOND AND ns_last >= now() - INTERVAL 900 SECOND" in where,
          f"{NAME}: a pod is gone when the cluster collector reported it in 2 hours, not in 15 minutes, and reported others of its namespace in 15 minutes")
    check("otel_metrics_sum" not in where and "container.cpu" not in where, f"{NAME}: the node agents' metrics are not read")
    check("ResourceAttributes['telemetry.source'] = ''" in where, f"{NAME}: the where reads the filelog source")
    check(not names_a_service(where), f"{NAME}: not tied to one service name (no service is compared with a text other than the empty one)")
    for planted in ("ServiceName = 'authn'", "ServiceName IN ('authn')", "ServiceName LIKE 'auth%'", "r.1 = 'authn'", "'authn' = ServiceName"):
        check(names_a_service(f"{where} AND {planted}"), f"{NAME}: control: the same where with AND {planted} is found")
    check("INTERVAL 7200 SECOND" in where, f"{NAME}: the window is 2 hours")
    rb = spec.get("runbook", "")
    check(bool(rb) and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb)
          and len(spec.get("description", "")) + 2 + len(rb) <= 4096, f"{NAME}: runbook is set and HyperDX-safe ({len(rb)} characters)")
    check(spec.get("description", "").startswith("The query in this alert's where only checks"),
          f"{NAME}: the description starts by saying the evidence is the runbook query")
    m = re.search(r"(SELECT Timestamp, ServiceName, .*? LIMIT 20) \.", rb)
    check(m is not None, f"{NAME}: the runbook carries a ready-to-paste query")
    lost = re.search(r"(SELECT ServiceName, namespace, sum\(unsent\).*?) \. ", rb)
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
    res = {k: v for k, v in res.items() if v}  # an empty argument is an attribute the line does not carry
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
    # the gauge table is the one the chart's schema Job makes (TimeUnix is a DateTime, whole seconds; its own ORDER BY and PARTITION BY), never a copy
    step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_metrics_gauge.sql"))
    ch(port, re.sub(r"\n\s*TTL [^\n]*", "", step).rstrip().rstrip(";"))
    return port, name


def phase(ts, namespace, pod, metric="k8s.pod.phase", service="otel-collector-deployment"):
    """One reading of the cluster collector (k8s_cluster, every 30 s): a gauge point of the pod, as the table stores it."""
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "TimeUnix": ts.strftime("%Y-%m-%d %H:%M:%S"), "ServiceName": service,
            "MetricName": metric, "Value": 2, "Attributes": {},
            "ResourceAttributes": {"k8s.namespace.name": namespace, "k8s.pod.name": pod, "k8s.pod.uid": "uid-" + pod}}


def fires(port, where, rows, readings=()):
    ch(port, "TRUNCATE TABLE otel_logs")
    ch(port, "TRUNCATE TABLE otel_metrics_gauge")
    if readings:
        ch(port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, Attributes, TimeUnix, Value) FORMAT JSONEachRow",
           "\n".join(json.dumps({k: v for k, v in r.items() if k != "Timestamp"}) for r in readings))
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
                fail = lambda ts, svc, src="", ep="https://collector.example:4318", ns=NS, pod="pod-1": row(
                    ts, BAD, svc, src, ns, pod=pod, endpoint=ep, error="connection refused", since=ts.strftime("%Y-%m-%dT%H:%M:%SZ"))
                ok = lambda ts, svc, src="", ns=NS, pod="pod-1": row(ts, OK, svc, src, ns, pod=pod, endpoint="https://collector.example:4318",
                                                  since=ts.strftime("%Y-%m-%dT%H:%M:%SZ"), failedExports=7)
                axf = lambda ts, lost, signal="audit", ns=NS, svc="authn", pod="pod-1": row(
                    ts, "OTLP export failed", svc, "", ns, pod=pod, signal=signal, endpoint="https://collector.example:4318",
                    errorClass="connection", failures=3, recordsLost=lost, recordsRejected=0)
                axo = lambda ts, lost, signal="audit", ns=NS, svc="authn", pod="pod-1": row(
                    ts, "OTLP export works again", svc, "", ns, pod=pod, signal=signal, endpoint="https://collector.example:4318",
                    downFor="30m", recordsLost=lost)
                drop = lambda ts, n, src="", ns=NS, svc="authn": row(
                    ts, "audit records dropped: the export queue was full", svc, src, ns, recordsDropped=n)
                def raw(ts, text, pod="pod-1"):
                    """A line of another program exactly as it writes it: the where may read msg and signal, and nothing else of it."""
                    r = row(ts, "", "another-program", pod=pod)
                    r["Body"] = text
                    return r
                def zl(ts, level, message, pod="pod-1", **fields):
                    """authn's line as zerolog writes it: service, the fields, the time as a number, and the text last, in the field "message"."""
                    r = row(ts, "", "authn", pod=pod)
                    r["Body"] = json.dumps({"level": level, "service": "authn", **fields, "time": int(ts.timestamp()), "message": message}, separators=(",", ":"))
                    return r
                zf = lambda ts, n=10, signal="audit", pod="pod-1": zl(ts, "error", "OTLP export failed", pod, signal=signal, endpoint="collector.example:4318",
                                                                     errorClass="connection", failures=3, **({"recordsLost": n} if signal == "audit" else {}))
                zo = lambda ts, n=10, signal="audit", pod="pod-1": zl(ts, "info", "OTLP export works again", pod, signal=signal, endpoint="collector.example:4318",
                                                                     downFor=1800000, failuresSinceLastLine=0, **({"recordsLost": n} if signal == "audit" else {}))
                zd = lambda ts, n: zl(ts, "error", "audit records dropped: the export queue was full", signal="audit", recordsDropped=n)
                raw_fail = '{"level":"WARN","msg":"OTLP export failed","work_origin":"unknown","signal":"audit","failed_for_seconds":0,"err":"x"}'
                raw_ok = '{"level":"WARN","msg":"OTLP export works again","signal":"audit","failed_for_seconds":1805}'
                raw_logs = raw_fail.replace('"signal":"audit"', '"signal":"logs"')
                sdk = (root / SDK_LINES).read_text().splitlines()
                sdk_logs, sdk_traces = [x for x in sdk if "/v1/logs" in x], [x for x in sdk if "/v1/traces" in x]
                check(len(sdk) == 7 and len(sdk_logs) == 3 and len(sdk_traces) == 4, f"the saved lines: 7, of them 3 about /v1/logs and 4 about /v1/traces ({len(sdk)}, {len(sdk_logs)}, {len(sdk_traces)})")
                def sdkline(ts, err, msg="otel export/sdk error"):
                    return raw(ts, json.dumps({"time": "2026-12-28T22:27:33Z", "level": "WARN", "msg": msg, "work_origin": "unknown", "err": err}, separators=(",", ":")))
                other_source = raw(ago(minutes=10), sdk_logs[0])
                other_source["ResourceAttributes"]["telemetry.source"] = "k8s-events"
                over_otlp = dict(raw(ago(minutes=10), sdk_logs[0]), ScopeName="example/library")
                at_exit = (root / EXIT_LINES).read_text().splitlines()
                def left(ts, k=0, container="core-provider", source="", scope="", mark="", **fields):
                    """A line of a program that stops with records left, from the container that writes it."""
                    r = raw(ts, json.dumps({**json.loads(at_exit[k]), **fields}))
                    r["ResourceAttributes"].update({"k8s.container.name": container, "telemetry.source": source, **({"krateo.identity.unverified": mark} if mark else {})})
                    return dict(r, ScopeName=scope)
                def seen(pod, last, first=110, ns=NS, step=0.5):
                    """The cluster collector reports the pod (k8s.pod.phase) every 30 s, from `first` to `last` minutes ago."""
                    out, m = [], first
                    while m >= last:
                        out.append(phase(ago(minutes=m), ns, pod))
                        m -= step
                    return out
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
                    # authn's own lines: the text is in "message", there is no "msg"
                    ("message field: the audit export fails", [zf(ago(minutes=10))], True),
                    ("message field: failed and works again", [zf(ago(minutes=40)), zo(ago(minutes=10))], False),
                    ("message field: only the traces export fails", [zf(ago(minutes=10), signal="traces")], False),
                    ("message field: one pod works again, another still fails", [zf(ago(minutes=40)), zo(ago(minutes=10), pod="pod-2")], True),
                    ("message field: a failure line 20 s old waits", [zf(ago(seconds=20))], False),
                    ("message field: records dropped, the queue was full", [zd(ago(minutes=10), 5)], True),
                    ("message field: records dropped 25 hours ago", [zd(ago(hours=25), 5)], False),
                    ("message field: a text about it", [zl(ago(minutes=10), "warn", "seen: OTLP export failed", signal="audit"),
                                                        zl(ago(minutes=9), "warn", "seen: audit records dropped: the export queue was full", signal="audit")], False),
                    # the same two sentences from another program, with other fields and level WARN (0.1.130)
                    ("another program: its audit export fails", [raw(ago(minutes=10), raw_fail)], True),
                    ("another program: the audit export failed and works again", [raw(ago(minutes=40), raw_fail), raw(ago(minutes=9), raw_ok)], False),
                    ("another program: the same failure with signal logs", [raw(ago(minutes=10), raw_logs)], False),
                    ("another program: a recovery with signal logs does not close an audit failure", [raw(ago(minutes=40), raw_fail),
                                                                                                    raw(ago(minutes=9), raw_ok.replace('"signal":"audit"', '"signal":"logs"'))], True),
                    ("another program: one pod works again, another still fails", [raw(ago(minutes=40), raw_fail), raw(ago(minutes=9), raw_ok, pod="pod-2")], True),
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
                    # the OpenTelemetry SDK's own sender (0.1.139): the saved lines, then other shapes of the same line
                    ("sdk sender: all seven saved lines", [raw(ago(minutes=10, seconds=-k), x) for k, x in enumerate(sdk)], True),
                    *[(f"sdk sender: saved line about /v1/logs, number {k + 1} alone", [raw(ago(minutes=10), x)], True) for k, x in enumerate(sdk_logs)],
                    *[(f"sdk sender: saved line about /v1/traces, number {k + 1} alone", [raw(ago(minutes=10), x)], False) for k, x in enumerate(sdk_traces)],
                    ("sdk sender: the four saved lines about /v1/traces together", [raw(ago(minutes=10, seconds=-k), x) for k, x in enumerate(sdk_traces)], False),
                    ("sdk sender: written 10 s ago (no 5 minutes)", [raw(ago(seconds=10), sdk_logs[0])], True),
                    ("sdk sender: 23 hours ago", [raw(ago(hours=23), sdk_logs[0])], True),
                    ("sdk sender: 25 hours ago", [raw(ago(hours=25), sdk_logs[0])], False),
                    ("sdk sender: a recovery line of the same pod does not close it", [raw(ago(minutes=40), sdk_logs[0]), raw(ago(minutes=9), raw_ok)], True),
                    ("sdk sender: the pod is gone", [raw(ago(minutes=40), sdk_logs[0])], True, seen("pod-1", 20) + seen("pod-9", 0)),
                    ("sdk sender: the collector's answer, not a failed connection", [sdkline(ago(minutes=10), "the collector at http://collector.example:4318/v1/logs answered 404 Not Found")], True),
                    ("sdk sender: the answer in the exporter's own words", [sdkline(ago(minutes=10), "failed to send logs to http://collector.example:4318/v1/logs: 400 Bad Request (body: (empty))")], True),
                    ("sdk sender: an answer about /v1/metrics", [sdkline(ago(minutes=10), "the collector at http://collector.example:4318/v1/metrics answered 404 Not Found")], False),
                    ("sdk sender: an address that only begins like it", [sdkline(ago(minutes=10), 'Post "http://collector.example:4318/v1/logs-other": connection refused')], False),
                    ("sdk sender: a cause without an address does not count", [sdkline(ago(minutes=10), "the export ended: context deadline exceeded")], False),
                    ("sdk sender: a text that quotes the line", [sdkline(ago(minutes=10), json.loads(sdk_logs[0])["err"], msg="seen: otel export/sdk error")], False),
                    ("sdk sender: the same line on another source", [other_source], False),
                    ("sdk sender: the same line sent over OTLP", [over_otlp], False),
                    # per pod (0.1.130): one instance's recovery does not hide another's failure
                    ("pods: pod-1 failing, pod-2 of the same program recovered", [fail(ago(minutes=40), "ctrl-a", pod="pod-1"), ok(ago(minutes=10), "ctrl-a", pod="pod-2")], True),
                    ("pods: both recovered", [fail(ago(minutes=40), "ctrl-a", pod="pod-1"), ok(ago(minutes=10), "ctrl-a", pod="pod-1"),
                                              fail(ago(minutes=30), "ctrl-a", pod="pod-2"), ok(ago(minutes=9), "ctrl-a", pod="pod-2")], False),
                    ("pods: pod-1 recovered, pod-2 never failed", [fail(ago(minutes=40), "ctrl-a", pod="pod-1"), ok(ago(minutes=10), "ctrl-a", pod="pod-1")], False),
                    ("pods: a recovery of another pod before the failure does not close it", [ok(ago(minutes=40), "ctrl-a", pod="pod-2"), fail(ago(minutes=20), "ctrl-a", pod="pod-1")], True),
                    ("pods: authn, pod-1 failing, pod-2 works again", [axf(ago(minutes=40), 10, pod="pod-1"), axo(ago(minutes=10), 10, pod="pod-2")], True),
                    # a pod the cluster collector proves gone stops counting; anything else keeps the 2 hours
                    ("gone: failed 40 minutes ago, last reported 20 minutes ago, another pod of its namespace reports", [fail(ago(minutes=40), "ctrl-a")], False,
                     seen("pod-1", 20) + seen("pod-9", 0)),
                    ("gone: last reported 14 minutes ago (not yet proven)", [fail(ago(minutes=40), "ctrl-a")], True, seen("pod-1", 14) + seen("pod-9", 0)),
                    ("gone: last reported 16 minutes ago (proven)", [fail(ago(minutes=40), "ctrl-a")], False, seen("pod-1", 16) + seen("pod-9", 0)),
                    ("gone: still reported (a pod that fails and lives)", [fail(ago(minutes=40), "ctrl-a")], True, seen("pod-1", 0) + seen("pod-9", 0)),
                    ("gone: the node agent is down and the cluster collector is up (the pod is still reported)", [fail(ago(minutes=40), "ctrl-a")], True,
                     seen("pod-1", 0) + [phase(ago(minutes=m), NS, "pod-1", metric="container.cpu.time", service="otel-collector-daemonset") for m in (60, 40, 20)]),
                    ("gone: the cluster collector is down (nobody reported for 20 minutes)", [fail(ago(minutes=40), "ctrl-a")], True, seen("pod-1", 30) + seen("pod-9", 30)),
                    ("gone: no reading of the pod in 2 hours, others report", [fail(ago(minutes=40), "ctrl-a")], True, seen("pod-9", 0)),
                    ("gone: the pod's last reading is 3 hours old, others report", [fail(ago(minutes=40), "ctrl-a")], True,
                     [phase(ago(hours=3), NS, "pod-1")] + seen("pod-9", 0)),
                    ("gone: no other pod of its namespace reports (only another namespace)", [fail(ago(minutes=40), "ctrl-a")], True,
                     seen("pod-1", 20) + seen("pod-9", 0, ns="tenant-a")),
                    ("gone: another pod of its namespace reported only 16 minutes ago", [fail(ago(minutes=40), "ctrl-a")], True, seen("pod-1", 20) + seen("pod-9", 16)),
                    ("gone: the log row carries no pod name", [fail(ago(minutes=40), "ctrl-a", pod="")], True, seen("pod-1", 20) + seen("pod-9", 0)),
                    ("gone: readings of another metric of the pod are no proof", [fail(ago(minutes=40), "ctrl-a")], True,
                     [phase(ago(minutes=m), NS, "pod-1", metric="k8s.container.ready") for m in (60, 40, 20)] + seen("pod-9", 0)),
                    ("gone: a pod of ANOTHER namespace with the same name is no proof", [fail(ago(minutes=40), "ctrl-a", ns="tenant-a")], True,
                     seen("pod-1", 20, ns=NS) + seen("pod-9", 0, ns="tenant-a")),
                    ("gone: one pod gone, another of the same program still failing", [fail(ago(minutes=40), "ctrl-a", pod="pod-1"), fail(ago(minutes=30), "ctrl-a", pod="pod-2")], True,
                     seen("pod-1", 20) + seen("pod-2", 0) + seen("pod-9", 0)),
                    ("gone: a finished Job pod that was deleted", [fail(ago(minutes=40), "ctrl-a", pod="job-pod")], False, seen("job-pod", 20) + seen("pod-9", 0)),
                    ("gone: a finished Job pod that still exists (still reported)", [fail(ago(minutes=40), "ctrl-a", pod="job-pod")], True, seen("job-pod", 0) + seen("pod-9", 0)),
                    ("gone: dropped lines are not affected", [drop(ago(minutes=10), 5)], True, seen("pod-1", 20) + seen("pod-9", 0)),
                    # the lines of one pod are paired by the pod's name (a line may carry no service or no namespace); 24 minutes between the two lines
                    ("by pod: the failure line has no service", [fail(ago(minutes=40), ""), ok(ago(minutes=16), "ctrl-a")], False),
                    ("by pod: the failure line has no namespace", [fail(ago(minutes=40), "ctrl-a", ns=""), ok(ago(minutes=16), "ctrl-a")], False),
                    ("by pod: the failure line has neither", [fail(ago(minutes=40), "", ns=""), ok(ago(minutes=16), "ctrl-a")], False),
                    ("by pod: the recovery line has no service", [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=16), "")], False),
                    ("by pod: the recovery line has no namespace", [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=16), "ctrl-a", ns="")], False),
                    ("by pod: the recovery line has neither", [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=16), "", ns="")], False),
                    ("by pod: the failure line has no service, the recovery line no namespace", [fail(ago(minutes=40), ""), ok(ago(minutes=16), "ctrl-a", ns="")], False),
                    ("by pod: authn, the failure line has no service", [axf(ago(minutes=40), 10, svc=""), axo(ago(minutes=16), 10)], False),
                    ("by pod: authn, no service, and the recovery is of the traces export", [axf(ago(minutes=40), 10, svc=""), axo(ago(minutes=16), 10, signal="traces")], True),
                    ("by pod: no service, no recovery line", [fail(ago(minutes=40), "")], True),
                    ("by pod: no namespace, no recovery line", [fail(ago(minutes=40), "ctrl-a", ns="")], True),
                    ("by pod: no service, the recovery line is OLDER", [ok(ago(minutes=40), "ctrl-a"), fail(ago(minutes=16), "")], True),
                    ("by pod: no service, the recovery line is another pod's", [fail(ago(minutes=40), "", pod="pod-1"), ok(ago(minutes=16), "ctrl-a", pod="pod-2")], True),
                    ("by pod: no service, but both lines name a namespace and they differ", [fail(ago(minutes=40), "", ns="tenant-a"), ok(ago(minutes=16), "ctrl-a")], True),
                    ("by pod: no namespace, but both lines name a service and they differ", [fail(ago(minutes=40), "ctrl-a", ns=""), ok(ago(minutes=16), "ctrl-b")], True),
                    ("by pod: recovered, then a failure line without a service", [fail(ago(minutes=60), "ctrl-a"), ok(ago(minutes=40), "ctrl-a"), fail(ago(minutes=16), "")], True),
                    # a line without a pod name is never closed by the line of a pod, and holds for its 2 hours
                    ("no pod name: a recovery line of a pod does not close it", [fail(ago(minutes=40), "ctrl-a", pod=""), ok(ago(minutes=16), "ctrl-a")], True),
                    ("no pod name: a recovery line without a pod name, same service and namespace, does", [fail(ago(minutes=40), "ctrl-a", pod=""), ok(ago(minutes=16), "ctrl-a", pod="")], False),
                    ("no pod name: a recovery line without a pod name and without a service does not", [fail(ago(minutes=40), "ctrl-a", pod=""), ok(ago(minutes=16), "", pod="")], True),
                    ("no pod name, no service, no namespace", [fail(ago(minutes=40), "", ns="", pod="")], True),
                    ("no pod name: 3 hours old", [fail(ago(hours=3), "ctrl-a", pod="")], False),
                    # a pod that is gone, and a failure line that lacks one of the two
                    ("gone: the failure line has no service", [fail(ago(minutes=40), "")], False, seen("pod-1", 20) + seen("pod-9", 0)),
                    ("gone: the failure line has no namespace", [fail(ago(minutes=40), "ctrl-a", ns="")], False, seen("pod-1", 20) + seen("pod-9", 0)),
                    ("gone: the failure line has no namespace, the pod is still reported", [fail(ago(minutes=40), "ctrl-a", ns="")], True, seen("pod-1", 0) + seen("pod-9", 0)),
                    ("gone: the failure line has no namespace, a pod of that name lives in another namespace", [fail(ago(minutes=40), "ctrl-a", ns="")], True,
                     seen("pod-1", 20) + seen("pod-9", 0) + seen("pod-1", 0, ns="tenant-a")),
                    ("gone: neither namespace nor pod name in the failure line", [fail(ago(minutes=40), "ctrl-a", ns="", pod="")], True, seen("pod-1", 20) + seen("pod-9", 0)),
                    # a crash loop keeps its pod name; a Deployment whose new pods never become ready makes new names
                    ("crash loop: the same pod, a failure line at every start, reported", [fail(ago(minutes=60), "ctrl-a"), fail(ago(minutes=30), "ctrl-a"), fail(ago(minutes=6), "ctrl-a")], True,
                     seen("pod-1", 0)),
                    ("crash loop: new pod names, the old ones gone, the newest reported", [fail(ago(minutes=50), "ctrl-a", pod="pod-1"), fail(ago(minutes=30), "ctrl-a", pod="pod-2"),
                                                                                       fail(ago(minutes=7), "ctrl-a", pod="pod-3")], True,
                     seen("pod-1", 40) + seen("pod-2", 20) + seen("pod-3", 0) + seen("pod-9", 0)),
                    ("replacement: the old pod gone 16 minutes, the new pod's failure 6 minutes old (the successor started 10 minutes after): no gap", [fail(ago(minutes=30), "ctrl-a", pod="pod-1"), fail(ago(minutes=6), "ctrl-a", pod="pod-2")], True,
                     seen("pod-1", 16) + seen("pod-2", 0) + seen("pod-9", 0)),
                    ("replacement: the old pod gone 14 minutes (not yet proven), the new pod's failure 3 minutes old: no gap", [fail(ago(minutes=30), "ctrl-a", pod="pod-1"), fail(ago(minutes=3), "ctrl-a", pod="pod-2")], True,
                     seen("pod-1", 14) + seen("pod-2", 0) + seen("pod-9", 0)),
                    ("replacement: the old pod gone 16 minutes, the new pod's failure only 3 minutes old (the successor started 13 minutes after): a GAP of 3 minutes (a successor later than 10 minutes)", [fail(ago(minutes=30), "ctrl-a", pod="pod-1"), fail(ago(minutes=3), "ctrl-a", pod="pod-2")], False,
                     seen("pod-1", 16) + seen("pod-2", 0) + seen("pod-9", 0)),
                    # a quiet pod that fails writes one line an hour and is still reported
                    ("quiet but failing: lines 100 and 40 minutes ago, reported", [fail(ago(minutes=100), "ctrl-a"), fail(ago(minutes=40), "ctrl-a")], True, seen("pod-1", 0)),
                ]
                for case in cases:
                    label, rows, want = case[:3]
                    check(fires(port, where, rows, case[3] if len(case) > 3 else ()) == want, f"{label}: {'fires' if want else 'does not fire'}")
                cases = [
                    ("stopped with records left: core-provider", left(ago(minutes=10)), True),
                    ("stopped with records left: a composition controller", left(ago(minutes=10), 1, "widgets-v1-0-0-controller"), True),
                    ("stopped with records left: a controller of the pool", left(ago(minutes=10), 1, "controller"), True),
                    ("stopped with records left: core-provider under a release's name", left(ago(minutes=10), container="main-core-provider"), True),
                    ("stopped with records left: 10 s ago (no 5 minutes)", left(ago(seconds=10)), True),
                    ("stopped with records left: 23 hours ago", left(ago(hours=23)), True),
                    ("stopped with records left: 25 hours ago", left(ago(hours=25)), False),
                    ("stopped, an error but nothing left (notDelivered 0)", left(ago(minutes=10), notDelivered=0), False),
                    ("stopped with records left: another container writes the line", left(ago(minutes=10), container="web"), False),
                    ("stopped with records left: a container that only ends like it", left(ago(minutes=10), container="mycontroller"), False),
                    ("stopped with records left: a text that quotes the line", left(ago(minutes=10), msg="seen: audit records were not delivered before the process exited"), False),
                    ("stopped with records left: sent over OTLP", left(ago(minutes=10), scope="example/library"), False),
                    ("stopped with records left: with the mark of an unverified sender", left(ago(minutes=10), mark="true"), False),
                    ("stopped with records left: on another source", left(ago(minutes=10), source="k8s-events"), False),
                ]
                for label, one, want in cases:
                    check(fires(port, where, [one]) == want, f"{label}: {'fires' if want else 'does not fire'}")
                check(fires(port, where, [left(ago(minutes=40)), raw(ago(minutes=9), raw_ok)]), "stopped with records left: a recovery line of the same pod does not close it")
                for what, term, one in (("the containers", " AND match(ResourceAttributes['k8s.container.name'], '(^|-)(core-provider|controller)$')", left(ago(minutes=10), container="web")),
                                        ("the number of records", " AND JSONExtractInt(Body, 'notDelivered') > 0", left(ago(minutes=10), notDelivered=0))):
                    loose = where.replace(term, "")
                    check(loose != where and fires(port, loose, [one]), f"counter-test: without {what} the where fires on the line it leaves out")
                other_exit = where.replace("'audit records were not delivered before the process exited'", "'another sentence'")
                check(other_exit != where and not fires(port, other_exit, [left(ago(minutes=10))]), "counter-test: with another sentence in the where the line is silent")
                # the plain line of a sender without an error handler: the image decides whether it is about audit records
                plain = [json.loads(x) for x in (root / PLAIN_LINES).read_text().splitlines()]
                mine, others = [x["line"] for x in plain if x["image"].endswith("/rest-dynamic-controller")], [x["line"] for x in plain if x["image"].endswith("/core-provider")]
                check(len(mine) == 2 and len(others) == 2 and all("/v1/logs" in x for x in mine) and "/v1/logs" in others[0] and "/v1/metrics" in others[1], "the saved plain lines: two of a rest-dynamic-controller, two of core-provider (its logs, its metrics)")
                forms = [json.loads(x) for x in (root / PLAIN_FORMS).read_text().splitlines()]
                check(sum(x["want"] for x in forms) == 6 and sum(not x["want"] for x in forms) == 11, f"the forms from the source: 6 that count, 11 that do not ({len(forms)} lines)")
                RDC, CORE = "ghcr.io/krateo-platformops/rest-dynamic-controller", "ghcr.io/krateo-platformops/core-provider"
                def bare(ts, text, image=RDC, source="", scope="", mark=""):
                    r = raw(ts, text)
                    r["ResourceAttributes"].update({"telemetry.source": source, **({"container.image.name": image} if image else {}), **({"krateo.identity.unverified": mark} if mark else {})})
                    return dict(r, ScopeName=scope)
                cases = [
                    *[(f"plain line: a rest-dynamic-controller's saved line {k + 1}", bare(ago(minutes=10), x), True) for k, x in enumerate(mine)],
                    ("plain line: 10 s ago (no 5 minutes)", bare(ago(seconds=10), mine[0]), True),
                    ("plain line: 23 hours ago", bare(ago(hours=23), mine[0]), True),
                    ("plain line: 25 hours ago", bare(ago(hours=25), mine[0]), False),
                    ("plain line: the image from another registry", bare(ago(minutes=10), mine[0], "registry.example/mirror/rest-dynamic-controller"), True),
                    *[(f"plain line, from the source: {x['form']}", bare(ago(minutes=10), x["line"], x["image"]), x["want"]) for x in forms],
                    *[(f"plain line, from the source, quoted: {x['form']}", bare(ago(minutes=10), json.dumps({"level": "INFO", "msg": x["line"]})), False) for x in forms if x["want"]],
                    ("plain line: core-provider's saved line about its ordinary logs", bare(ago(minutes=10), others[0], CORE), False),
                    ("plain line: core-provider's saved line about its metrics", bare(ago(minutes=10), others[1], CORE), False),
                    ("plain line: the same metrics line from a rest-dynamic-controller", bare(ago(minutes=10), others[1]), False),
                    ("plain line: its traces", bare(ago(minutes=10), mine[0].replace("Post ", "traces export: Post ").replace("/v1/logs", "/v1/traces")), False),
                    ("plain line: a composition controller's image", bare(ago(minutes=10), mine[0], "ghcr.io/krateo-platformops/composition-dynamic-controller"), False),
                    ("plain line: an image that only ends like it", bare(ago(minutes=10), mine[0], "registry.example/my-rest-dynamic-controller"), False),
                    ("plain line: no image known", bare(ago(minutes=10), mine[0], ""), False),
                    ("plain line: an address that only begins like it", bare(ago(minutes=10), mine[0].replace("/v1/logs", "/v1/logs-other")), False),
                    ("plain line: a text that quotes it", bare(ago(minutes=10), json.dumps({"level": "INFO", "service": "rest-dynamic-controller", "msg": "seen: " + mine[0]})), False),
                    ("plain line: sent over OTLP", bare(ago(minutes=10), mine[0], scope="example/library"), False),
                    ("plain line: with the mark of an unverified sender", bare(ago(minutes=10), mine[0], mark="true"), False),
                    ("plain line: on another source", bare(ago(minutes=10), mine[0], source="k8s-events"), False),
                ]
                for label, one, want in cases:
                    check(fires(port, where, [one]) == want, f"{label}: {'fires' if want else 'does not fire'}")
                no_image = where.replace(" AND match(ResourceAttributes['container.image.name'], '(^|/)rest-dynamic-controller$')", "")
                check(no_image != where and fires(port, no_image, [bare(ago(minutes=10), others[0], CORE)]), "counter-test: without the image the where fires on core-provider's line about its ordinary logs")
                for x in (x for x in forms if x["image"] == CORE):
                    check(fires(port, no_image, [bare(ago(minutes=10), x["line"], CORE)]), f"counter-test: without the image the where fires on {x['form']}")
                loose = where.replace("^[0-9/]+ [0-9:]+ (((processor", "^[0-9/]+ [0-9:]+ .*(((processor")
                for x in (x for x in forms if x["image"] != CORE and "busy" in x["form"] and not x["want"]):
                    check(loose != where and fires(port, loose, [bare(ago(minutes=10), x["line"])]), f"counter-test: with anything allowed in front the where fires on {x['form']}")
                other_verb = where.replace("Post \"https?", "Put \"https?")
                check(where.count("Post \"https?") == 1, "the pattern names Post once")
                check(other_verb != where and not fires(port, other_verb, [bare(ago(minutes=10), x) for x in mine]), "counter-test: with another word in the pattern both saved lines are silent")
                if query:
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(x) for x in (bare(ago(minutes=10), mine[0]), bare(ago(minutes=9), others[0], CORE))))
                    seen_rows = [x for x in ch(port, query + " FORMAT TSV").split("\n") if x]
                    check(len(seen_rows) == 1 and "connection refused" in seen_rows[0] and "otel-collector-daemonset-audit" in seen_rows[0], f"plain line: the runbook query shows the rest-dynamic-controller's line with its cause, and not core-provider's ({len(seen_rows)} row(s))")
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(bare(ago(minutes=10), x["line"], x["image"])) for x in forms))
                    seen_rows = [x for x in ch(port, query + " FORMAT TSV").split("\n") if x]
                    missing = [x["form"] for x in forms if x["want"] and not any(json.dumps(x["line"])[1:-1].replace('\\"', '"') in r for r in seen_rows)]
                    check(not missing and len(seen_rows) == 7, f"plain line: the runbook query shows every form that counts, and only the line with 0 rejected besides ({len(seen_rows)} row(s), missing {missing})")
                # counter-tests: the where with one term changed gives the other answer on the same line, so the term is what decides
                any_signal = where.replace(" AND JSONExtractString(Body, 'signal') = 'audit'", "")
                check(any_signal != where and fires(port, any_signal, [raw(ago(minutes=10), raw_logs)]), "counter-test: without its signal terms the where fires on the line with signal logs")
                other_msg = where.replace("'OTLP export failed'", "'OTLP export did not work'")
                check(other_msg != where and not fires(port, other_msg, [raw(ago(minutes=10), raw_fail)]), "counter-test: with another sentence in the where the other program's failure is silent")
                only_msg = where.replace("if(JSONExtractString(Body, 'msg') = '', JSONExtractString(Body, 'message'), JSONExtractString(Body, 'msg'))", "JSONExtractString(Body, 'msg')")
                check(only_msg != where and fires(port, only_msg, [axf(ago(minutes=10), 10)]) and not fires(port, only_msg, [zf(ago(minutes=10))])
                      and not fires(port, only_msg, [zd(ago(minutes=10), 5)]), "counter-test: a where that reads only msg does not see the lines with the text in message")
                any_address = where.replace("'/v1/logs([\":]| answered |$)'", "'/v1/'")
                # two terms hold the address: the word filter (it wants the word logs) and the pattern. Each alone keeps the line about traces out, both loosened let it in
                any_word = lambda w: w.replace("['otel', 'export', 'sdk', 'error', 'v1', 'logs']", "['otel', 'export', 'sdk', 'error', 'v1']")
                trace_line = [raw(ago(minutes=10), sdk_traces[0])]
                check(any_address != where and not fires(port, any_address, trace_line), "counter-test: with the pattern loosened the word filter alone keeps a saved line about /v1/traces out")
                check(any_word(where) != where and not fires(port, any_word(where), trace_line), "counter-test: with the word filter loosened the pattern alone keeps a saved line about /v1/traces out")
                check(any_word(any_address) != any_address and fires(port, any_word(any_address), trace_line), "counter-test: without the address in both terms the where fires on a saved line about /v1/traces")
                other_sdk = where.replace("'otel export/sdk error'", "'otel export failed'")
                check(other_sdk != where and not fires(port, other_sdk, [raw(ago(minutes=10), x) for x in sdk]), "counter-test: with another sentence in the where the seven saved lines are silent")
                per_service = where.replace("OVER (PARTITION BY pod, sig)", "OVER (PARTITION BY sig)")
                check(per_service != where and not fires(port, per_service, [raw(ago(minutes=40), raw_fail), raw(ago(minutes=9), raw_ok, pod="pod-2")]),
                      "counter-test: without the pod in the partition one pod's recovery hides the other's failure")
                exact = where.replace(TOLERANT, "0")
                for what, kw in (("service", {"svc": ""}), ("namespace", {"svc": "ctrl-a", "ns": ""})):
                    check(exact != where and fires(port, exact, [fail(ago(minutes=40), **kw), ok(ago(minutes=16), "ctrl-a")]),
                          f"counter-test: when only exactly equal names pair, a failure line without a {what} stays open")
                any_pod = where.replace("(pod != '' AND ", "(")
                check(any_pod != where and not fires(port, any_pod, [fail(ago(minutes=40), "ctrl-a", pod=""), ok(ago(minutes=16), "", pod="")]),
                      "counter-test: without its pod name term the where closes a failure line that names no pod")
                one_ns = where.replace("ARRAY JOIN [ns, ''] AS n", "ARRAY JOIN [ns] AS n")
                check(one_ns != where and fires(port, one_ns, [fail(ago(minutes=40), "ctrl-a", ns="")], seen("pod-1", 20) + seen("pod-9", 0)),
                      "counter-test: without the empty namespace in the list of gone pods, a failure line without a namespace stays open")
                # the pair through its two hours, on the same rows: the control holds until the failure line is 2 hours old, the where is quiet
                for what, kw in (("service", {"svc": ""}), ("namespace", {"svc": "ctrl-a", "ns": ""})):
                    for age, held in ((30, True), (75, True), (118, True), (122, False)):
                        at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=age)
                        pair = [fail(at, **kw), ok(at + dt.timedelta(minutes=23, seconds=50), "ctrl-a")]
                        check(fires(port, BY_SERVICE, pair) == held,
                              f"control, no {what}, the failure line {age} minutes old and recovered: grouped by service and namespace it {'stays on' if held else 'has ended'}")
                        check(not fires(port, where, pair), f"no {what}, the failure line {age} minutes old and recovered: the where does not fire")
                check(not fires(port, BY_SERVICE, [fail(ago(minutes=40), "ctrl-a"), ok(ago(minutes=16), "ctrl-a")]), "control: with both names on both lines it ends with the recovery line")
                # the cost of the where (0.1.130): a realistic table, the cluster collector's pod readings of 7 days and a day of log rows around the failure lines.
                # 400 pods x one reading per 30 s x 7 days = 8.1 million points, plus other gauges of the same table that the where must not read.
                ch(port, "TRUNCATE TABLE otel_metrics_gauge")
                ch(port, "TRUNCATE TABLE otel_logs")
                ch(port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, Attributes, TimeUnix, Value) "
                         "SELECT map('k8s.namespace.name', if(number % 400 < 300, 'krateo-system', 'tenant-' || toString(number % 7)), 'k8s.pod.name', 'pod-' || toString(number % 400)), "
                         "'otel-collector-deployment', 'k8s.pod.phase', map(), now64(9) - toIntervalSecond(intDiv(number, 400) * 30), 2 FROM numbers(8100000)")
                ch(port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, Attributes, TimeUnix, Value) "
                         "SELECT map('k8s.namespace.name', 'krateo-system', 'k8s.pod.name', 'pod-' || toString(number % 400)), 'otel-collector-daemonset', 'container.cpu.time', map(), "
                         "now64(9) - toIntervalSecond(intDiv(number, 400) * 60), 1 FROM numbers(4000000)")
                ch(port, "INSERT INTO otel_logs (Timestamp, ServiceName, Body, ResourceAttributes) SELECT now64(9) - toIntervalSecond(number % 7000), 'ctrl-' || toString(number % 90), "
                         "'{\"level\":\"INFO\",\"msg\":\"reconciled\"}', map('k8s.namespace.name', 'krateo-system', 'k8s.pod.name', 'pod-' || toString(number % 400), 'telemetry.source', '') FROM numbers(300000)")
                ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in [fail(ago(minutes=40), "ctrl-a", pod="pod-1"), fail(ago(minutes=30), "ctrl-b", pod="pod-2")]))
                ch(port, "OPTIMIZE TABLE otel_metrics_gauge FINAL")
                stats = []
                for _ in range(3):
                    t0 = time.time()
                    res = json.loads(ch(port, f"SELECT count() AS n FROM otel_logs WHERE {where} FORMAT JSON"))
                    stats.append((time.time() - t0, res["statistics"]["rows_read"], res["statistics"]["bytes_read"], int(res["data"][0]["n"])))
                best = min(stats)
                print(f"cost of the where on 12.1 million gauge points and 300 thousand log rows: {best[0]:.2f} s, {best[1]} rows read, {best[2] / 1e6:.1f} MB, count {best[3]}")
                check(best[3] > 0, "the where still fires on the big table (two failing pods, both reported)")
                check(best[0] < 3.0, f"the where runs in under 3 seconds on the big table ({best[0]:.2f} s; every 15 minutes is fine, several seconds is not)")
                check(best[1] < 2_500_000, f"the where reads fewer than 2.5 million rows ({best[1]}): the pod readings of 2 hours, not of the 7 days, and no other gauge")
                if query:
                    ch(port, "TRUNCATE TABLE otel_logs")
                    rows = [fail(ago(minutes=10), "ctrl-a", ns="tenant-a", ep="https://collector.example:4318"), ok(ago(minutes=5), "ctrl-b")]
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    out = ch(port, query + " FORMAT TSV").strip().split("\n")
                    check(len(out) == 1 and "ctrl-a" in out[0] and "tenant-a" in out[0] and "https://collector.example:4318" in out[0]
                          and "connection refused" in out[0], f"the runbook query names the failing service, namespace, endpoint and error ({out})")
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", json.dumps(zf(ago(minutes=10))))
                    out = ch(port, query + " FORMAT TSV").strip().split("\n")
                    check(len(out) == 1 and "authn" in out[0] and "collector.example:4318" in out[0] and "connection" in out[0], f"the runbook query finds the line with the text in message ({out})")
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(raw(ago(minutes=10, seconds=-k), x)) for k, x in enumerate(sdk)))
                    out = ch(port, query + " FORMAT TSV").strip().split("\n")
                    check(len(out) == 3 and all("/v1/logs" in x and "connection refused" in x for x in out), f"the runbook query lists the 3 saved lines about /v1/logs with their cause, not the 4 others ({len(out)} rows)")
                    ch(port, "TRUNCATE TABLE otel_logs")
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", json.dumps(left(ago(minutes=10))))
                    out = ch(port, query + " FORMAT TSV").strip().split("\n")
                    check(len(out) == 1 and "3" in out[0].split("\t") and "collector.example:4318" in out[0], f"the runbook query lists the line of a program that stopped, with its number ({out})")
                if q_lost and q_drop:
                    def table(sql):
                        return [r.split("\t") for r in ch(port, sql + " FORMAT TSV").strip().split("\n") if r]
                    ch(port, "TRUNCATE TABLE otel_logs")
                    rows = [zf(ago(minutes=50), 10), zf(ago(minutes=49), 25), zo(ago(minutes=47), 25), zf(ago(minutes=30), 4), zd(ago(minutes=20), 5), zd(ago(minutes=10), 7)]
                    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
                    got_lost, got_drop = table(q_lost), table(q_drop)
                    check([r[-1] for r in got_lost] == ["29"] and [r[-1] for r in got_drop] == ["12"], f"text in message: 25 of one outage and 4 of the next are 29, 5 and 7 dropped are 12 ({got_lost}, {got_drop})")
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
