#!/usr/bin/env python3
"""The two Alerts' `where`, as the chart renders them, run in ClickHouse over otel_logs rows, the way HyperDX runs an alert:

    SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL <interval> AND (<where>)

and the count compared with the threshold by HyperDX's OWN rule (doesExceedThreshold, packages/api/src/tasks/checkAlerts/index.ts): `above` is
value >= threshold, `below` is value < threshold. So `above 0` would be red for ever (0 >= 0): the failed alert's threshold is 1. HyperDX reads a window with no
rows as the value 0 (docs/alerts.md, "No data": its checker has no no-data option), so an empty result is an alarm for `below`.

The case this exists for: no backup has EVER succeeded, including when the job never ran at all (the buckets sat empty for
days and nobody knew). The `stale` alert must fire on an empty table, on a table with the pipeline's other rows and none of
this set's, and on one with only failed runs; and stay quiet only while a success line is younger than maxAge.

Run: python3 charts/krateo-store-backup/tests/backup-alerts-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import re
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


NS = ""   # the release's namespace, read from the rendered Alerts below
OTHER_NS = "tenant-x-krateo-system-x-vc"   # a copy of a customer platform's pod, as our node collectors read it


def row(ago_seconds, body, svc=SVC, ns=None):
    esc = body.replace("'", "''")
    return (f"INSERT INTO otel_logs (Timestamp, ServiceName, Body, ResourceAttributes) VALUES "
            f"(now64(9) - INTERVAL {ago_seconds} SECOND, '{svc}', '{esc}', map('k8s.namespace.name', '{ns or NS}'))")


try:
    L.start(grants=False)
    docs = L.render(L.sets_values([SET, OTHER], alerting={"enabled": True, "maxAge": "26h", "failedWindow": "1d"}, s3={"endpoint": "http://x:9000", "bucket": "b"}))
    alerts = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "Alert"}
    ok(sorted(alerts) == ["krateo-store-backup-audit-failed", "krateo-store-backup-audit-stale", "krateo-store-backup-billing-failed", "krateo-store-backup-billing-stale"],
       "two Alerts per set", sorted(alerts))
    stale, failed = alerts["krateo-store-backup-audit-stale"], alerts["krateo-store-backup-audit-failed"]
    NS = next(d["metadata"]["namespace"] for d in docs if d["kind"] == "Alert")
    ok(stale["thresholdType"] == "below" and stale["threshold"] == 1 and failed["thresholdType"] == "above" and failed["threshold"] == 1,
       "stale is below 1, failed is above 1 (not 0: above is value >= threshold)")
    ok(failed["interval"] == "15m" and stale["interval"] == "15m", "both alerts are evaluated every 15 minutes (HyperDX evaluates once per full interval: a 1d interval is up to a day late)", (failed["interval"], stale["interval"]))
    interval = {"15m": "15 MINUTE", "1d": "1 DAY"}

    def count(spec):
        q = f"SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL {interval[spec['interval']]} AND ({spec['where']})"
        return int(L.ch(q))

    def fires(spec):
        n = count(spec)
        return n < spec["threshold"] if spec["thresholdType"] == "below" else n >= spec["threshold"]      # HyperDX: above is >=, below is <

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

    # the failed alert: a failure in the last maxAge (2h here) with no later success; the window is 15 minutes
    reset()
    ok(not fires(failed), "an EMPTY table: failed is quiet (no rows, count 0, below the threshold 1)")
    L.ch(heartbeat)
    ok(not fires(failed), "no failed line: quiet (this is the check that a threshold of 0 would fail: 0 >= 0)")
    L.ch(row(20 * 60, line("audit", "failed")))
    ok(fires(failed), "a failure 20 minutes ago, no success ever, in a 15-minute window: failed fires (the failure itself is outside the window)")
    L.ch(row(300, line("audit", "success")))
    ok(not fires(failed), "a later success clears it")
    L.ch(row(100, line("audit", "failed")))
    ok(fires(failed), "a newer failure fires again")
    ok(count(failed) > 0, "CONTROL red means a count at or above the threshold", count(failed))
    reset()
    L.ch(heartbeat)
    L.ch(row(3 * 3600, line("audit", "failed")))
    ok(not fires(failed), "a failure older than maxAge with no success since: failed is quiet (stale's case)")
    ok(fires(stale), "... and stale fires for it")
    L.ch("TRUNCATE TABLE otel_logs")
    L.ch(heartbeat)
    L.ch(row(100, line("billing", "failed")))
    ok(not fires(failed), "another set's failure does not fire this set's alert")
    L.ch(row(100, line("audit", "failed"), "another-service"))
    ok(not fires(failed), "nor does a line from another service")
    L.ch(row(900, line("audit", "failed")))
    L.ch(row(1000, line("audit", "success"), "another-service"))
    ok(fires(failed), "a success of another service does not clear it")
    # two namespaces: a customer platform's copy of the pod writes the same service name and set name from another namespace
    reset()
    L.ch(heartbeat)
    L.ch(row(100, line("audit", "success"), ns=OTHER_NS))
    ok(fires(stale), "a success of the same set from ANOTHER namespace does not keep stale green")
    L.ch(row(100, line("audit", "success")))
    ok(not fires(stale), "and our own namespace's success does")
    ok(f"ResourceAttributes['k8s.namespace.name'] = '{NS}'" in stale["where"] and f"k8s.namespace.name'] = '{NS}'" not in failed["where"],
       "only stale is limited to the release's namespace; failed is not (it pairs by namespace instead)", NS)
    reset()
    L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"), ns=OTHER_NS))
    ok(fires(failed), "a failed backup from ANOTHER namespace fires failed (a fault inside a customer platform must reach us)")
    # the pairing is per namespace
    reset(); L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"))); L.ch(row(300, line("audit", "success"), ns=OTHER_NS))
    ok(fires(failed), "(a) our failure, then ANOTHER namespace's success of the same set: still fires")
    L.ch(row(100, line("audit", "success")))
    ok(not fires(failed), "(b) our failure, then our success: clears")
    reset(); L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"), ns=OTHER_NS)); L.ch(row(300, line("audit", "success"), ns=OTHER_NS))
    ok(not fires(failed), "(c) another namespace's failure, then its own success: clears")
    reset(); L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"), ns=OTHER_NS)); L.ch(row(300, line("audit", "success")))
    ok(fires(failed), "(d) another namespace's failure, then OUR success: still fires")
    reset(); L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"))); L.ch(row(20 * 60, line("audit", "failed"), ns=OTHER_NS)); L.ch(row(300, line("audit", "success")))
    ok(fires(failed), "(e) both namespaces failed, only ours succeeded: theirs keeps it firing")
    L.ch(row(100, line("audit", "success"), ns=OTHER_NS))
    ok(not fires(failed), "(f) and when theirs succeeds too, it is quiet")
    reset(); L.ch(heartbeat)
    L.ch(row(20 * 60, line("audit", "failed"), ns=OTHER_NS))
    ok("pod_namespace" in failed.get("runbook", "") and "k8s.namespace.name" in failed.get("runbook", ""), "the failed runbook query shows the pod's namespace")
    # the runbook query runs
    m = re.search(r"SELECT .*? ORDER BY Timestamp DESC", failed["runbook"])
    out = L.ch(m.group(0).replace("INTERVAL 7200 SECOND", "INTERVAL 1 DAY") + " FORMAT TSV") if m else ""
    ok(OTHER_NS in out, "the runbook query returns the failed run with its pod namespace", out)
    # a frequent set: stale over minutes, evaluated every 5, and the clean-up's own alert
    docsf = L.render(L.sets_values([SET, {"name": "recent", "mode": "frequent", "schedule": "1-59/5 * * * *", "retentionDays": 3, "frequent": {"baseSet": "audit"}}], s3={"endpoint": "http://x:9000", "bucket": "b"}))
    fa = {d["metadata"]["name"]: d["spec"] for d in docsf if d["kind"] == "Alert" and "-recent-" in d["metadata"]["name"]}
    ok(sorted(fa) == ["krateo-store-backup-recent-cleanup", "krateo-store-backup-recent-stale"], "a frequent set has a stale and a clean-up alert, no failed one", sorted(fa))
    fs, fc = fa["krateo-store-backup-recent-stale"], fa["krateo-store-backup-recent-cleanup"]
    interval.update({"5m": "5 MINUTE", "1h": "1 HOUR"})
    clean = lambda result: json.dumps({"event": "krateo.backup.cleanup", "set": "recent", "result": result, "reason": "", "deleted": 1, "refused": 0, "duration_seconds": 1}, separators=(",", ":"))  # noqa: E731
    reset(); L.ch(heartbeat)
    ok(fires(fs) and fires(fc), "a frequent set that never ran: both fire")
    L.ch(row(13 * 60, line("recent", "success"))); L.ch(row(60, line("recent", "failed"))); L.ch(row(60, line("audit", "success")))
    ok(fires(fs), "last good copy 13 minutes ago, a failed one since, another set's success: stale fires")
    L.ch(row(11 * 60, line("recent", "success")))
    ok(not fires(fs), "last good copy 11 minutes ago (one run missed): quiet")
    L.ch(row(3600, clean("failed"))); L.ch(row(3600, clean("partial")))
    ok(fires(fc), "only failed and partial clean-ups: the clean-up alert fires")
    L.ch(row(7200, clean("success")))
    ok(not fires(fc), "a clean-up that ended well 2 hours ago: quiet")

    # the rendered annotation is the name both wheres look for
    cron = next(d for d in docs if d["kind"] == "CronJob")
    svc = cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["annotations"]["resource.opentelemetry.io/service.name"]
    ok(svc == SVC and all(f"ServiceName = '{svc}'" in sp["where"] for sp in alerts.values()),
       "the pod's service.name annotation is the name both alerts' wheres look for", svc)
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
