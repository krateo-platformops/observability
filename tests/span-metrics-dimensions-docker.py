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
  * krateo.page.widgets and krateo.page.widgets_errored are on no row.

Run: python3 tests/span-metrics-dimensions-docker.py [repo-root]
Exit 0 = every check passed, 1 = at least one did not.
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml
from vendored import require as require_vendored

CHART = "charts/otel-collector-daemonset"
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


def span(name, ms, kind=1, **attrs):
    SEQ[0] += 1
    end = time.time_ns()
    return {"traceId": "%032x" % (end + SEQ[0]), "spanId": "%016x" % (end + SEQ[0]), "name": name, "kind": kind,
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
    ]
    sp = [span("GET /call", 30, kind=2, http__route="/call", http__response__status_code=200)]
    return [rs("krateo-frontend", "snowplow/rum-ingest", fe), rs("snowplow", "snowplow.server", sp)]


def read_rows(path):
    """Metric rows grouped by (metric, attribute set), delta rows summed across flushes."""
    rows = {}
    if not path.exists():
        return rows
    for line in path.read_text().splitlines():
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
    conn = json.loads(json.dumps(relay["connectors"]["span_metrics"]))
    conn["metrics_flush_interval"] = "2s"
    cfg = {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {p: relay["processors"][p] for p in pipe["processors"]},
        "connectors": {"span_metrics": conn},
        "exporters": {"file": {"path": "/out/metrics.json"}},
        "service": {"pipelines": {
            "traces/slo": {"receivers": ["otlp"], "processors": pipe["processors"], "exporters": ["span_metrics"]},
            "metrics/slo": {"receivers": ["span_metrics"], "exporters": ["file"]}}},
    }
    work = pathlib.Path(tempfile.mkdtemp(prefix="spanmetrics-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "relay.yaml").write_text(yaml.safe_dump(cfg))
    os.chmod(work / "relay.yaml", 0o644)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    name = f"spanmetrics-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-e", "MY_POD_IP=0.0.0.0",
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
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)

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
    # so there it reads 'true'; docs/SLO.md says so, and this test cannot read that second step.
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
    check(not leak and len(rows) > 0, f"krateo.page.widgets and krateo.page.widgets_errored are on no row ({len(rows)} rows read)")
    return 1 if failed[0] else 0


if __name__ == "__main__":
    sys.exit(main())
