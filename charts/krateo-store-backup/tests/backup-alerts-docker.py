#!/usr/bin/env python3
"""The two Alerts' `where`, as the chart renders them, run in ClickHouse over otel_logs rows, the way HyperDX runs an alert:

    SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL <interval> AND (<where>)

and the count compared with the threshold (`below 1` fires on 0; `above 0` fires on 1 or more). HyperDX reads a window with no
rows as the value 0 (docs/alerts.md, "No data": its checker has no no-data option), so an empty result is an alarm for `below`.

The case this exists for: no backup has EVER succeeded, including when the job never ran at all (the buckets sat empty for
days and nobody knew). The `stale` alert must fire on an empty table, on a table with the pipeline's other rows and none of
this set's, and on one with only failed runs; and stay quiet only while a success line is younger than maxAge.

Run: python3 charts/krateo-store-backup/tests/backup-alerts-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import sys

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=[], store=False)
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "retentionDays": 30, "maxAge": "2h"}
OTHER = {"name": "billing", "databases": ["bdb"], "schedule": "0 * * * *", "retentionDays": 30, "maxAge": "2h"}
SVC = "krateo-store-backup"
DDL = ("CREATE TABLE otel_logs (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), "
       "SeverityNumber UInt8, ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), "
       "LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY (ServiceName, Timestamp)")


def line(set_name, result, svc=SVC):
    return json.dumps({"event": "krateo.backup.run", "set": set_name, "result": result, "reason": "" if result == "success" else "backup_failed",
                       "kind": "full", "backup_id": "x", "rows": 1, "bytes": 1, "duration_seconds": 1}, separators=(",", ":"))


def row(ago_seconds, body, svc=SVC):
    esc = body.replace("'", "''")
    return f"INSERT INTO otel_logs (Timestamp, ServiceName, Body) VALUES (now64(9) - INTERVAL {ago_seconds} SECOND, '{svc}', '{esc}')"


try:
    L.start(grants=False)
    docs = L.render(L.sets_values([SET, OTHER], alerting={"enabled": True, "maxAge": "26h", "failedWindow": "1d"}, s3={"endpoint": "http://x:9000", "bucket": "b"}))
    alerts = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "Alert"}
    ok(sorted(alerts) == ["krateo-store-backup-audit-failed", "krateo-store-backup-audit-stale", "krateo-store-backup-billing-failed", "krateo-store-backup-billing-stale"],
       "two Alerts per set", sorted(alerts))
    stale, failed = alerts["krateo-store-backup-audit-stale"], alerts["krateo-store-backup-audit-failed"]
    ok(stale["thresholdType"] == "below" and stale["threshold"] == 1 and failed["thresholdType"] == "above" and failed["threshold"] == 0, "stale is below 1, failed is above 0")
    interval = {"15m": "15 MINUTE", "1d": "1 DAY"}

    def count(spec):
        q = f"SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL {interval[spec['interval']]} AND ({spec['where']})"
        return int(L.ch(q))

    def fires(spec):
        n = count(spec)
        return n < spec["threshold"] if spec["thresholdType"] == "below" else n > spec["threshold"]

    def reset():
        L.ch("DROP TABLE IF EXISTS otel_logs")
        L.ch(DDL)

    heartbeat = row(60, "unrelated pipeline row", "somebody-else")

    reset()
    ok(fires(stale), "NEVER RAN, EMPTY TABLE: stale fires (an empty window reads as 0, and 0 is below 1)")
    L.ch(heartbeat)
    ok(fires(stale), "NEVER RAN, the pipeline has rows (none of this set's): stale fires")
    L.ch(row(300, line("audit", "failed")))
    L.ch(row(100000, line("audit", "failed")))
    ok(fires(stale), "NEVER SUCCEEDED, only failed runs: stale fires")
    L.ch(row(200, line("billing", "success")))
    L.ch(row(200, line("audit", "success"), "another-service"))
    ok(fires(stale), "a success of ANOTHER set, and of another service with this set's name, does not count")
    L.ch(row(3 * 3600, line("audit", "success")))
    ok(fires(stale), "the last success is 3h old, maxAge 2h: stale fires")
    L.ch(row(3600, line("audit", "success")))
    ok(not fires(stale), "a success 1h ago, maxAge 2h: stale is quiet")
    ok(not fires(alerts["krateo-store-backup-billing-stale"]), "billing's own success 200 s ago keeps billing quiet")
    ok(count(stale) > 0, "CONTROL quiet means a count above zero: the gate passes the pipeline's rows through", count(stale))

    # a longer maxAge than any window: 3 days
    docs3 = L.render(L.sets_values([dict(SET, maxAge="3d")], s3={"endpoint": "http://x:9000", "bucket": "b"}))
    st3 = next(d["spec"] for d in docs3 if d["kind"] == "Alert" and d["metadata"]["name"].endswith("-stale"))
    reset()
    L.ch(heartbeat)
    L.ch(row(2 * 86400, line("audit", "success")))
    ok(not fires(st3), "maxAge 3d (longer than any HyperDX window): a success 2 days ago keeps stale quiet")
    L.ch("TRUNCATE TABLE otel_logs")
    L.ch(heartbeat)
    L.ch(row(4 * 86400, line("audit", "success")))
    ok(fires(st3), "and one 4 days ago does not")

    # the failed alert: failed with no later success
    reset()
    L.ch(heartbeat)
    ok(not fires(failed), "no failed line: quiet")
    L.ch(row(600, line("audit", "failed")))
    ok(fires(failed), "a failed run and no success ever: failed fires")
    L.ch(row(300, line("audit", "success")))
    ok(not fires(failed), "a later success clears it")
    L.ch(row(100, line("audit", "failed")))
    ok(fires(failed), "a newer failure fires again")
    L.ch("TRUNCATE TABLE otel_logs")
    L.ch(row(100, line("billing", "failed")))
    ok(not fires(failed), "another set's failure does not fire this set's alert")
    L.ch(row(100, line("audit", "failed"), "another-service"))
    ok(not fires(failed), "nor does a line from another service")
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
