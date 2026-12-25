#!/usr/bin/env python3
"""sre-widget-request-loop: the rendered Alert, and its where and runbook query run in ClickHouse over otel_traces.

The portal stops a widget's request loop and reports ONE span (snowplow#1913): name krateo.widget.read.loop, service
krateo-frontend, status ERROR, no HTTP status; attributes krateo.widget.resource, .namespace, .name (all three or none),
http.route, krateo.read_loop.params (a list of parameter NAMES) and krateo.read_loop.changes (1 to 25). The alert is a plain
count of those spans: Medium, core, source traces, above 1, 15m.

1. Render: core tier, source traces, Medium, above 1 over 15m, no groupBy (the widgets and routes are not bounded; the params
   are no label either), a runbook HyperDX accepts, the display name the portal shows.
2. Run, in a throwaway ClickHouse over otel_traces from a production cluster's own DDL:
   must count      the loop span of service krateo-frontend, with and without the widget attributes
   must NOT count  the same name from another service; another krateo-frontend span with status ERROR and no HTTP status
3. The runbook's query on the same rows groups by route and the widget's three names, shows an unknown widget as
   'not known', and counts, with first and last time, what it groups.
4. The tail sampler keeps the span: its error-status policy keeps status ERROR (tests/tailsampling-docker.py runs the case
   "portal request loop stopped"); here the policy is read from the chart's values.

Run: python3 tests/widget-request-loop-docker.py [repo-root]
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
DDL = "tests/fixtures/otel_traces.sql"
CHART = "charts/krateo-observability"
SAMPLER = "charts/otel-collector-tailsampling/values.yaml"
NAME = "sre-widget-request-loop"
NS = "krateo-system"
WANT = {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "Medium", "source": "traces",
        "displayName": "A portal widget kept sending requests and was stopped"}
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
        return None, None
    spec = docs[0]["spec"]
    for k, want in WANT.items():
        check(spec.get(k) == want, f"{NAME}: spec.{k} = {spec.get(k)!r}" + ("" if spec.get(k) == want else f", want {want!r}"))
    check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "value", "consecutiveWindows", "labels")),
          f"{NAME}: a plain count of spans, no groupBy")
    rb = spec.get("runbook", "")
    check(bool(rb) and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb)
          and len(spec.get("description", "")) + 2 + len(rb) <= 4096, f"{NAME}: runbook is set and HyperDX-safe ({len(rb)} characters)")
    m = re.search(r"(SELECT SpanAttributes\['http.route'\] AS route, .*? LIMIT 20) \.", rb)
    check(m is not None, f"{NAME}: the runbook carries a ready-to-paste query")
    return spec, (m.group(1) if m else None)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def row(ts, service, name, status="Error", **attrs):
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "TraceId": "%032x" % int(ts.timestamp() * 1e6), "SpanId": "%016x" % int(ts.timestamp() * 1e6),
            "ParentSpanId": "", "TraceState": "", "SpanName": name, "SpanKind": "Internal", "ServiceName": service,
            "ResourceAttributes": {"service.name": service}, "ScopeName": "snowplow/rum-ingest", "ScopeVersion": "",
            "SpanAttributes": {k.replace("__", "."): str(v) for k, v in attrs.items()}, "Duration": 5000000,
            "StatusCode": f"STATUS_CODE_{status.upper()}", "StatusMessage": "stopped", "Events.Timestamp": [], "Events.Name": [],
            "Events.Attributes": [], "Links.TraceId": [], "Links.SpanId": [], "Links.TraceState": [], "Links.Attributes": []}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    spec, query = render(root)
    # the tail sampler keeps a span whose status is ERROR: the loop span has no HTTP status to rescue it otherwise
    sampler = yaml.safe_load((root / SAMPLER).read_text())
    found = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("name") == "error-status":
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(sampler)
    check(any(p.get("type") == "status_code" and "ERROR" in (p.get("status_code") or {}).get("status_codes", []) for p in found),
          "the tail sampler's error-status policy keeps status ERROR, so the loop span reaches otel_traces")
    if not spec:
        print(f"\n{FAILS} failure(s)")
        sys.exit(1)
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    port = free_port()
    name = f"widget-loop-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if ch(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            check(False, "ClickHouse never answered")
            return
        ch(port, ddl)
        now = dt.datetime.now(dt.timezone.utc)
        t = lambda m: now - dt.timedelta(minutes=m)
        loop = "krateo.widget.read.loop"
        widget = dict(krateo__widget__resource="buttons", krateo__widget__namespace="demo", krateo__widget__name="save")
        rows = [
            row(t(50), "krateo-frontend", loop, http__route="/call", krateo__read_loop__changes=25, **widget),
            row(t(30), "krateo-frontend", loop, http__route="/call", krateo__read_loop__changes=12, **widget),
            row(t(20), "krateo-frontend", loop, http__route="/call", krateo__read_loop__changes=3,
                krateo__widget__resource="panels", krateo__widget__namespace="demo", krateo__widget__name="main"),
            row(t(10), "krateo-frontend", loop, http__route="/other", krateo__read_loop__changes=7),            # widget not known
            row(t(9), "krateo-frontend", loop, http__route="/other", krateo__read_loop__changes=9),             # widget not known
            row(t(8), "someone-else", loop, http__route="/call"),                                              # another service
            row(t(7), "krateo-frontend", "krateo.widget.fetch", http__route="/call"),                           # ERROR, no HTTP status
            row(t(6), "krateo-frontend", "krateo.page.ready", status="Unset", http__route="/call"),
        ]
        ch(port, "INSERT INTO otel_traces FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
        n = int(ch(port, f"SELECT count() FROM otel_traces WHERE ({spec['where']})").strip())
        check(n == 5, f"the where counts the 5 loop spans of krateo-frontend, not another service's, not another frontend error ({n})")
        if query:
            out = [l.split("\t") for l in ch(port, query + " FORMAT TSV").strip().split("\n") if l]
            got = {(r[0], r[1], r[2], r[3]): (int(r[4]), int(r[5])) for r in out}
            want = {("/call", "buttons", "demo", "save"): (2, 25), ("/call", "panels", "demo", "main"): (1, 3),
                    ("/other", "not known", "not known", "not known"): (2, 9)}
            check(got == want, f"the runbook query groups by route and the widget's three names, an unknown widget is 'not known': {got}")
            check(all(r[6] <= r[7] for r in out) and out and out[0][4] == "2", "first <= last, the most frequent first")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
