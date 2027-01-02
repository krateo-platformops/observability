---
type: Runbook
title: observability — planned maintenance windows in the SLO figures
description: How declared maintenance windows reach ClickHouse, the exclusion rule, the maintenance-aware SLI statements and dashboard tiles, and how an auditor recomputes the availability and page-ready figures by hand from the windows table and the raw points.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [slo, sli, maintenance, clickhouse, audit]
timestamp: 2026-12-19T00:00:00Z
---

# Planned maintenance windows in the SLO figures

A planned downtime is **declared**, never detected: an administrator creates a cluster-scoped `MaintenanceWindow`
object (`observability.krateo.io/v1alpha1`; the kind is shipped by the alert-provider-crds chart and may be absent on a cluster).
This page is the SLO side: how the declared windows get into ClickHouse, which data points the SLO statements then leave out, and how to
check any figure by hand.

## What a window is, as far as the SLO side cares

| Field | Meaning |
|-------|---------|
| `spec.start` | RFC 3339 instant the window opens. A start in the past is allowed (a backfill). |
| `spec.end` | Optional. Absent = the window is **open** and lasts until it is set; once set it may only move earlier. |
| `spec.settle` | Duration, default `10m`: how long after `end` the data is still left out (the cluster is coming back). |
| `spec.reason` | Free text, 1 to 256 characters. |

The **effective interval** of a window W is `[W.start, W.end + W.settle)`; for an open window `[W.start, +inf)`.

## The exclusion rule

> A data point with time `t` is **excluded** iff some window W, whose latest state is not deleted, has
> `W.start <= t < W.end + W.settle` (an open window: `t >= W.start`).

`t` is the point's `TimeUnix` (the 60 s flush time of a delta span-metric point) or a log record's `Timestamp`. Everything else about a
statement is as before: the same metric names, the same error definition, the same percentile rule.

Consequences, stated so nobody has to infer them:

- A real fault that begins inside a window, or in its settle period, is not in these figures. It shows `settle` after the window ends at the
  earliest.
- **Availability is call-based**: calls not counted as errors over all calls. It says nothing about a period in which nobody called: an outage
  with no traffic is invisible to it. With no call left after the rule the figure is `NULL`, never 100 %.
- Undeclared downtime counts in full. History produced before the windows existed is not rewritten.
- Deleting a window removes its exclusion from then on (the store keeps the row, marked deleted).
- **The 30-day figure has a limit the others do not** (krateo-observability 0.1.110, krateo-slo-rollup 0.1.9). It reads `krateo_slo_daily`, a per-day
  rollup whose view applies the rule above to each point when it recomputes a day, and writes the day's calls split by `in_maintenance`. The view
  recomputes only its last `rollup.recomputeDays` (6) days, so a window declared, moved or deleted after a day was last computed does not change that
  day. `maintenance_not_applied_seconds` says how much of the maintenance time the figure could not leave out; the portal shows a note when it is above 0.
  An older rollup (0.1.8 and earlier) holds no flagged rows: its days read as not in maintenance, and the 30-day figure over them equals the old one.
- A 7-day figure over a cluster that was up a few hours a day is a correct figure over few events. The excluded time is shown beside it so that
  nobody reads it as seven days of service.

## How the windows reach ClickHouse

`maintenanceSync` (krateo-observability, `templates/maintenance-sync.yaml`, `files/maintenance-sync.sh`) is a CronJob, every 5 minutes by
default, that does a **full-state sync** of the kind into the table `krateo_maintenance_windows`:

- a window that is present and is not stored, or is stored differently, gets a new row;
- a window that is stored and is no longer present gets a new row with `deleted = 1`; it stops excluding;
- the list is read to the end (every page, following `metadata.continue`); a **failed** list (network, refusal, a 5xx, a timeout, an answer that is not a
  `MaintenanceWindowList`, a failure on any page) changes nothing and fails the pass; an **empty list the API answered** means no window exists and marks
  every stored window deleted. The script tells the two apart;
- **the kind not served** is decided by the API's own discovery. On a 404 the job asks `/apis` and `/apis/observability.krateo.io/v1alpha1`: if they answer
  and the group, the version or the resource is not served, no window is declared (removing a CRD deletes its objects), every stored live window is marked
  deleted (one INFO line), and a cluster that never had the kind has nothing stored, so nothing happens. If discovery fails, or contradicts the 404, the pass
  fails and changes nothing;
- an object that cannot be read exactly (no name, uid or start; an `end` or `settle` that does not parse; a settle over 24 h) is **skipped**: its stored row
  is left as it is, every other object is synced, the object is named in a WARN line and the pass exits non-zero at the end;
- a start or end outside 1970..2200 is **clamped** to the nearer of the two, with a WARN line naming the object and the field (a window "until the year
  9999" ends in 2200); the statements clamp whatever a row holds in the same way, so no stored value makes a statement fail;
- `declared_late` is the object's `status.declaredLate` when it has one, and `creationTimestamp > spec.start` only when it has no status;
- a pass that finds nothing changed writes nothing, and no pass sends DDL (the schema applier makes the table).

A window's start, end or deletion therefore reaches the figures within one sync period.

```sql
CREATE TABLE default.krateo_maintenance_windows (
  name String, uid String,
  start DateTime64(3, 'UTC'), end Nullable(DateTime64(3, 'UTC')),   -- NULL = open
  settle_seconds UInt32, reason String,
  declared_at DateTime64(3, 'UTC'), declared_late Bool,            -- created after spec.start
  deleted Bool, synced_at DateTime64(3, 'UTC'))
ENGINE = ReplacingMergeTree(synced_at) ORDER BY uid
```

One row is written per **state** of a window. The **latest row of a uid** (greatest `synced_at`) is its state; readers do not rely on the
engine having merged the history. The table has no TTL: a window is a few rows a year, and a TTL that removed a closed window's newest row
while an older, open row of the same uid was still in another part could bring the window back as open.

## The statements

At the end of `ops/slo-alert/sli-span-metrics.sql`, below the dashboard sections (the statements above them are unchanged, byte for byte):

| Statement | Returns, next to `window_seconds` and `maintenance_seconds` |
|-----------|--------------------------------------------------------------|
| `MAINTENANCE 1`: API availability (snowplow), maintenance excluded | `total_calls`, `sli_errors`, `excluded_calls`, `availability` |
| `MAINTENANCE 2`: page-ready p95 (`krateo.page.ready`, hard navigations, complete pages), maintenance excluded | per bucket layout: `bounds_ms`, `n`, `p95_lower_ms`, `p95_upper_ms`, `p95_within_target` (target p95 <= 2000 ms), `excluded_count` |
| `MAINTENANCE 3`: error rate (the log-line definition of `sli-queries.sql` SLI 3), maintenance excluded | per namespace: `errors`, `total_lines`, `excluded_records`, `errors_per_5m` |

The portal reads three more, the maintenance-aware **twins** of the statements it vendors. Each returns the columns of the statement it stands for, with
the same names, plus `window_seconds` and `maintenance_seconds` as above; with no window, or no row in the windows table, it returns exactly what its original
returns, plus 0 for both times:

| Statement | Twin of | Differs from it by |
|-----------|---------|--------------------|
| `MAINTENANCE 4`: availability per SLI class | `SLI 1` | the counts are over the points not excluded; a class whose every point was excluded keeps its row with `calls` 0 and a `NULL` availability |
| `MAINTENANCE 5`: error budget burn rate per SLI class | `Error budget burn rate, per SLI class` | the same; one statement for any `[start, end)`, so also the last hour |
| `MAINTENANCE 6`: availability and error budget per SLI class over `krateo_slo_daily FINAL` | `30d-1` | leaves out the rows the rollup flagged `in_maintenance`; adds `maintenance_not_applied_seconds` |

`maintenance_not_applied_seconds` (`MAINTENANCE 6`) is the part of `maintenance_seconds` that falls on a day whose rollup row was computed before that window's
latest state was synced (`day.computed_at < window.synced_at`): the rollup could not yet leave it out. Exactly: over the UTC days of `[toDate(start), toDate(end))`
that have a rollup row (a day's `computed_at` is the newest of its rows), take the union of the windows' effective intervals cut to `[start, end)` and to each
day, and subtract the same union over the days on which the window is applied (`computed_at >= synced_at`); time that an applied window covers is applied. A day
with no rollup row counts for neither. A window deleted or shortened after a day was computed is not counted: the day keeps its older exclusion until it is
recomputed or expires. `maintenance_seconds` and `window_seconds` are of the range given, not rounded to the whole days the figure reads.

Each takes `{start:DateTime64(9)}` and `{end:DateTime64(9)}`, the window `[start, end)`. `window_seconds` is `end - start`. `maintenance_seconds`
is the length of the **union** of the windows' effective intervals clipped to `[start, end)`: overlapping windows are counted once and an open
window runs to `end`. Page ready reads `Attributes['krateo.navigation.type'] = 'hard'` and `Attributes['krateo.page.incomplete'] != 'true'`, the two
dimensions the span-metrics connector of otel-collector-daemonset 0.1.53 and later emits. The dashboard "CMP performance SLOs" shows each as a
series with a tile beside it that draws the excluded time (`maintenance_seconds` of each bucket).

## Recomputing a figure by hand

An auditor needs three reads and some arithmetic. **All times are UTC**; compare a `DateTime64` column with explicit UTC literals, for example
`TimeUnix >= toDateTime64('2026-12-01 09:00:00', 9, 'UTC')`, so that the server's time zone cannot move a boundary. `krateo_maintenance_windows` stores
millisecond times (`DateTime64(3, 'UTC')`); the span-metric tables store `TimeUnix` as `DateTime` (seconds) or `DateTime64(9)` depending on how the
exporter created them, and the logs `Timestamp` as `DateTime64(9)`. A boundary is exact at the precision of the column.

1. **Read the windows**: `SELECT name, uid, start, end, settle_seconds, deleted, synced_at FROM krateo_maintenance_windows ORDER BY uid, synced_at`.
   Per `uid` keep the row with the greatest `synced_at`; drop the uid if that row has `deleted = 1`. A window's effective interval is
   `[start, end + settle_seconds)`, or `[start, +inf)` where `end` is `NULL`. (A stored time outside 1970-01-01..2200-01-01 counts as the nearer of the
   two, and a settle as at most one year, a defensive bound only; the contract is a settle of at most 24 h, which the sync enforces, and it stores
   nothing outside these ranges.)
2. **Read the raw points** of the statement for the range (the `WHERE` of the statement without the exclusion): `otel_metrics_sum` rows for availability,
   `otel_metrics_histogram` rows for page ready, `otel_logs` rows for the error rate. Mark a point excluded when its time `t` satisfies
   `start <= t < end + settle` for some live window (the start is in, the end plus settle is out).
3. **Do the arithmetic** of the statement on the points not excluded. The `maintenance_seconds` of the range is the length of the union of the intervals
   cut to the range.

The worked example is the fixture of `tests/maintenance-sli-docker.py`, **generated from it by that test** (which fails when this block differs from
what the fixture and the statements give), so the rows below are every input row and the figures are the statements' own.

<!-- BEGIN worked example (generated by tests/maintenance-sli-docker.py --write-doc; the test fails when it drifts) -->

Range `[2026-12-01 09:00:00, 2026-12-01 22:00:00)` UTC on a `TimeUnix DateTime64(9)` table, so `window_seconds = 46800`. Every time below is UTC, to the nanosecond where it has one.

**Step 1, the rows of `krateo_maintenance_windows`** (`ORDER BY uid, synced_at`):

| name | uid | start | end | settle_seconds | deleted | synced_at |
|------|-----|-------|-----|----------------|---------|-----------|
| w-nightly | u1 | 2026-12-01 10:00:00 | NULL | 600 | 0 | 2026-12-01 10:01:00 |
| w-nightly | u1 | 2026-12-01 10:00:00 | 2026-12-01 11:00:00 | 600 | 0 | 2026-12-01 11:02:00 |
| w-moved | u11 | 2026-12-01 18:10:00 | NULL | 0 | 0 | 2026-12-01 18:11:00 |
| w-moved | u11 | 2026-12-01 18:10:00 | 2026-12-01 19:30:00 | 0 | 0 | 2026-12-01 18:20:00 |
| w-moved | u11 | 2026-12-01 18:10:00 | 2026-12-01 18:40:00 | 0 | 0 | 2026-12-01 18:41:00 |
| w-short | u2 | 2026-12-01 14:00:00 | 2026-12-01 14:30:00 | 0 | 0 | 2026-12-01 14:31:00 |
| w-over-a | u3 | 2026-12-01 16:00:00 | 2026-12-01 16:30:00 | 600 | 0 | 2026-12-01 16:31:00 |
| w-over-b | u4 | 2026-12-01 16:20:00 | 2026-12-01 17:00:00 | 0 | 0 | 2026-12-01 17:01:00 |
| w-open | u5 | 2026-12-01 20:00:00 | NULL | 600 | 0 | 2026-12-01 20:01:00 |
| w-deleted | u6 | 2026-12-01 12:00:00 | 2026-12-01 12:30:00 | 600 | 0 | 2026-12-01 12:31:00 |
| w-deleted | u6 | 2026-12-01 12:00:00 | 2026-12-01 12:30:00 | 600 | 1 | 2026-12-01 13:00:00 |
| w-before | u7 | 2026-11-30 10:00:00 | 2026-11-30 11:00:00 | 600 | 0 | 2026-11-30 11:01:00 |
| w-after | u8 | 2026-12-02 10:00:00 | 2026-12-02 11:00:00 | 600 | 0 | 2026-12-02 11:01:00 |
| w-straddle | u9 | 2026-12-01 08:30:00 | 2026-12-01 09:15:00 | 600 | 0 | 2026-12-01 09:16:00 |

Keep the row with the greatest `synced_at` of each `uid`; drop the uid if that row is deleted. What is left, with its effective interval `[start, end + settle)` (`[start, +inf)` where `end` is NULL) and that interval cut to the range:

| window | effective interval | inside the range |
|--------|--------------------|------------------|
| w-before | [2026-11-30 10:00:00, 2026-11-30 11:10:00) | none: outside the range |
| w-straddle | [2026-12-01 08:30:00, 2026-12-01 09:25:00) | [2026-12-01 09:00:00, 2026-12-01 09:25:00) |
| w-nightly | [2026-12-01 10:00:00, 2026-12-01 11:10:00) | [2026-12-01 10:00:00, 2026-12-01 11:10:00) |
| w-short | [2026-12-01 14:00:00, 2026-12-01 14:30:00) | [2026-12-01 14:00:00, 2026-12-01 14:30:00) |
| w-over-a | [2026-12-01 16:00:00, 2026-12-01 16:40:00) | [2026-12-01 16:00:00, 2026-12-01 16:40:00) |
| w-over-b | [2026-12-01 16:20:00, 2026-12-01 17:00:00) | [2026-12-01 16:20:00, 2026-12-01 17:00:00) |
| w-moved | [2026-12-01 18:10:00, 2026-12-01 18:40:00) | [2026-12-01 18:10:00, 2026-12-01 18:40:00) |
| w-open | [2026-12-01 20:00:00, +inf) | [2026-12-01 20:00:00, 2026-12-01 22:00:00) |
| w-after | [2026-12-02 10:00:00, 2026-12-02 11:10:00) | none: outside the range |

The deleted window (`w-deleted`) is not in the list: it excludes nothing.

`maintenance_seconds` is the length of the UNION of the intervals inside the range (overlaps counted once): [09:00:00, 09:25:00) = 1500 s, [10:00:00, 11:10:00) = 4200 s, [14:00:00, 14:30:00) = 1800 s, [16:00:00, 17:00:00) = 3600 s, [18:10:00, 18:40:00) = 1800 s, [20:00:00, 22:00:00) = 7200 s. Total 1500 + 4200 + 1800 + 3600 + 1800 + 7200 = **20100**.

**Step 2, availability: the points** (`SELECT TimeUnix, Value, Attributes['krateo.sli.error'] FROM otel_metrics_sum WHERE MetricName = 'traces.span.metrics.calls' AND ServiceName = 'snowplow' AND TimeUnix >= {start} AND TimeUnix < {end}`):

| TimeUnix | calls | error | inside a window? |
|----------|-------|-------|------------------|
| 09:00:00 | 3 | false | excluded by w-straddle |
| 09:24:59 | 4 | true | excluded by w-straddle |
| 09:25:00 | 5 | false | kept: exactly the end + settle of w-straddle |
| 09:59:59 | 6 | false | no: kept |
| 09:59:59.999999999 | 28 | false | no: kept |
| 10:00:00 | 7 | true | excluded by w-nightly (w-nightly: exactly its start) |
| 11:09:59 | 8 | false | excluded by w-nightly |
| 11:09:59.999999999 | 26 | true | excluded by w-nightly |
| 11:10:00 | 9 | true | kept: exactly the end + settle of w-nightly |
| 12:10:00 | 10 | false | no: kept |
| 13:00:00 | 11 | true | no: kept |
| 14:00:00 | 12 | true | excluded by w-short (w-short: exactly its start) |
| 14:29:59 | 13 | false | excluded by w-short |
| 14:29:59.999999999 | 27 | true | excluded by w-short |
| 14:30:00 | 14 | true | kept: exactly the end + settle of w-short |
| 16:10:00 | 15 | false | excluded by w-over-a |
| 16:30:00 | 16 | true | excluded by w-over-a, w-over-b |
| 16:50:00 | 17 | false | excluded by w-over-b |
| 17:00:00 | 18 | true | kept: exactly the end + settle of w-over-b |
| 18:20:00 | 29 | true | excluded by w-moved |
| 18:40:00 | 30 | false | kept: exactly the end + settle of w-moved |
| 19:00:00 | 31 | true | no: kept |
| 19:59:59 | 19 | false | no: kept |
| 20:00:00 | 20 | true | excluded by w-open (w-open: exactly its start) |
| 21:59:59 | 21 | false | excluded by w-open |

- `total_calls` = the calls of the kept rows = 5 + 6 + 28 + 9 + 10 + 11 + 14 + 18 + 30 + 31 + 19 = **181**;
- `sli_errors` = those of them with error `true` = 9 + 11 + 14 + 18 + 31 = **83**;
- `excluded_calls` = the calls of the excluded rows = 3 + 4 + 7 + 8 + 26 + 12 + 13 + 27 + 15 + 16 + 17 + 29 + 20 + 21 = **218**;
- `availability` = 1 - 83 / 181 = **0.541436** (with `total_calls = 0` it would be NULL);
- `window_seconds` = 46800, `maintenance_seconds` = 20100.

**Step 3, page-ready p95: the points** (`SELECT TimeUnix, ExplicitBounds, BucketCounts, Count, Attributes FROM otel_metrics_histogram WHERE MetricName = 'traces.span.metrics.duration' AND ServiceName = 'krateo-frontend' AND Attributes['span.name'] = 'krateo.page.ready' AND TimeUnix >= {start} AND TimeUnix < {end}`), all with the bounds 25, 50, 100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000 ms and an overflow bucket; the buckets shown are the non-empty ones:

| TimeUnix | navigation | incomplete | non-empty buckets (upper bound: calls) | Count | counted? |
|----------|------------|------------|----------------------------------------|-------|----------|
| 09:10:00 | hard | (absent) | 500: 10 | 10 | excluded by w-straddle |
| 09:20:00 | hard | (absent) | 100: 50 | 50 | excluded by w-straddle |
| 10:00:00 | hard | (absent) | 2000: 40 | 40 | excluded by w-nightly |
| 10:30:00 | hard | (absent) | 5000: 7 | 7 | excluded by w-nightly |
| 11:10:00 | hard | (absent) | 250: 5, 1500: 3 | 8 | yes |
| 12:00:00 | hard | (absent) | 50: 1 | 1 | yes |
| 13:00:00 | hard | (absent) | 1000: 9, 2000: 2 | 11 | yes |
| 13:05:00 | soft | (absent) | 10000: 4 | 4 | no: not a hard navigation |
| 13:06:00 | hard | true | overflow: 6 | 6 | no: incomplete page |
| 13:07:00 | hard | false | 750: 1 | 1 | yes |
| 16:45:00 | hard | (absent) | 25: 12 | 12 | excluded by w-over-b |
| 17:00:00 | hard | (absent) | 2500: 2, 5000: 1 | 3 | yes |
| 18:00:00 | hard | (absent) | overflow: 1 | 1 | yes |
| 18:30:00 | hard | (absent) | 100: 9 | 9 | excluded by w-moved |
| 19:00:00 | hard | (absent) | 250: 4 | 4 | yes |
| 20:30:00 | hard | (absent) | 50: 100 | 100 | excluded by w-open |

Add the buckets of the rows counted (`yes`) element by element (never rows with different bounds):

| upper bound (ms) | 50 | 250 | 750 | 1000 | 1500 | 2000 | 2500 | 5000 | overflow |
|---|---|---|---|---|---|---|---|---|---|
| calls | 1 | 9 | 1 | 9 | 3 | 2 | 2 | 1 | 1 |
| running total | 1 | 10 | 11 | 20 | 23 | 25 | 27 | 28 | 29 |

`n` = **29**; the rank is 0.95 * 29 = 27.55. The first running total at or above it is 28 in the bucket **5000**: the p95 is reported as that bucket's upper bound, "at most 5000 ms", and lies in (2500, 5000]. The target `p95 <= 2000` is not met.
`excluded_count` = the Count of the rows excluded = **228**.

**Step 4, error rate: the log records** (`SELECT Timestamp, ResourceAttributes['k8s.namespace.name'], SeverityNumber, ServiceName, ResourceAttributes['telemetry.source'] FROM otel_logs WHERE Timestamp >= {start} AND Timestamp < {end}`; a record is in scope unless its source is `k8s-events` or its service is one of the excluded ones of `sli-queries.sql`; an error is `SeverityNumber >= 17`):

| Timestamp | namespace | severity | service | source | counted? |
|-----------|-----------|----------|---------|--------|----------|
| 09:00:00 | team-a | 17 | app | logs | excluded by w-straddle |
| 09:30:00 | team-a | 17 | app | logs | yes |
| 09:31:00 | team-a | 9 | app | logs | yes |
| 10:00:00 | team-a | 21 | app | logs | excluded by w-nightly |
| 10:59:00 | team-b | 9 | app | logs | excluded by w-nightly |
| 11:10:00 | team-b | 17 | app | logs | yes |
| 12:15:00 | team-b | 17 | app | logs | yes |
| 13:00:00 | team-a | 17 | krateo-observability | logs | no: out of scope |
| 13:01:00 | team-a | 17 | app | k8s-events | no: out of scope |
| 13:02:00 | team-a | 17 | krateo-budget-evaluator | logs | no: out of scope |
| 14:29:59 | team-a | 17 | app | logs | excluded by w-short |
| 14:30:00 | team-a | 17 | app | logs | yes |
| 16:50:00 | team-b | 17 | app | logs | excluded by w-over-b |
| 18:00:00 | team-b | 9 | app | logs | yes |
| 18:30:00 | team-a | 17 | app | logs | excluded by w-moved |
| 19:00:00 | team-a | 17 | app | logs | yes |
| 21:00:00 | team-b | 17 | app | logs | excluded by w-open |

- `team-a`: `errors` = 3, `total_lines` = 4, `excluded_records` = 4, `errors_per_5m` = 3 * 300 / (46800 - 20100) = **0.033708**.
- `team-b`: `errors` = 2, `total_lines` = 3, `excluded_records` = 3, `errors_per_5m` = 2 * 300 / (46800 - 20100) = **0.022472**.

<!-- END worked example -->

## Operating it

- **Is the sync alive?** `SELECT max(synced_at) FROM krateo_maintenance_windows` only moves when something changed. Look at the CronJob
  `<release>-maintenance-sync` (before 0.1.138 `<namespace>-<release>-maintenance-sync`): its last Job succeeded, and its log says `in sync`, `synced` or `not served`.
- **Do not suspend the CronJob to switch the sync off**: `sre-kubernetes-events-missing` waits for the event of its Job (0.1.138) and fires after 30 minutes. Set `maintenanceSync.enabled=false`.
- **A window does not exclude.** Check, in order: the object exists (`kubectl get maintenancewindows`); the latest row of its uid is not deleted
  and has the end you expect (read 1); the points you expect to be excluded lie in `[start, end + settle)`; the sync ran after you changed it.
- **A pass fails** with `the list failed`: the job's ServiceAccount cannot list the kind, or the API refused or answered something else. Nothing was
  changed, and the next pass retries. A ClickHouse connection error (209, 210, refused, a host that does not resolve), a table that is not there yet (60) and a
  Kubernetes API that cannot be reached are retried inside the pass, with a doubling backoff, until a margin before the Job's `activeDeadlineSeconds`
  (the log says `trying again in this pass`, with the error); only a failure that lasts that long exits 1. With `objects that cannot be read exactly were skipped`: the log names them; fix or delete them (every other window was synced).
- **The dashboard's maintenance tiles** are rendered only when the release creates and syncs the table (`schemaApplier.enabled` and
  `maintenanceSync.enabled`). After an upgrade they need the first schema run (the table is made by the schema applier, which can be refused until
  ClickHouse has rolled: the next 15-minute pass makes it); until then the tiles show an error and the statements fail with an unknown table.
- **Cluster-scoped RBAC.** The sync is the one place this chart creates a ClusterRole and a ClusterRoleBinding (named `<namespace>-<release>-maintenance-sync`):
  `list` on `maintenancewindows.observability.krateo.io`, nothing else. The identity that installs the release needs `create` on `clusterroles` and
  `clusterrolebindings`; where it may not, set `maintenanceSync.enabled=false`, which renders none of the sync (no ServiceAccount, ClusterRole, binding,
  ConfigMap or CronJob) and leaves the maintenance tiles out; the declared windows are then not read and the maintenance-aware figures exclude nothing.
- **Known behaviour: the kind is not served.** A pass that finds the kind not served (a CRD removed, or briefly missing from discovery while the API
  server restarts or the CRD is re-established) marks every stored live window deleted; the next pass (5 minutes later) writes the windows that still
  exist live again. For those minutes the figures of a past range do not exclude them, and an open window stops excluding. No data is lost (rows are
  only appended). On such a cluster, while the table cannot be read (an upgrade before the schema pass, ClickHouse down), the pass exits 0 with one WARN
  line, because there is nothing it could write; where the kind IS served, an unreadable table fails the pass.
- **Known behaviour: discovery needs RBAC.** To tell "kind not served" from a failure the job reads `/apis` and `/apis/observability.krateo.io/v1alpha1`.
  The default `system:discovery` role allows that to every authenticated identity. On a cluster that denies discovery to the job's ServiceAccount, a
  cluster WITHOUT the CRD fails every pass (`the list answered 404 and discovery failed`, exit 1); grant `get` on the non-resource URLs `/apis` and
  `/apis/observability.krateo.io/*` to the ServiceAccount (or install the CRD) there. Clusters with the CRD are not affected.
- **Nothing alerts when the store itself is down**: alerts are evaluated against the store. That needs a check from outside the store and is tracked
  separately.

## Alerts and windows

Everything above is the SLO side. A declared window also reaches the **alerts**: alert-provider (alert-provider-crds 0.2.97 or later) holds back the
incident of an Alert whose firing a window explains. This chart decides, for each of its default alerts, whether a window may do that.

### What a window holds back

- A default alert that sets nothing (policy *Suppress*, the default) opens no incident while a window reaches it. The firing is not hidden: the Alert's
  `OpensIncidents` condition says `False`, reason `MaintenanceWindow`, with the window's name; an Event `SuppressedForMaintenance` and
  `status.lastSuppressed` record the firing.
- For how long: from `spec.start` until `spec.end`, plus `spec.settle` (default 10 minutes), plus **the alert's own interval**, because the alerting
  backend judges the last interval and that interval still holds the downtime. A 15-minute alert is held back 25 minutes after a window ends with the
  default settle; a 1-hour alert 1 hour 10 minutes. A real fault that begins inside a window is seen that long after it ends, at the earliest.
- A window has no selector: it reaches every alert that does not opt out, cluster-wide. Declare it narrowly in time instead (below).

### What it never does

- It never holds back an alert whose `spec.maintenancePolicy` is `Ignore`: such an alert is judged as if no window existed, and its firing opens its
  incident at once. Of the 113 default alerts, 47 set `Ignore`. They are the ones planned downtime cannot cause and that would hurt if missed:
  tampering and leaked secrets (a JWT or a credential in telemetry or traces), refused or abused access and rights, lost audit, collector and billing records (a loss inside a window is still a loss), records the export did not deliver, certificates (about to expire, a wrong
  name or chain), an Alert that was refused, a full or filling volume and the telemetry store's disk, a backup that is not good, objects left behind by a composition whose Helm release was gone, an object snowplow could not refresh by itself, a gateway
  configuration that was refused, a changed sign-in key, and the session relay's credit state and permissions. The table, one reason each, is `hack/maintenance-policy.yaml`;
  `hack/check-maintenance-policy.py` (in lint) fails for a default alert with no line in it, or one whose value in `values.yaml` differs.
- It never changes what HyperDX says: `status.state` is what HyperDX reports. It never deletes or edits an Alert.
- It never silences on a failure to read: if alert-provider cannot read the windows, a firing opens its incident as if none was declared, and the Alert
  says so (`MaintenanceWindowsRead`).
- A daily-interval alert that must be heard: a window every night leaves a `1d` alert never judged; give it `Ignore` or a shorter interval.

### Changing it

`maintenancePolicy` is an optional key of every alert entry (`Suppress` or `Ignore`), like `severity`: set it on an entry of `defaultAlerts.extraAlerts`,
or on a copy of a default entry (list the default in `defaultAlerts.disabled` and add yours under a new name; a customer who replaces
`defaultAlerts.alerts` carries the key on their entries). An unset key renders nothing. alert-provider-crds older than 0.2.97 drops the field
(the Alert is then held back by a window, as before); alert-provider 0.2.97 or later is needed to act on it.

### A window nobody closed

An open window (no end) holds back every alert that does not set `Ignore`, for as long as nobody sets its end. The alert `sre-maintenance-window-open-too-long`
(Medium, `Ignore`) fires when a window started more than `defaultAlerts.maintenanceWindows.openMaxHours` hours ago (24 by default, at least 1) and has no end or an
end still ahead. It reads `krateo_maintenance_windows`, the table the sync fills every 5 minutes, so a window closed a moment ago may read open for that long, and it
exists only where ClickHouse, the schema applier and `maintenanceSync` are on. Its runbook says how to close the window: read it, set the end (it can only move
earlier, never later), or delete a window declared by mistake. A window that is long on purpose is a reason to raise the value, not to switch the alert off.
It cannot see a window when ClickHouse is down, and nothing alerts when the store itself is down.

### Declaring a window narrowly around a restart

The window is cluster-scoped; only an administrator declares it. For a ClickHouse restart:

1. Create it just before the roll, with a start and no end (an open window), a short reason, and a settle no longer than the store needs to come back:
   `kubectl apply -f` an object with `spec.start` (now), `spec.settle: 5m`, `spec.reason: clickhouse restart`.
2. When the pod is ready and the collectors have drained their buffers, set the end to now (`kubectl patch maintenancewindow NAME --type merge -p
   '{"spec":{"end":"<RFC 3339 now>"}}'`). The end can only move earlier once set; an open window holds everything back until it is set, so do not leave it open.
3. Its reach ends `settle` plus each alert's interval after that. Alerts that must stay loud need no window handling: they are the `Ignore` ones.
4. The SLO figures leave the same interval out (the sections above); both read the same object.

Do not declare a window for downtime that is not planned, and not for a longer time than the work takes: a real fault that begins inside it is seen only
after it ends.
