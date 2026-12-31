#!/usr/bin/env python3
"""The `where` of sre-collector-audit-records-lost / sre-collector-losing-data, run in a real ClickHouse over rows of known ages.

The alerts are LOG alerts with a look-back gate: the where is one scalar subquery over otel_metrics_sum, true while a counter series rose
in the last 24 hours, and the alert counts the window's log rows while it holds. The where is read from charts/krateo-observability/values.yaml,
so the chart and this test cannot drift, and is evaluated as HyperDX does, by the query
  SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND (<where>)      (red = a count of 1 or more, `above 1`)
over three log rows that are always in the window. Rows are written at 10 minute spacing with timestamps in the past: a cumulative counter that reports its value every interval.

Scenarios (the lead's four, plus controls): one loss now is red; the same loss 23 h ago is red, 25 h ago is off; a second loss 30 h after
the first is red again (and off 25 h after it); a restart with a lower counter and a new loss is red, a restart with no new loss is off;
a loss during an outage (no rows for a while, then the counter) is red after recovery; a rise in a quiet series is not hidden by a bigger
series' older maximum; no series at all is off.
sre-collector-export-copies-dropped and sre-export-records-not-delivered look back one hour; their cases follow the others'.
It also measures what the query reads: rows read of a metrics table with many other metrics in it. This tests the SQL in ClickHouse, not HyperDX.

Run: python3 tests/collector-loss-window-docker.py [repo-root]   (needs docker and PyYAML)
"""
import pathlib
import subprocess
import sys
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import ch_ready  # noqa: E402  (ready = the final server, not the one the image's entrypoint starts for the setup)
import line_source  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
DELIVERY = "sre-export-records-not-delivered"
fails = 0
T_ZERO = int(time.time())


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def q(ch, sql):
    # the image starts a temporary server for its init and then restarts it: a refused connection is retried
    for _ in range(60):
        r = sh("docker", "exec", ch, "clickhouse-client", "-q", sql, check=False)
        if not r.returncode or not any(t in r.stderr for t in ("Connection refused", "QUERY_WAS_CANCELLED", "NETWORK_ERROR", "Code: 394", "Code: 210")):
            break
        time.sleep(1)
    if r.returncode:
        raise SystemExit(f"query failed: {r.stderr[-1500:]}\n{sql[:600]}")
    return r.stdout.strip()


def wheres():
    vals = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    out = {}
    for a in vals["defaultAlerts"]["alerts"]:
        if a["name"] in ("sre-collector-audit-records-lost", "sre-collector-losing-data", "sre-collector-export-copies-dropped", DELIVERY):
            out[a["name"]] = (line_source.fill(ROOT, a["where"]), a["threshold"])
            assert "metricRef" not in a, "a log alert, not a metric one"
    return out


def put(ch, metric, pod, reason, start_h, from_h, to_h, value, exporter="clickhouse/audit", receiver="", extra=""):
    """A counter series: reports `value` every 10 minutes from `from_h` hours ago to `to_h` hours ago; start_h = its StartTimeUnix age."""
    n = int(round((from_h - to_h) * 6)) + 1
    # one StartTimeUnix per series, fixed for the whole run: now64() would differ between two puts of the same series
    q(ch, f"INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name','{pod}'), 'otelcol', map('reason','{reason}','exporter','{exporter}','receiver','{receiver}'{extra}), "
          f"toDateTime64({T_ZERO - int(start_h * 3600)}, 9), now64(9) - toIntervalSecond({int(from_h * 3600)} - number * 600), '{metric}', {value} FROM numbers({n})")


def red(ch, metric, where, threshold):
    v = q(ch, f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")
    return int(v) >= threshold


def reset(ch):
    q(ch, "TRUNCATE TABLE otel_metrics_sum")


def delivery(ch, w):
    """The export collector's own count (0.1.140): red for an hour after its counter rose or its lines about a queue file came, off otherwise."""
    where, thr = w[DELIVERY]
    M, POD = "krateo_export_records_lost", "krateo-otel-export-0"
    R = lambda: red(ch, M, where, thr)
    print(f"--- {DELIVERY}")
    reset(ch)
    check(not R(), "no series and no line: off")
    for reason, exporter, receiver in (("send_failed", "otlp_http/primary", ""), ("enqueue_failed", "otlp_http/primary", ""), ("refused", "", "otlp"), ("receiver_failed", "", "otlp")):
        reset(ch); put(ch, M, POD, reason, 72, 5, 0.6, 0, exporter, receiver); put(ch, M, POD, reason, 72, 0.5, 0, 7, exporter, receiver)
        check(R(), f"{reason}: the count rose 30 minutes ago: red")
        others = {a for a, (wh, th) in w.items() if a != DELIVERY and red(ch, M, wh, th)}
        check(not others, f"{reason}: and none of the alerts on the platform's collectors ({others})")
        reset(ch); put(ch, M, POD, reason, 72, 5, 1.6, 0, exporter, receiver); put(ch, M, POD, reason, 72, 1.5, 0, 7, exporter, receiver)
        check(not R(), f"{reason}: the same 90 minutes ago, the count stands still above 0: off")
    reset(ch); put(ch, M, POD, "refused", 72, 5, 0, 0, "", "otlp")
    check(not R(), "a count that stays at 0: off")
    reset(ch); put(ch, M, POD, "send_failed", 72, 5, 0.6, 900, "otlp_http/primary"); put(ch, M, POD, "send_failed", 0.5, 0.4, 0, 3, "otlp_http/primary")
    check(R(), "a new process whose first count is above 0, though lower than the last one's: red")
    reset(ch); put(ch, "krateo_collector_records_lost", "p1", "send_failed", 72, 0.5, 0, 200, exporter="otlp_grpc/export")
    check(not R(), "a copy the platform's collectors gave up is the other alert's: off here")
    reset(ch)
    file_line = '{"level":"error","msg":"queue file damaged, moved aside, its records are not delivered","file":"exporter_otlp_http_primary_logs","bytes":4096}'
    full_line = '{"level":"error","msg":"queue volume is full, the collector starts when there is room","free":0,"needed":67108864}'
    own_line = '2026-01-01T00:00:00.000Z\\tinfo\\tfilestorage/extension.go:170\\tCorrupted database file renamed\\t{"original": "/var/lib/otelcol/queue/exporter_otlp_http_primary_logs"}'
    quoted = '{"level":"info","msg":"a query about Corrupted database file renamed"}'
    COLLECTOR, CHECK = "otel-collector-export", "queue-file-check"

    def says(text, container, pod=POD, minutes=30, scope=""):
        q(ch, f"INSERT INTO otel_logs (Timestamp, Body, ScopeName, ResourceAttributes) VALUES (now64(9) - INTERVAL {minutes} MINUTE, '{text}', '{scope}', map('k8s.pod.name', '{pod}', 'k8s.container.name', '{container}'))")
        got = R()
        q(ch, "ALTER TABLE otel_logs DELETE WHERE Body != 'x' SETTINGS mutations_sync = 2")
        return got

    for what, text, container in (("a damaged queue file", file_line, CHECK), ("a full volume", full_line, CHECK), ("the collector's own line about a damaged file", own_line, COLLECTOR)):
        check(says(text, container), f"{what}, 30 minutes ago: red")
        check(not says(text, container, minutes=90), f"{what}, 90 minutes ago: off")
        check(not says(text, container, pod="another-0"), f"{what}, from another pod: off")
        check(not says(text, container, scope="made-up"), f"{what}, not read from a container's log file: off")
    check(not says(file_line.replace('"error"', '"info"', 1), CHECK), "a line of the start-up check that is no error: off")
    check(not says(quoted, COLLECTOR), "a line that only quotes the collector's sentence: off")
    check(int(q(ch, "SELECT count() FROM otel_logs")) == 3, "the three log rows of the window are there (control)")
    reset(ch)


def main():
    w = wheres()
    check(set(w) == {"sre-collector-audit-records-lost", "sre-collector-losing-data", "sre-collector-export-copies-dropped", DELIVERY}, "the four alerts are in values.yaml with a where")
    name = "stloss-" + uuid.uuid4().hex[:6]
    sh("docker", "run", "-d", "--name", name, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(name, lambda: sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        # the contrib clickhouse exporter's own layout for the sum table (columns used here), partitioned by day
        q(name, "CREATE TABLE otel_metrics_sum (ResourceAttributes Map(LowCardinality(String), String), ServiceName LowCardinality(String), Attributes Map(LowCardinality(String), String), "
                "StartTimeUnix DateTime64(9), TimeUnix DateTime64(9), MetricName String, Value Float64) ENGINE = MergeTree PARTITION BY toDate(TimeUnix) "
                "ORDER BY (ServiceName, MetricName, Attributes, toUnixTimestamp64Nano(TimeUnix))")
        q(name, "CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String, ScopeName String, ResourceAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
        q(name, "INSERT INTO otel_logs (Timestamp, Body) SELECT now64(9) - toIntervalSecond(number * 60), 'x' FROM numbers(3)")
        EXPORT = ("otlp_grpc/export", "otlp_grpc/export-audit", "otlp/export")
        for alert, (where, thr) in w.items():
            if alert in ("sre-collector-export-copies-dropped", DELIVERY):
                continue
            M = "krateo_collector_audit_records_lost" if "audit" in alert else "krateo_collector_records_lost"
            print(f"--- {alert}")
            R = lambda: red(name, M, where, thr)
            # control: nothing
            reset(name)
            check(not R(), "no series at all: off")
            # one loss just now: counter 200 from 0.5 h ago (series started 3 days ago)
            reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200)
            check(R(), "one loss 30 minutes ago: red")
            for age, want in ((23, True), (25, False)):
                reset(name); put(name, M, "p1", "send_failed", 100, age, 0, 200)
                check(R() == want, f"the same loss {age} h ago: {'red' if want else 'off'}")
            # second loss 30 h after the first
            reset(name); put(name, M, "p1", "send_failed", 100, 30.5, 0.5, 200); put(name, M, "p1", "send_failed", 100, 0.5, 0, 400)
            check(R(), "a second loss 30 h after the first: red again")
            reset(name); put(name, M, "p1", "send_failed", 100, 55.5, 25.5, 200); put(name, M, "p1", "send_failed", 100, 25.5, 0, 400)
            check(not R(), "the second loss 25 h ago: off")
            # restart with a lower counter and a new loss: the old series stops at 5 h ago, the new one starts then
            reset(name); put(name, M, "p1", "send_failed", 60, 40, 5, 900); put(name, M, "p1", "send_failed", 5, 5, 0.5, 0); put(name, M, "p1", "send_failed", 5, 0.5, 0, 50)
            check(R(), "restart with a lower counter (900 -> 0) and a new loss (50): red")
            reset(name); put(name, M, "p1", "send_failed", 60, 40, 5, 900); put(name, M, "p1", "send_failed", 5, 5, 0, 0)
            check(not R(), "restart and no new loss: off (the old series' 900 is not a rise)")
            # loss during an outage: counter held 200 before, nothing for 2 h, then 400
            reset(name); put(name, M, "p1", "send_failed", 100, 40, 3, 200); put(name, M, "p1", "send_failed", 100, 1, 0, 400)
            check(R(), "a loss during an outage (rows missing for 2 h), read after recovery: red")
            reset(name); put(name, M, "p1", "send_failed", 100, 40, 3, 200); put(name, M, "p1", "send_failed", 100, 1, 0, 200)
            check(not R(), "an outage with no loss: off")
            # a quiet series rising while a bigger series is old: the key keeps them apart
            reset(name); put(name, M, "p1", "send_failed", 100, 60, 0, 900); put(name, M, "p1", "send_failed", 100, 60, 1, 0, exporter="clickhouse"); put(name, M, "p1", "send_failed", 100, 1, 0, 5, exporter="clickhouse")
            check(R(), "a rise of 5 in one exporter's series is not hidden by another exporter's older 900")
            # another pod's old loss does not make this pod red
            reset(name); put(name, M, "p2", "send_failed", 100, 80, 0, 300)
            check(not R(), "an old loss on another pod: off")
            # 0.1.117: a dropped COPY for the external export is not lost data (the store has it): it does not turn this alert red
            for ex in EXPORT:
                reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter=ex)
                check(not R(), f"a copy dropped by {ex} 30 minutes ago: off")
            reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="clickhouse"); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="otlp_grpc/export")
            check(R(), "a lost ClickHouse write beside a dropped copy: red")
        # the series key is ALL attributes: one pod, reason, exporter, receiver and start time, but three signals (the collector says which) or two
        # transports are different series. The test has a big counter that stays still beside a small one that grows; each is judged as a series of its own.
        print("--- the series are told apart by every attribute")
        OLDKEY = ("GROUP BY ResourceAttributes['k8s.pod.name'], Attributes['reason'], Attributes['exporter'], Attributes['receiver'], StartTimeUnix HAVING")
        NEWKEY = "GROUP BY cityHash64(ResourceAttributes, Attributes), StartTimeUnix HAVING"
        for alert in ("sre-collector-audit-records-lost", "sre-collector-losing-data"):
            M = "krateo_collector_audit_records_lost" if "audit" in alert else "krateo_collector_records_lost"
            where, thr = w[alert]
            assert NEWKEY in where, "the where groups by every attribute"
            old_where = where.replace(NEWKEY, OLDKEY)
            assert old_where != where
            for sig_a, sig_b, tag in (("logs", "traces", "signal"), ("grpc", "http", "transport")):
                kk = lambda v: f", '{tag}', '{v}'"
                # series A: big and still (900 for 60 h); series B: small and growing (0 until 5 h ago, then 5), same pod, reason, exporter, receiver and start
                reset(name); put(name, M, "p1", "send_failed", 100, 60, 0, 900, extra=kk(sig_a)); put(name, M, "p1", "send_failed", 100, 60, 1, 0, extra=kk(sig_b)); put(name, M, "p1", "send_failed", 100, 1, 0, 5, extra=kk(sig_b))
                check(red(name, M, where, thr), f"{alert}: a small series ({tag} {sig_b}) that grows beside a big still one ({sig_a}): red")
                check(not red(name, M, old_where, thr), f"{alert}: control, the old key (largest value of the lot) does NOT fire here: the test would catch a return to it")
                reset(name); put(name, M, "p1", "send_failed", 100, 60, 0, 900, extra=kk(sig_a)); put(name, M, "p1", "send_failed", 100, 60, 0, 5, extra=kk(sig_b))
                check(not red(name, M, where, thr), f"{alert}: both ({tag}) still: off")
            # mixed operation: a collector without the attribute (not yet rolled) keeps the old behaviour, a rise is seen, a still series is not
            reset(name); put(name, M, "p1", "send_failed", 100, 60, 1, 0); put(name, M, "p1", "send_failed", 100, 1, 0, 5)
            check(red(name, M, where, thr), f"{alert}: a collector without the signal attribute: its rise is seen")
            reset(name); put(name, M, "p1", "send_failed", 100, 60, 0, 900)
            check(not red(name, M, where, thr), f"{alert}: a collector without the signal attribute, nothing moved: off")
        # the alert of its own: red only while it is happening (the last hour), for the export exporters only, on the loss counter
        where, thr = w["sre-collector-export-copies-dropped"]
        M = "krateo_collector_records_lost"
        print("--- sre-collector-export-copies-dropped")
        reset(name)
        check(not red(name, M, where, thr), "no series at all: off")
        for ex in EXPORT:
            reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter=ex)
            check(red(name, M, where, thr), f"a copy dropped by {ex} 30 minutes ago: red")
        reset(name); put(name, M, "p1", "send_failed", 72, 1.5, 0, 200, exporter="otlp_grpc/export")
        check(not red(name, M, where, thr), "the same drop 90 minutes ago: off (it is red for an hour, not 24 hours)")
        reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="clickhouse")
        check(not red(name, M, where, thr), "a lost ClickHouse write is the other alert's: off here")
        reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="clickhouse/audit", )
        check(not red(name, M, where, thr), "a lost audit write: off here")
        reset(name); put(name, "krateo_collector_audit_records_lost", "p1", "send_failed", 72, 0.5, 0, 200, exporter="otlp_grpc/export-audit")
        check(not red(name, M, where, thr), "the audit counter is not this alert's")
        # the lost copy fires ONLY the new alert, the lost ClickHouse write still fires the old one
        reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="otlp_grpc/export")
        both = {a: red(name, M, wh, th) for a, (wh, th) in w.items()}
        check(both == {"sre-collector-audit-records-lost": False, "sre-collector-losing-data": False, "sre-collector-export-copies-dropped": True, DELIVERY: False},
              f"a lost copy fires only the new alert: {both}")
        reset(name); put(name, M, "p1", "send_failed", 72, 0.5, 0, 200, exporter="clickhouse")
        both = {a: red(name, M, wh, th) for a, (wh, th) in w.items()}
        check(both["sre-collector-losing-data"] and not both["sre-collector-export-copies-dropped"], f"a lost ClickHouse write still fires the old alert only: {both}")
        delivery(name, w)
        print("--- what the query reads")
        reset(name)
        # the collector series: 30 per metric (pods x reasons x exporters), a reading a minute for 3 days; and 40 other metrics of 40 series each
        for M in ("krateo_collector_audit_records_lost", "krateo_collector_records_lost"):
            q(name, f"INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name', concat('pod', toString(p))), 'otelcol', map('reason','send_failed','exporter','clickhouse','receiver',''), "
                    f"toDateTime64(now() - 400000, 9), now64(9) - toIntervalSecond(number * 60), '{M}', 0 FROM numbers(4320) ARRAY JOIN range(30) AS p")
        q(name, "INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name', concat('pod', toString(p))), 'svc', map('x', toString(m)), toDateTime64(now() - 400000, 9), "
                "now64(9) - toIntervalSecond(number * 60), concat('other_metric_', toString(m)), 1 FROM numbers(4320) ARRAY JOIN range(40) AS p ARRAY JOIN range(40) AS m")
        total = int(q(name, "SELECT count() FROM otel_metrics_sum"))
        mine = int(q(name, "SELECT count() FROM otel_metrics_sum WHERE MetricName = 'krateo_collector_audit_records_lost' AND TimeUnix > now() - INTERVAL 172800 SECOND"))
        where, _ = w["sre-collector-audit-records-lost"]
        q(name, f"SELECT /* costprobe */ count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")
        q(name, "SYSTEM FLUSH LOGS")
        rr = int(q(name, "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' AND query LIKE '%costprobe%' AND query NOT LIKE '%query_log%' ORDER BY event_time DESC LIMIT 1"))
        print(f"rows in the table {total}; rows of the audit counter in the last 48 h {mine}; rows the alert's where read (the whole query): {rr}")
        check(rr < total / 4, f"the query reads a small part of the table ({rr} of {total} rows)")
    finally:
        sh("docker", "rm", "-f", name, check=False)
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
