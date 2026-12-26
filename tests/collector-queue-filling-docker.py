#!/usr/bin/env python3
"""The `where` of sre-collector-queue-filling, run in a real ClickHouse over gauge rows of known shape (krateo-observability 0.1.122).

The alert is a LOG alert with a gate: the where is one scalar subquery over otel_metrics_gauge, true while some (pod, exporter) pair had its
queue above half full in at least 12 of the last 15 minutes (one reading a minute from the collector's own statistics). The where is read from
charts/krateo-observability/values.yaml and evaluated as HyperDX does:
  SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND (<where>)      (red = a count of 1 or more)
over three log rows that are always in the window.

Cases: full for the whole 15 minutes is red; full for 11 of 15 (the rest low) is off; only 11 readings exist, all full (too thin) is off, 12 readings
all full is red; two exporters in one pod, only one full: red, both low: off; two pods, one full and one empty (a sum or an average would hide it):
red; exactly half is off; capacity row missing, or capacity 0: off, and no division error (a minute without a capacity is left out, so a queue
whose capacity is not reported is NOT alerted: the alert needs both readings); one minute without a size reading: left out, not read as empty; no data: off; the export-copy exporters full: off; a queue full
only 20 minutes ago: off.
Run: python3 tests/collector-queue-filling-docker.py [repo-root]   (needs docker and PyYAML)"""
import pathlib
import subprocess
import sys
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import ch_ready  # noqa: E402  (ready = the final server, not the one the image's entrypoint starts for the setup)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
fails = 0
ALERT = "sre-collector-queue-filling"


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def q(ch, sql):
    for _ in range(60):
        r = sh("docker", "exec", ch, "clickhouse-client", "-q", sql, check=False)
        if not r.returncode or not any(t in r.stderr for t in ("Connection refused", "QUERY_WAS_CANCELLED", "NETWORK_ERROR", "Code: 394", "Code: 210")):
            break
        time.sleep(1)
    if r.returncode:
        raise SystemExit(f"query failed: {r.stderr[-1500:]}\n{sql[:600]}")
    return r.stdout.strip()


def put(ch, pod, exporter, minutes_ago, used, cap=100, with_cap=True, with_size=True):
    """One reading each at the given ages (minutes) of queue_size `used` and queue_capacity `cap`, unless with_size / with_cap leaves one out.
    All rows go in with ONE statement and one clock reading: the two readings of a minute carry the same time, as one scrape gives them. (Written
    one by one, a change of the minute in the middle put them into different minutes and the case failed about once in ten runs.)"""
    now = time.time_ns()
    rows = [f"(map('k8s.pod.name','{pod}'), map('exporter','{exporter}'), fromUnixTimestamp64Nano({now - (m * 60 + 20) * 10**9}), '{name}', {val})"
            for name, val, use in (("otelcol_exporter_queue_size", used, with_size), ("otelcol_exporter_queue_capacity", cap, with_cap)) if use
            for m in minutes_ago]
    q(ch, "INSERT INTO otel_metrics_gauge VALUES " + ", ".join(rows))


def red(ch, where):
    return int(q(ch, f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")) >= 1


def main():
    vals = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    al = [a for a in vals["defaultAlerts"]["alerts"] if a["name"] == ALERT]
    check(len(al) == 1 and "metricRef" not in al[0], f"{ALERT} is in values.yaml as a log alert with a where")
    where = al[0]["where"]
    name = "stqueue-" + uuid.uuid4().hex[:6]
    sh("docker", "run", "-d", "--name", name, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(name, lambda: sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        q(name, "CREATE TABLE otel_metrics_gauge (ResourceAttributes Map(LowCardinality(String), String), Attributes Map(LowCardinality(String), String), "
                "TimeUnix DateTime64(9), MetricName String, Value Float64) ENGINE = MergeTree ORDER BY (MetricName, TimeUnix)")
        q(name, "CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String) ENGINE = MergeTree ORDER BY Timestamp")
        q(name, "INSERT INTO otel_logs SELECT now64(9) - toIntervalSecond(number * 60), 'x' FROM numbers(3)")
        R = lambda: red(name, where)
        reset = lambda: q(name, "TRUNCATE TABLE otel_metrics_gauge")
        ALL, CH = list(range(15)), "clickhouse"
        reset(); check(not R(), "no data: off")
        reset(); put(name, "p1", CH, ALL, 80); check(R(), "full (80%) for the whole 15 minutes: red")
        reset(); put(name, "p1", CH, ALL[:11], 80); put(name, "p1", CH, ALL[11:], 10)
        check(not R(), "full for 11 of 15 minutes, low the rest: off")
        reset(); put(name, "p1", CH, ALL[:11], 80); check(not R(), "only 11 readings exist, all full (too thin): off")
        reset(); put(name, "p1", CH, ALL[:12], 80); check(R(), "12 readings, all full: red")
        reset(); put(name, "p1", CH, ALL, 50); check(not R(), "exactly half: off (above half is the rule)")
        reset(); put(name, "p1", CH, ALL, 80); put(name, "p1", "clickhouse/audit", ALL, 5)
        check(R(), "two exporters in one pod, only one full: red")
        reset(); put(name, "p1", CH, ALL, 20); put(name, "p1", "clickhouse/audit", ALL, 5); check(not R(), "two exporters in one pod, both low: off")
        reset(); put(name, "p1", CH, ALL, 95); put(name, "p2", CH, ALL, 0)
        check(R(), "two pods, one full and one empty (their average is below half): red")
        reset(); put(name, "p1", CH, ALL, 90, with_cap=False); check(not R(), "no capacity row at all: off, no error (the alert needs both readings)")
        reset(); put(name, "p1", CH, ALL, 90, cap=0); check(not R(), "capacity 0: off, no division error")
        reset(); put(name, "p1", CH, ALL[1:], 80); put(name, "p1", CH, ALL[:1], 0, with_size=False)
        check(R(), "one minute has a capacity but no size reading: that minute is left out, not read as an empty queue: red")
        reset(); put(name, "p1", CH, ALL, 0, with_size=False); check(not R(), "no size row at all: off")
        for ex in ("otlp_grpc/export", "otlp_grpc/export-audit", "otlp/export"):
            reset(); put(name, "p1", ex, ALL, 95); check(not R(), f"the export copy {ex} full: left out")
        reset(); put(name, "p1", CH, list(range(20, 40)), 95); check(not R(), "full only 20 to 40 minutes ago: off")
    finally:
        sh("docker", "rm", "-f", name, check=False)
    print(f"\n{fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
