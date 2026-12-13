#!/usr/bin/env python3
"""sre-clickhouse-disk-headroom fires on a SUSTAINED low, not on one restart sample (0.1.66).

ClickHouse reports one sample of 0 when it restarts (a production cluster, 2026-11-29: 0 at 21:12:30Z, every
other sample 7.3-7.5 GiB). The alert aggregated the minimum over its 15-minute window, so that one
sample fired it on every roll. It now aggregates the maximum.

1. Render. The Alert's metricRef names the Metric whose metricName is the scraped family, with
   aggregation max, thresholdType below, threshold 3 GiB, interval 15m.
2. Run. A throwaway ClickHouse of the version a production cluster runs, an otel_metrics_gauge with the columns
   a metric alert reads, samples dated from now() at the collector's 30s scrape. An alert FIRES when
   the rendered aggregation of the points in the last `interval` is below the threshold (`below`
   does NOT fire on an empty window since 0.1.72: alert-provider 0.2.90 pushes the rule as its
   shortfall, which HyperDX's empty-window 0 does not exceed). This models alert-provider's documented
   evaluation; it does not run alert-provider.

   no fire   (a) one 0 among 7 GiB samples (the restart artefact), at the start, middle and end of
                 the window; two adjacent zeros
             (b) a disk that fell below 3 GiB for the last 5 of 15 minutes (sudden fill, not yet seen:
                 the stated trade-off)
   no fire   (e) a window with no samples (a new child cluster, or ClickHouse not answering): no evidence
   fire      (c) every sample in the window below 3 GiB; the same ending in a 0; all samples 0 (full
                 disk)
             (d) the sudden fill of (b), once the whole window is below 3 GiB
   controls  the same restart fixture under `min` FIRES (the fixture is the artefact, not a quiet
             series), and another metric's low samples do not fire this one

Run: python3 tests/disk-headroom-alert-docker.py [repo-root]
Needs docker and helm. Exit 0 = every expectation held, 1 = at least one did not.
"""
import json
import pathlib
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
CHART = "charts/krateo-observability"
ALERT = "sre-clickhouse-disk-headroom"
FAMILY = "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes"
GIB = 1024 ** 3
SCRAPE = 30  # seconds between samples (the collector's scrape interval)
DDL = ("CREATE TABLE otel_metrics_gauge (MetricName String, TimeUnix DateTime64(9), Value Float64, "
       "ResourceAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY (MetricName, TimeUnix)")
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", "krateo-system"],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    alerts = {d["metadata"]["name"]: d["spec"] for d in docs if d.get("kind") == "Alert"}
    metrics = {d["metadata"]["name"]: d["spec"] for d in docs if d.get("kind") == "Metric"}
    return alerts, metrics


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode()[:600])


def series(minutes, value_at):
    """Samples over the last `minutes`, SCRAPE seconds apart, oldest first; value_at(age_seconds)."""
    n = int(minutes * 60 // SCRAPE)
    return [(age, value_at(age)) for age in range(n * SCRAPE, 0, -SCRAPE)]


def healthy(age):
    return 7.4 * GIB


def with_zero_at(age_zero):
    return lambda age: 0.0 if age == age_zero else 7.4 * GIB


def fill_after(minutes_ago, low=1 * GIB):
    return lambda age: low if age <= minutes_ago * 60 else 7.4 * GIB


class DB:
    def __init__(self):
        self.port = free_port()
        self.name = f"disk-headroom-test-{self.port}"

    def __enter__(self):
        subprocess.run(["docker", "run", "-d", "--name", self.name, "-p", f"127.0.0.1:{self.port}:8123",
                        "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
        for _ in range(90):
            try:
                if ch(self.port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            raise SystemExit("ClickHouse never answered")
        ch(self.port, DDL)
        return self

    def __exit__(self, *a):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def load(self, samples, name=FAMILY):
        ch(self.port, "TRUNCATE TABLE otel_metrics_gauge")
        values = ",".join(f"('{name}', now64(9) - {age}, {v}, map())" for age, v in samples)
        if values:
            ch(self.port, f"INSERT INTO otel_metrics_gauge VALUES {values}")

    def fires(self, aggregation, interval_minutes, threshold):
        agg = {"max": "max", "min": "min"}[aggregation]
        out = ch(self.port, f"SELECT count(), {agg}(Value) FROM otel_metrics_gauge WHERE MetricName = '{FAMILY}' "
                            f"AND TimeUnix >= now64(9) - INTERVAL {interval_minutes} MINUTE FORMAT JSONCompact")
        n, v = json.loads(out)["data"][0]
        return n != 0 and float(v) < threshold  # an empty window is no evidence: it does not fire


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, metrics = render(root)
    spec = alerts.get(ALERT)
    check(spec is not None, f"{ALERT} renders with the default values")
    if spec is None:
        raise SystemExit(1)
    ref = (spec.get("metricRef") or {}).get("name")
    metric = metrics.get(ref)
    check(metric is not None and metric.get("metricName") == FAMILY,
          f"metricRef {ref!r} is a Metric whose metricName is {FAMILY}")
    for k, v in {"aggregation": "max", "thresholdType": "below", "threshold": 3 * GIB, "interval": "15m"}.items():
        check(spec.get(k) == v, f"{ALERT}: spec.{k} = {spec.get(k)!r}, want {v!r}")
    check("sustained" in spec.get("description", "") or "whole last 15 minutes" in spec.get("description", ""),
          "the description states the sustained window and the detection delay")
    agg, thr = spec["aggregation"], spec["threshold"]
    minutes = int(spec["interval"].rstrip("m"))

    with DB() as db:
        def fires(label, samples, want, aggregation=None):
            db.load(samples)
            got = db.fires(aggregation or agg, minutes, thr)
            check(got == want, f"{label}: {'fires' if got else 'does not fire'}, want {'fire' if want else 'no fire'}")

        # (a) the restart artefact
        for label, age in (("one 0 at the start of the window", minutes * 60),
                           ("one 0 in the middle", minutes * 30),
                           ("one 0 at the latest sample", SCRAPE)):
            fires(label, series(minutes, with_zero_at(age)), False)
        fires("two adjacent zeros among 7 GiB samples",
              series(minutes, lambda age: 0.0 if age in (SCRAPE * 10, SCRAPE * 11) else 7.4 * GIB), False)
        # (b) a sudden fill, not yet a sustained low
        fires("below 3 GiB for the last 5 of 15 minutes", series(minutes, fill_after(5)), False)
        # (c) sustained lows
        fires("every sample at 2 GiB", series(minutes, lambda age: 2 * GIB), True)
        fires("every sample at 2 GiB, the last one 0", series(minutes, lambda age: 0.0 if age == SCRAPE else 2 * GIB), True)
        fires("every sample 0 (full disk)", series(minutes, lambda age: 0.0), True)
        fires("no samples (a new child cluster: the metric has not arrived)", [], False)
        # (d) the same fill once it covers the window
        fires("the fill, with the whole window below 3 GiB", series(minutes, fill_after(minutes + 1)), True)
        # controls
        fires("control: the restart fixture under min", series(minutes, with_zero_at(minutes * 30)), True, "min")
        fires("control: the healthy series under min", series(minutes, healthy), False, "min")
        db.load(series(minutes, lambda age: 0.0), name="ClickHouseAsyncMetrics_DiskAvailable")
        check(int(ch(db.port, f"SELECT count() FROM otel_metrics_gauge WHERE MetricName = '{FAMILY}'")) == 0,
              "control: another family's zeros are not this family's samples (its window is empty)")

    print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failing check(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
