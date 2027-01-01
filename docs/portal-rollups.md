---
type: Configuration
title: Portal rollups — the statements that replace the heavy portal stages
description: For each heavy observability-page stage, the table that replaces its scan, the statement that reads it, and the grant. Installed by krateo-portal-rollup.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-portal-rollup
tags: [clickhouse, portal, rollup, restaction]
timestamp: 2026-12-02T00:00:00Z
---

# Portal rollups

Four RESTActions of the observability page re-read and re-parse a day (or a week) of `otel_logs`,
`otel_metrics_gauge` or `otel_metrics_histogram` on every call. `krateo-portal-rollup` keeps
per-minute copies of what they need, fed on insert, and this page lists the statement that reads
each one. **The RESTActions are not changed by this repository**: the frontend switches each stage
to the statement below, when the rollup has finished its backfill (see [Switching](#switching)).

Every statement here is tested against the original stage text, on the ClickHouse the platform
runs, over the same rows, for every range and for several `now()` (`tests/portal-rollups-docker.py`,
workflow `check-portal-rollups`): the result is **identical**, no bound needed. The test reads the
statements from this file, between the `<!-- stage: ... -->` markers, so the file cannot drift from
what is proven.

| RA | stage | reads | replaces a scan of | measured on a production cluster (24 h call) |
|---|---|---|---|---|
| obs-error-log-digest | `digest` | `krateo_portal_error_1m` | `otel_logs` | 1.32 GB |
| obs-error-log-digest | `tot` | `krateo_portal_error_1m` | `otel_logs` | 1.32 GB |
| obs-resource-usage-series | `usage` | `krateo_portal_usage_1m` | `otel_metrics_gauge` | 901 MB |
| obs-log-stream | `stream` | `krateo_portal_log_stream`, `krateo_portal_log_services` | `otel_logs` | 812 MB |
| obs-reconcile-perf | `phases` | `krateo_portal_hist_1m` | `otel_metrics_histogram` | 271 MB |

The user the portal's endpoint logs in as, `snowplow_reader`, has `SELECT` on the five tables above
and on nothing else new (not on `krateo_portal_rollup_state`). `digest`, `tot`, `stream` and `phases`
also read their source table for at most one minute of rows: see [The window edge](#the-window-edge).

## The window edge

Every window is rolling and ends at `now()`: `TimestampTime > now() - INTERVAL iv`. The rollups
are per minute, so a window that starts mid-minute cuts a minute in two, and the rollup alone would
answer for the whole minute. Where that matters (`digest`, `tot`, `phases`) the statement takes the
whole minutes **after** the one holding the edge from the rollup, and the rows of the edge minute,
those later than the edge and earlier than the minute's end, from raw rows: for `digest` and `tot`
from `krateo_portal_log_stream` (time-sorted, the edge minute is a granule; it also holds the
digest's grouping message as `msg160`), for `phases` from `otel_metrics_histogram` (about an hour of
the four phase metrics, the source's primary key being by hour). At most 60 seconds of rows. The two
parts do not overlap and leave no gap, so the answer is exact. `usage` needs none: its window already starts on a bucket boundary, which
is a minute boundary. `stream` copies raw rows with their `TimestampTime`, so its window is exact
too.

If a window up to 59 seconds wider than asked is acceptable, drop the second arm of the `UNION ALL`
and read `minute >= toStartOfMinute(now() - INTERVAL {iv})` from the rollup alone (a single table, no
raw read; for `phases` it saves the hour of histogram rows). The difference from the original is then
exactly the rows with a `TimestampTime` between the start of the edge minute and the edge; the test
asserts that for `tot`.

## Placeholders

The statements are written for the same templating as the current RESTActions: `{iv}` is
`1 HOUR`, `24 HOUR` or `7 DAY` (`6 HOUR` where the stage already accepted it); in `usage`, `{bk}` is
the bucket (`2 MINUTE` for 1h, `15 MINUTE` for 6h, `1 HOUR` for 24h, `6 HOUR` for 7d) and `{iv}` its
window; in `stream`, `{lim}` is the clamped limit and `{svc_cond}` is either empty or the
service condition below. Nothing else changes: the same output columns, in the same order, with the
same names.

## obs-error-log-digest

`digest` (same columns: `service`, `msg`, `occurrences`, `last_ts`). The ORDER BY gains
`service, msg` after `occurrences DESC`: the original leaves ties in arbitrary order, this makes them
stable; which of two groups of equal count is cut at `LIMIT 40` is the only thing that changes, and
it was arbitrary before.

<!-- stage: digest -->
```sql
SELECT service, msg, sum(n) AS occurrences,
       formatDateTime(max(last), '%Y-%m-%dT%H:%i:%SZ') AS last_ts
FROM (
    SELECT service, msg, sum(occurrences) AS n, max(last_ts) AS last
    FROM krateo_portal_error_1m
    WHERE minute >= toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
    GROUP BY service, msg
    UNION ALL
    SELECT service, msg, count() AS n, max(ts) AS last
    FROM (
        SELECT ServiceName AS service, msg160 AS msg, Timestamp AS ts
        FROM krateo_portal_log_stream
        WHERE lvl = 'ERROR'
          AND TimestampTime > now() - INTERVAL {iv}
          AND TimestampTime < toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
    )
    GROUP BY service, msg
)
GROUP BY service, msg
ORDER BY occurrences DESC, service, msg
LIMIT 40
FORMAT JSON
```

`tot` (same columns: `total`, `distinct_problems`; `uniqExact` over the union is the number of
distinct `(service, message)` pairs in the window, as before):

<!-- stage: tot -->
```sql
SELECT sum(n) AS total, uniqExact((service, msg)) AS distinct_problems
FROM (
    SELECT service, msg, sum(occurrences) AS n
    FROM krateo_portal_error_1m
    WHERE minute >= toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
    GROUP BY service, msg
    UNION ALL
    SELECT service, msg, count() AS n
    FROM (
        SELECT ServiceName AS service, msg160 AS msg
        FROM krateo_portal_log_stream
        WHERE lvl = 'ERROR'
          AND TimestampTime > now() - INTERVAL {iv}
          AND TimestampTime < toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
    )
    GROUP BY service, msg
)
FORMAT JSON
```

The search box (`q`) is applied in the RA's jq, as now: the SQL has no substring or service filter.
Grants: `snowplow_reader` has `SELECT` on `krateo_portal_error_1m` (and on `otel_logs`, which it
already had).

## obs-resource-usage-series

`usage` (same columns: `ts`, `cpu_cores`, `mem_gib`). The rollup keeps the per-pod sum and count
per minute: the stage averages a pod's samples inside a minute, then adds the pods, then averages the
minutes of each bucket, and the total of a minute is a sum of per-pod averages, which a per-minute
total of raw sums cannot give once two scrape rounds land in one minute. The window starts on a
bucket boundary, so no source read is needed. `FINAL` gives one row per minute, metric and pod, merged in
the order of the key. Grouping by pod instead holds every pod of every minute in memory: 1.1 GB for
7 days of 600 pods, and ten such calls at once did not fit in a server of 8 GiB.

<!-- stage: usage -->
```sql
SELECT toUnixTimestamp(t) AS ts, round(avgIf(vt, m='cpu'), 2) AS cpu_cores, round(avgIf(vt, m='mem')/1073741824, 2) AS mem_gib
FROM (
    SELECT toStartOfInterval(minute, INTERVAL {bk}) AS t, minute AS s, m, sum(sum_v / n) AS vt
    FROM krateo_portal_usage_1m FINAL
    WHERE minute >= toStartOfInterval(now() - INTERVAL {iv}, INTERVAL {bk})
    GROUP BY t, s, m
)
GROUP BY ts
ORDER BY ts
FORMAT JSON
```

Floating point: the sums are added in a different order than on the raw samples, so a value can
differ in its last binary digit before `round(.., 2)`; a result changes only if the exact figure
sits within about 1e-12 of a rounding boundary. The test uses values whose sums are exact.
Grants: `SELECT` on `krateo_portal_usage_1m`.

## obs-log-stream

`stream` (same columns: `ts`, `svc`, `lvl`, `msg`). The table holds only the lines the stage can
return (errors, and warnings that are not snowplow's), already cut and upper-cased, sorted by
`(TimestampTime, Timestamp)`. The existing sort key of `otel_logs` does not serve this stage: it is
`(ServiceName, TimestampTime, Timestamp)`, there is no time-first order, and the stage filters on a
JSON field of `Body` that no index covers, so "the newest N" parses every row of the window. Sorted
time-first, the newest N, scoped to a service or not, is read from the end of the table and stops at
N. (Sorted by service first, the newest N of one service is as short a read, but the unscoped tail,
and the one minute the digest reads at its window edge, are a granule per service.) The ORDER BY
names both columns: `TimestampTime` is `toDateTime(Timestamp)`, the exporter's default, so the order
is the original's `Timestamp DESC`, and it is the key's.

The service resolver of the original reads `otel_logs` for every service that ever logged; it
reads `krateo_portal_log_services` instead (every service seen in the last `rollup.ttlDays` days,
of any level), so a service that logged only at info still resolves to itself. `{svc_cond}`, when
`serviceName` is set (sanitised to letters, digits, dot and hyphen, as now; `{svc}` is that value):

```sql
AND ServiceName IN (SELECT ServiceName FROM krateo_portal_log_services WHERE ServiceName='{svc}' OR startsWith('{svc}', concat(ServiceName,'-')) GROUP BY ServiceName ORDER BY length(ServiceName) DESC LIMIT 1)
```

<!-- stage: stream -->
```sql
SELECT formatDateTime(Timestamp,'%Y-%m-%dT%H:%i:%SZ') AS ts, ServiceName AS svc, lvl, msg
FROM krateo_portal_log_stream
WHERE TimestampTime > now() - INTERVAL {iv} {svc_cond}
ORDER BY TimestampTime DESC, Timestamp DESC
LIMIT {lim}
FORMAT JSON
```

The one bounded difference is at the retention edge, and it is not in the rows: `otel_logs` drops
whole day partitions, so a service whose last line is 7 to 8 days old is gone from `otel_logs` and
still in `krateo_portal_log_services` (8 days). A `serviceName` that is a longer name with that
service as its `-` prefix then resolves to it here and to a shorter prefix (or to nothing) there.
Either way no line of that service is inside a window the stage offers (7 days at most), so the
lines returned are the same unless the longer name also has a shorter live prefix; the difference
lasts at most one day per service. Grants: `SELECT` on `krateo_portal_log_stream` and
`krateo_portal_log_services`.

## obs-reconcile-perf

`phases` (same columns: `metric`, `mean_ms`, `samples`). Per series (metric, instance,
composition resource, composition attribute, start time) the original takes `max - min` of the
cumulative `Sum` and `Count` inside the window, or `max` alone when the series started inside it.
The rollup keeps the per-minute `min` and `max` of each, which compose exactly:
`min` of minutes' mins and `max` of minutes' maxes are the window's. The counter reset is handled by
the series key, unchanged: a restarted process has a new `StartTimeUnix`, hence a new series.

<!-- stage: phases -->
```sql
SELECT metric, round(sum(dsum)/nullif(sum(dcount),0)*1000, 0) AS mean_ms, sum(dcount) AS samples
FROM (
    SELECT metric, sid, gvr, pgvr, st,
           max(mx_s) - if(any(st) > now() - INTERVAL {iv}, 0, min(mn_s)) AS dsum,
           max(mx_c) - if(any(st) > now() - INTERVAL {iv}, 0, min(mn_c)) AS dcount
    FROM (
        SELECT metric, sid, gvr, pgvr, st, min(min_sum) AS mn_s, max(max_sum) AS mx_s, min(min_count) AS mn_c, max(max_count) AS mx_c
        FROM krateo_portal_hist_1m
        WHERE minute >= toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
        GROUP BY metric, sid, gvr, pgvr, st
        UNION ALL
        SELECT MetricName AS metric,
               ResourceAttributes['service.instance.id'] AS sid,
               ResourceAttributes['krateo.io/composition-gvr'] AS gvr,
               Attributes['krateo.composition.gvr'] AS pgvr,
               StartTimeUnix AS st, min(Sum) AS mn_s, max(Sum) AS mx_s, min(Count) AS mn_c, max(Count) AS mx_c
        FROM otel_metrics_histogram
        WHERE MetricName IN ('unstructured_runtime.reconcile.queue.wait.duration_seconds','unstructured_runtime.reconcile.get.duration_seconds','composition_rbac_generation_duration_seconds','composition_rbac_apply_duration_seconds')
          AND TimeUnix > now() - INTERVAL {iv}
          AND TimeUnix < toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE
        GROUP BY metric, sid, gvr, pgvr, st
    )
    GROUP BY metric, sid, gvr, pgvr, st
)
GROUP BY metric
FORMAT JSON
```

Grants: `SELECT` on `krateo_portal_hist_1m`.

## What it costs and what it reads

Retention of every rollup is `rollup.ttlDays` (8) days, so the 7-day window and the usage chart's
bucket-aligned start (up to 6 hours earlier) are both inside it. Read sizes after the switch are in
the description of the pull request that added the chart (measured on fixture rows; estimated for
a production cluster with the method stated there).

The views run on every insert into `otel_logs`, `otel_metrics_gauge` and `otel_metrics_histogram`,
inside the collector's insert. They parse `Body` as JSON once per row for each of the two log views
that filter on it (`krateo_portal_error_1m_mv`, `krateo_portal_log_stream_mv`), and read only
`ServiceName` and `TimestampTime` for the third. No writer needs a new grant: the views run with the
rights of `portal_rollup`, which creates them (`DEFINER = CURRENT_USER SQL SECURITY DEFINER`), so they see the
rows of every login, also of one that may only INSERT (`gateway-writer`, `chlog-writer`). While the views
exist that user must exist too.
A view that fails fails the insert that triggered it: that is how every materialized view in this
platform (the audit mirror, the trace-id index) behaves.

## Switching

The apply Job logs `<table>: backfilled N days up to <unix>` per table once its backfill is done
(about `backfill.lagSeconds`, 5 minutes (the chart refuses less than 60 seconds: rows stamped just before the cutover are inserted after it, and an earlier backfill would lose them), after the cutover that the log line `view created, cutover
<unix>` names, on the first run after install, and the schedule is every 15 minutes). Until then a
table is missing the minutes between its cutover and its backfill, and an older state is also
inside the sources' retention only. Read `krateo_portal_rollup_state` as an administrator to check:

```sql
SELECT rollup, cutover, backfilled_at FROM krateo_portal_rollup_state FINAL ORDER BY rollup
```

`backfilled_at` of `1970-01-01 00:00:00` means the backfill has not run yet.
