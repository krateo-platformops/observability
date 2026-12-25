#!/usr/bin/env python3
"""sre-clickhouse-disk-headroom fires on a sustained low, not on one restart sample (0.1.66, model corrected in 0.1.122).

ClickHouse reports one sample of 0 when it restarts (a production cluster, 2026-11-29: 0 at 21:12:30Z, every
other sample 7.3-7.5 GiB) and then a reading a minute (scrape_interval 60s).

HyperDX reads a GAUGE as each series' LAST reading in an interval (measured on 2.46.0 on 24 December;
renderChartConfig.ts: last_value(Value) per series and interval), and min or max only combine the series of a group.
The 0.1.66 model (the max of every point in a 15m window) was not what HyperDX runs: a zero that was the last reading
of a 15m window fired the alert. The alert is now interval 5m with consecutiveWindows 2: it fires when the last reading
of each of two 5-minute windows in a row is below the threshold, and a window with no reading is no data (it does not
fire and restarts the count).

1. Render. The Alert's metricRef names the Metric whose metricName is the scraped family, with
   aggregation max, thresholdType below, threshold 3 GiB, interval 5m, consecutiveWindows 2, and a description that
   says "last reading" and never "highest" or "whole window".
2. Run. A throwaway ClickHouse of the version a production cluster runs, an otel_metrics_gauge with the columns
   a metric alert reads, samples dated from now() at the collector's 60s scrape. The alert's value in a window is the
   LAST reading in it (one series); it FIRES when that is below the threshold in each of the last 2 windows. This models
   alert-provider's and HyperDX's documented evaluation; it does not run them.

   no fire   (a) one 0 among 7 GiB samples (the restart artefact), as the newest sample, as the last reading of the
                 older window, in the middle; two adjacent zeros
             (b) a disk that fell below 3 GiB for the last 5 of 10 minutes (sudden fill, only one window low)
             (e) no samples; samples only in the newest window (the older window has none: no data restarts the count)
   fire      (c) every sample below 3 GiB; the same ending in a 0; all samples 0 (full disk)
             (d) a fill that has lasted 6 minutes, so the last reading of both windows is low
   controls  the restart fixture read over ONE window fires (the fixture is the artefact, not a quiet series),
             and another metric's low samples do not fire this one

Run: python3 tests/disk-headroom-alert-docker.py [repo-root]
Needs docker and helm. Exit 0 = every expectation held, 1 = at least one did not.
"""
import json
import math
import re
import pathlib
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
CHART = "charts/krateo-observability"
ALERT = "sre-clickhouse-disk-headroom"
FAMILY = "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes"
GIB = 1024 ** 3
SCRAPE = 60  # seconds between samples (the collector's scrape interval, otel-collector-daemonset values.yaml)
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


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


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

    def fires(self, interval_minutes, windows, threshold):
        """The last reading of the series in each of the last `windows` intervals (window 0 is the newest); fires when all of
        them are below the threshold. A window with no reading is no data: no fire."""
        out = ch(self.port, f"SELECT (toUnixTimestamp64Nano(now64(9)) - toUnixTimestamp64Nano(TimeUnix)) / 1e9, Value "
                            f"FROM otel_metrics_gauge WHERE MetricName = '{FAMILY}' "
                            f"AND TimeUnix >= now64(9) - INTERVAL {windows * interval_minutes} MINUTE FORMAT JSONCompact")
        width = interval_minutes * 60
        last = {}
        for age, v in json.loads(out)["data"]:
            age = float(age)
            w = max(0, math.ceil((age - 5) / width) - 1)  # a few seconds of drift at a boundary are allowed
            if w not in last or age < last[w][0]:
                last[w] = (age, float(v))
        return all(w in last and last[w][1] < threshold for w in range(windows))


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
    for k, v in {"aggregation": "max", "thresholdType": "below", "threshold": 3 * GIB, "interval": "5m",
                 "consecutiveWindows": 2}.items():
        check(spec.get(k) == v, f"{ALERT}: spec.{k} = {spec.get(k)!r}, want {v!r}")
    text = spec.get("description", "") + " " + spec.get("runbook", "")
    check("last reading" in spec.get("description", "") and not re.search(r"\b(lowest|highest|whole window|whole last)\b", text),
          "the description says what the alert reads (the last reading of each window), never the highest or the whole window")
    thr, windows = spec["threshold"], spec["consecutiveWindows"]
    minutes = int(spec["interval"].rstrip("m"))
    span = minutes * windows  # the minutes the alert looks back over

    with DB() as db:
        def fires(label, samples, want, windows_used=None):
            db.load(samples)
            got = db.fires(minutes, windows_used or windows, thr)
            check(got == want, f"{label}: {'fires' if got else 'does not fire'}, want {'fire' if want else 'no fire'}")

        # (a) the restart artefact
        for label, age in (("one 0 as the newest sample", SCRAPE),
                           ("one 0 as the last reading of the older window", minutes * 60 + SCRAPE),
                           ("one 0 in the middle of the older window", minutes * 60 + 3 * SCRAPE),
                           ("one 0 at the start", span * 60)):
            fires(label, series(span, with_zero_at(age)), False)
        fires("two adjacent zeros among 7 GiB samples",
              series(span, lambda age: 0.0 if age in (SCRAPE * 3, SCRAPE * 4) else 7.4 * GIB), False)
        # (b) a sudden fill, only one window low
        fires("below 3 GiB for the last 5 of 10 minutes", series(span, fill_after(5)), False)
        # (c) sustained lows
        fires("every sample at 2 GiB", series(span, lambda age: 2 * GIB), True)
        fires("every sample at 2 GiB, the last one 0", series(span, lambda age: 0.0 if age == SCRAPE else 2 * GIB), True)
        fires("every sample 0 (full disk)", series(span, lambda age: 0.0), True)
        # (d) a fill that has lasted long enough for both windows to end low
        fires("the fill, 6 minutes old: the last reading of both windows is low", series(span, fill_after(6)), True)
        # (e) no data
        fires("no samples (a new child cluster: the metric has not arrived)", [], False)
        fires("samples only in the newest window (the older one has none: no data)", series(minutes, lambda age: 0.0), False)
        # controls
        fires("control: the restart zero as the newest sample, read over ONE window", series(span, with_zero_at(SCRAPE)), True, 1)
        fires("control: the healthy series over one window", series(span, healthy), False, 1)
        db.load(series(span, lambda age: 0.0), name="ClickHouseAsyncMetrics_DiskAvailable")
        check(int(ch(db.port, f"SELECT count() FROM otel_metrics_gauge WHERE MetricName = '{FAMILY}'")) == 0,
              "control: another family's zeros are not this family's samples (its window is empty)")

    print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failing check(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
