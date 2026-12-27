#!/usr/bin/env python3
"""Functional test of otel-collector-daemonset's span_metrics dimensions for krateo.page.ready.

Runs the RENDERED traces/slo processors and the RENDERED span_metrics connector (only its flush
interval is shortened, so the test does not wait 60 s) in the pinned collector image, feeds them
browser spans of service krateo-frontend (scope snowplow/rum-ingest) and a snowplow server span over
OTLP/HTTP, and reads the metric rows a file exporter writes.

Proves, each against a positive control in the same run:
  * krateo.page.ready spans with navigation type hard and in-app make separate rows that carry
    krateo.navigation.type;
  * an incomplete page (krateo.page.incomplete = bool true) has a row carrying the key, as the
    typed bool the connector copies, and its count sits in the overflow bucket (> 10000 ms);
  * a span without the flag has no krateo.page.incomplete key (and a span without a navigation type
    has no krateo.navigation.type key);
  * an abandoned krateo.page.ready produces no row (its twin without the flag does);
  * krateo.page.load and a snowplow server span keep exactly the row keys they had before;
  * krateo.page.widgets and krateo.page.widgets_errored are on no row;
  * krateo.widget.read.loop (ERROR, no HTTP status) makes no point in either span metric, a real ERROR
    span without an HTTP status still does, and the loop span still reaches the `traces` pipeline;
  * krateo.live.list.dropped (always ERROR) makes no point in either span metric and still reaches the
    `traces` pipeline; a span whose name only starts the same way still counts (the name is compared whole).

Second phase, same run: the metrics pipeline ALSO exports through the chart's own clickhouse/metrics
exporter (only the endpoint and credentials are replaced) to a real ClickHouse, and the checks read
otel_metrics_histogram / otel_metrics_sum there: the string the flag is stored as, mapContains for
rows without it, and the two SQL examples of docs/SLO.md ("Page ready per route"), extracted from the
document and run UNCHANGED with clickhouse-client --param_start / --param_end.

Run: python3 tests/span-metrics-dimensions-docker.py [repo-root]
Exit 0 = every check passed, 1 = at least one did not.
"""
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-daemonset"
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # the version tests/clickhouse-users-docker.py pins
BOUNDS = [25, 50, 100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000]
BASE_KEYS = {"service.name", "span.name", "status.code", "krateo.sli.error"}


def render(root):
    require_vendored(str(root / CHART))
    out = subprocess.run(["helm", "template", "gate", str(root / CHART), "-n", "krateo-system"],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return yaml.safe_load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def val(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    return {"stringValue": v}


SEQ = [0]


def span(name, ms, kind=1, error=False, **attrs):
    SEQ[0] += 1
    end = time.time_ns()
    return {**({"status": {"code": 2, "message": "stopped"}} if error else {}), "traceId": "%032x" % (end + SEQ[0]), "spanId": "%016x" % (end + SEQ[0]), "name": name, "kind": kind,
            "startTimeUnixNano": str(end - ms * 1_000_000), "endTimeUnixNano": str(end),
            "attributes": [{"key": k.replace("__", "."), "value": val(v)} for k, v in attrs.items()]}


def rs(service, scope, spans):
    return {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
            "scopeSpans": [{"scope": {"name": scope}, "spans": spans}]}


def spans():
    ready = lambda route, ms, nav=None, **kw: span(
        "krateo.page.ready", ms, http__route=route, **({"krateo__navigation__type": nav} if nav else {}),
        krateo__page__widgets=7, krateo__page__widgets_errored=1, **kw)
    fe = [
        ready("/dashboard", 800, "hard"),
        ready("/dashboard", 400, "in-app"),
        ready("/dashboard", 12500, "in-app", krateo__page__incomplete=True),
        ready("/nonav", 300),                                   # no navigation type, no flag
        ready("/twin", 200, "hard"),                            # the abandoned span's control
        ready("/twin", 200, "hard", krateo__interaction__abandoned=True),
        ready("/twin", 200, "hard", krateo__interaction__abandoned=True),
        ready("/abandoned-only", 200, "hard", krateo__interaction__abandoned=True),
        span("krateo.page.load", 900, http__route="/dashboard"),
        # a request loop the portal stopped: status ERROR, no HTTP status. A guard that did its job is
        # not a failed call, so it makes no point in either span metric (but reaches otel_traces).
        span("krateo.widget.read.loop", 5, error=True, http__route="/call", krateo__widget__resource="widgets",
             krateo__widget__namespace="demo", krateo__widget__name="w1", krateo__read_loop__changes=25),
        # the portal's report of a dropped live list: always ERROR, not counted as a failed call
        span("krateo.live.list.dropped", 5, error=True, http__route="/dashboard"),
        # control: another name with the same start counts
        span("krateo.live.list.dropped.other", 5, error=True, http__route="/dashboard"),
        # control: a real error span without an HTTP status still counts
        span("krateo.widget.fetch", 40, error=True, http__route="/call"),
    ]
    sp = [span("GET /call", 30, kind=2, http__route="/call", http__response__status_code=200)]
    return [rs("krateo-frontend", "snowplow/rum-ingest", fe), rs("snowplow", "snowplow.server", sp)]


def read_rows(path):
    """Metric rows grouped by (metric, attribute set), delta rows summed across flushes."""
    rows = {}
    if not path.exists():
        return rows
    for line in path.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
        for rm in json.loads(line).get("resourceMetrics", []):
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for kind in ("sum", "histogram"):
                        for dp in (m.get(kind) or {}).get("dataPoints", []):
                            attrs = {a["key"]: a["value"] for a in dp.get("attributes", [])}
                            key = (m["name"], json.dumps(attrs, sort_keys=True))
                            r = rows.setdefault(key, {"attrs": attrs, "count": 0, "buckets": None})
                            r["count"] += int(dp.get("count") or dp.get("asInt") or 0)
                            if "bucketCounts" in dp:
                                b = [int(x) for x in dp["bucketCounts"]]
                                r["buckets"] = b if r["buckets"] is None else [x + y for x, y in zip(r["buckets"], b)]
                                r["bounds"] = [int(float(x)) for x in dp.get("explicitBounds", [])]
    return rows


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = render(root)
    pipe = relay["service"]["pipelines"]["traces/slo"]
    # The `traces` pipeline's own processors, less k8sattributes (it needs the API server): the copy of
    # every span that goes on to otel_traces. The test's file exporter stands in for the load balancer.
    keep_procs = [p for p in relay["service"]["pipelines"]["traces"]["processors"] if p != "k8sattributes" and p not in pipe["processors"]]
    keep_all = [p for p in relay["service"]["pipelines"]["traces"]["processors"] if p != "k8sattributes"]
    conn = json.loads(json.dumps(relay["connectors"]["span_metrics"]))
    conn["metrics_flush_interval"] = "2s"
    ch_exporter = json.loads(json.dumps(relay["exporters"]["clickhouse/metrics"]))
    ch_exporter.update(endpoint="tcp://spanmetrics-ch:9000", username="default", password="")
    net = f"spanmetrics-net-{os.getpid()}"
    subprocess.run(["docker", "network", "create", net], check=True, capture_output=True)
    subprocess.run(["docker", "run", "-d", "--name", f"{net}-ch", "--network", net, "--network-alias", "spanmetrics-ch",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", CH_IMAGE], check=True, capture_output=True)
    for _ in range(60):
        if subprocess.run(["docker", "exec", f"{net}-ch", "clickhouse-client", "-q", "SELECT 1"], capture_output=True).returncode == 0:
            break
        time.sleep(1)
    sys.path.insert(0, str(root / "tests"))
    import chart_schema  # the metric tables come from the chart's schema Job: the chart's exporter creates none
    rc_schema, log_schema = chart_schema.make_tables(f"{net}-ch", root)
    if rc_schema != 0:
        raise SystemExit("the chart's schema Job failed: " + log_schema[-300:])
    cfg = {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {p: relay["processors"][p] for p in [*pipe["processors"], *keep_procs]},
        "connectors": {"span_metrics": conn},
        "exporters": {"file": {"path": "/out/metrics.json"}, "file/traces": {"path": "/out/traces.json"}, "clickhouse/metrics": ch_exporter},
        "service": {"pipelines": {
            "traces/slo": {"receivers": ["otlp"], "processors": pipe["processors"], "exporters": ["span_metrics"]},
            "traces": {"receivers": ["otlp"], "processors": keep_all, "exporters": ["file/traces"]},
            "metrics/slo": {"receivers": ["span_metrics"], "exporters": ["file", "clickhouse/metrics"]}}},
    }
    work = pathlib.Path(tempfile.mkdtemp(prefix="spanmetrics-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "relay.yaml").write_text(yaml.safe_dump(cfg))
    os.chmod(work / "relay.yaml", 0o644)
    port = free_port()
    name = f"spanmetrics-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--network", net, "-p", f"127.0.0.1:{port}:4318", "-e", "MY_POD_IP=0.0.0.0",
                    "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/relay.yaml"],
                   check=True, capture_output=True)
    body = json.dumps({"resourceSpans": spans()}).encode()
    rows = {}
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/traces", data=body, headers={"Content-Type": "application/json"}), timeout=5)
                break
            except Exception:
                time.sleep(1)
        for _ in range(30):
            time.sleep(1)
            rows = read_rows(work / "out" / "metrics.json")
            if sum(r["count"] for (m, _), r in rows.items() if m.endswith("calls")) >= 9:
                time.sleep(5)  # past one more flush, so a late row would show
                rows = read_rows(work / "out" / "metrics.json")
                break
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr[-1500:]
        time.sleep(4)  # the ClickHouse exporter's batch, after the last flush

        def ch(sql, *params):
            r = subprocess.run(["docker", "exec", f"{net}-ch", "clickhouse-client", *params, "--format", "TSV", "-q", sql],
                               capture_output=True, text=True)
            return r.stdout.strip() if r.returncode == 0 else "ERROR " + r.stderr.strip()[:300]
        tsv = lambda out: [l.split("\t") for l in out.splitlines()]
        H = "FROM otel_metrics_histogram WHERE MetricName = 'traces.span.metrics.duration' AND ServiceName = 'krateo-frontend' AND Attributes['span.name'] = 'krateo.page.ready'"
        cols = ch(f"SELECT Attributes['http.route'], Attributes['krateo.navigation.type'], mapContains(Attributes, 'krateo.page.incomplete'), "
                  f"Attributes['krateo.page.incomplete'], toString(sumForEach(BucketCounts)), mapKeys(Attributes) {H} GROUP BY Attributes ORDER BY 1, 2, 3")
        sql = re.findall(r"```sql\n(.*?)```", (root / "docs/SLO.md").read_text().split("### Page ready per route")[1].split("## 28-day rollup")[0], re.S)
        win = ("--param_start=2000-01-01 00:00:00", "--param_end=2100-01-01 00:00:00")
        ex = [ch(q, *win) for q in sql]
        keys = ch("SELECT DISTINCT arrayJoin(mapKeys(Attributes)) FROM otel_metrics_histogram ORDER BY 1")
    finally:
        subprocess.run(["docker", "rm", "-f", name, f"{net}-ch"], capture_output=True)
        subprocess.run(["docker", "network", "rm", net], capture_output=True)

    failed = [False]

    def check(ok, msg):
        failed[0] |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {msg}")

    def sv(r, k):
        v = r["attrs"].get(k)
        if v is None:
            return None
        return v["stringValue"] if "stringValue" in v else str(v["boolValue"]).lower()

    def hist(**want):
        return [r for (m, _), r in rows.items() if m.endswith("duration") and r.get("buckets") is not None
                and all(sv(r, k.replace("__", ".")) == v for k, v in want.items())]

    if not rows:
        print(logs)
    ready = hist(span__name="krateo.page.ready")
    print("page.ready rows:", [(sv(r, "http.route"), sv(r, "krateo.navigation.type"), r["attrs"].get("krateo.page.incomplete"), r["count"]) for r in ready])
    dash = {(sv(r, "krateo.navigation.type"), sv(r, "krateo.page.incomplete")): r for r in ready if sv(r, "http.route") == "/dashboard"}
    check(set(dash) == {("hard", None), ("in-app", None), ("in-app", "true")}, f"/dashboard: hard, in-app and in-app+incomplete are three separate rows: {sorted(map(str, dash))}")
    check(all(r["count"] == 1 for r in dash.values()), "each of those rows counts exactly its one span")
    inc = dash.get(("in-app", "true"))
    # The connector copies the span attribute's VALUE, type included: the row carries a typed bool
    # true (not a string) in OTLP. The ClickHouse exporter writes Attributes as Map(String, String),
    # so there it reads 'true': the second phase below reads it back from a real ClickHouse.
    check(inc is not None and inc["attrs"].get("krateo.page.incomplete") == {"boolValue": True},
          f"the row carries the flag as the typed bool true, which sv() reads as 'true': {inc['attrs'].get('krateo.page.incomplete') if inc else None}")
    check(inc is not None and inc["buckets"][-1] == 1 and sum(inc["buckets"][:-1]) == 0 and inc["bounds"] == BOUNDS,
          f"the incomplete row's one span is in the overflow bucket above 10000 ms: {inc and inc['buckets']}")
    ok_rows = [dash.get(("hard", None)), dash.get(("in-app", None))]
    check(all(r and r["buckets"][-1] == 0 and sum(r["buckets"]) == 1 for r in ok_rows),
          "control: the complete hard and in-app rows are not in the overflow bucket")
    check(all(r and "krateo.page.incomplete" not in r["attrs"] for r in ok_rows),
          "a span without the flag has no krateo.page.incomplete key")
    nonav = [r for r in ready if sv(r, "http.route") == "/nonav"]
    check(len(nonav) == 1 and "krateo.navigation.type" not in nonav[0]["attrs"] and "krateo.page.incomplete" not in nonav[0]["attrs"],
          "a page.ready span without the attributes has neither key (no default value)")
    twin = [r for r in ready if sv(r, "http.route") == "/twin"]
    check(len(twin) == 1 and twin[0]["count"] == 1, f"abandoned page.ready is excluded: its route counts only the 1 unflagged twin of 3 spans ({[r['count'] for r in twin]})")
    check(not [r for r in ready if sv(r, "http.route") == "/abandoned-only"], "a route seen only on an abandoned page.ready has no row")
    load = hist(span__name="krateo.page.load")
    check(len(load) == 1 and set(load[0]["attrs"]) == BASE_KEYS | {"http.route"}, f"krateo.page.load keeps its row keys: {sorted(load[0]['attrs']) if load else load}")
    snow = hist(span__name="GET /call")
    check(len(snow) == 1 and set(snow[0]["attrs"]) == BASE_KEYS | {"http.route", "http.response.status_code"},
          f"the snowplow server span keeps its row keys: {sorted(snow[0]['attrs']) if snow else snow}")
    leak = [k for r in rows.values() for k in r["attrs"] if k.startswith("krateo.page.widgets")]
    # The request loop: no point in either span metric; the real error span without an HTTP status counts.
    loop_rows = [r for r in rows.values() if sv(r, "span.name") == "krateo.widget.read.loop"]
    check(not loop_rows, f"krateo.widget.read.loop makes no point in either span metric ({len(loop_rows)} rows)")
    fetch_rows = [r for (m, _), r in rows.items() if m.endswith("calls") and sv(r, "span.name") == "krateo.widget.fetch"]
    check(len(fetch_rows) == 1 and fetch_rows[0]["count"] == 1 and "ERROR" in (sv(fetch_rows[0], "status.code") or ""),
          f"control: an ERROR span without an HTTP status still counts ({[(sv(r, 'status.code'), r['count']) for r in fetch_rows]})")
    check(len(hist(span__name="krateo.widget.fetch")) == 1, "control: the same span is in the duration histogram too")
    traces_out = (work / "out" / "traces.json").read_text() if (work / "out" / "traces.json").exists() else ""
    check("krateo.widget.read.loop" in traces_out and "krateo.widget.fetch" in traces_out,
          "the loop span still reaches the traces pipeline (otel_traces), next to the control")
    # The report of a dropped live list: the same, by its exact name.
    points = lambda name: sorted((m.rsplit(".", 1)[-1], r["count"]) for (m, _), r in rows.items() if sv(r, "span.name") == name)
    check(points("krateo.live.list.dropped") == [], f"krateo.live.list.dropped makes no point in either span metric ({points('krateo.live.list.dropped')})")
    check(points("krateo.live.list.dropped.other") == [("calls", 1), ("duration", 1)],
          f"control: a span whose name only starts the same way is in both span metrics ({points('krateo.live.list.dropped.other')})")
    check('"name":"krateo.live.list.dropped"' in traces_out, "the span krateo.live.list.dropped still reaches the traces pipeline (otel_traces)")
    check("filter/slo-spans" not in relay["service"]["pipelines"]["traces"]["processors"], "the traces pipeline has no SLO filter")
    check(not leak and len(rows) > 0, f"krateo.page.widgets and krateo.page.widgets_errored are on no row ({len(rows)} rows read)")
    print("ClickHouse page.ready rows:", cols)
    r = {(c[0], c[1], c[2]): c for c in tsv(cols)} if not cols.startswith("ERROR") else {}
    inc_row = r.get(("/dashboard", "in-app", "1"))
    check(inc_row is not None and inc_row[3] == "true", f"ClickHouse: Attributes['krateo.page.incomplete'] of the incomplete row is exactly {inc_row[3]!r}" if inc_row else f"ClickHouse: incomplete row missing: {cols}")
    check(inc_row is not None and inc_row[4].strip("[]").split(",")[-1] == "1" and sum(map(int, inc_row[4].strip("[]").split(",")[:-1])) == 0,
          f"ClickHouse: the incomplete span is in the overflow bucket: {inc_row and inc_row[4]}")
    plain = [c for c in r.values() if c[2] == "0"]
    check(len(plain) == 4 and all(c[3] == "" and "krateo.page.incomplete" not in c[5] for c in plain),
          f"ClickHouse: the {len(plain)} rows without the flag have mapContains false and no key in mapKeys")
    nav = {(c[0], c[1]) for c in r.values()}
    check({("/dashboard", "hard"), ("/dashboard", "in-app")} <= nav and ("/nonav", "") in nav,
          f"ClickHouse: Attributes['krateo.navigation.type'] is hard / in-app (and empty, with no key, where unset): {sorted(nav)}")
    check(not [k for k in keys.splitlines() if k.startswith("krateo.page.widgets")] and "krateo.page.incomplete" in keys.splitlines(),
          f"ClickHouse: attribute keys stored: {keys.splitlines()}")
    print("SLO.md example 1 (p95 inputs):", ex[0] if ex else None)
    print("SLO.md example 2 (incomplete loads):", ex[1] if len(ex) > 1 else None)
    check(len(ex) == 2 and not any(e.startswith("ERROR") for e in ex), "both SQL examples of docs/SLO.md run unchanged")
    e1 = [l.split("\t") for l in ex[0].splitlines()] if ex and not ex[0].startswith("ERROR") else []
    check(any(l[0] == "/dashboard" and l[1] == "in-app" and l[4] == "2" for l in e1) and any(l[0] == "/dashboard" and l[1] == "hard" and l[4] == "1" for l in e1),
          "example 1 returns n = 2 for /dashboard in-app (one complete, one incomplete) and n = 1 for hard")
    check(ex[1:] == ["/dashboard\t1"], f"example 2 returns exactly the one incomplete /dashboard load: {ex[1:]}")
    return 1 if failed[0] else 0


if __name__ == "__main__":
    sys.exit(main())
