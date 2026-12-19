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
- **The 30-day statements (over `krateo_slo_daily`) are not maintenance-aware in this version.** They read a per-day rollup that cannot apply a
  sub-day exclusion; making the rollup maintenance-aware is the next step. A stopped cluster emits no events, so in practice the 30-day figures
  differ only by the events of the settle periods.
- A 7-day figure over a cluster that was up a few hours a day is a correct figure over few events. The excluded time is shown beside it so that
  nobody reads it as seven days of service.

## How the windows reach ClickHouse

`maintenanceSync` (krateo-observability, `templates/maintenance-sync.yaml`, `files/maintenance-sync.sh`) is a CronJob, every 5 minutes by
default, that does a **full-state sync** of the kind into the table `krateo_maintenance_windows`:

- a window that is present and is not stored, or is stored differently, gets a new row;
- a window that is stored and is no longer present gets a new row with `deleted = 1`; it stops excluding;
- a **failed** list (network, refusal, a 5xx, an answer that is not a `MaintenanceWindowList`) changes nothing and fails the pass; an **empty
  list the API answered** means no window exists and marks every stored window deleted. The script tells the two apart;
- a cluster that does not serve the kind (HTTP 404) is a healthy no-op: nothing is written and the pass succeeds;
- an object that cannot be read exactly (no uid or start, an `end` or `settle` that does not parse) fails the pass and writes nothing;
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

Each takes `{start:DateTime64(9)}` and `{end:DateTime64(9)}`, the window `[start, end)`. `window_seconds` is `end - start`. `maintenance_seconds`
is the length of the **union** of the windows' effective intervals clipped to `[start, end)`: overlapping windows are counted once and an open
window runs to `end`. Page ready reads `Attributes['krateo.navigation.type'] = 'hard'` and `Attributes['krateo.page.incomplete'] != 'true'`, the two
dimensions the span-metrics connector of otel-collector-daemonset 0.1.53 and later emits. The dashboard "CMP performance SLOs" shows each as a
series with a tile beside it that draws the excluded time (`maintenance_seconds` of each bucket).

## Recomputing a figure by hand

An auditor needs three plain reads and some arithmetic. The worked example is the fixture of `tests/maintenance-sli-docker.py`, range
`[2026-12-01 09:00:00, 2026-12-01 22:00:00)`, so `window_seconds = 46800`.

### 1. The windows

```sql
SELECT name, uid, start, end, settle_seconds, deleted, synced_at
FROM krateo_maintenance_windows
ORDER BY uid, synced_at;
```

Keep, for each `uid`, the row with the greatest `synced_at`, and drop it if `deleted` is 1. Each remaining window has the interval
`[start, end + settle_seconds)`, or `[start, +inf)` where `end` is `NULL`.

| Window (latest row) | start | end | settle | effective interval | clipped to the range | seconds |
|---------------------|-------|-----|--------|--------------------|----------------------|---------|
| w-straddle | 08:30:00 | 09:15:00 | 600 s | [08:30:00, 09:25:00) | [09:00:00, 09:25:00) | 1500 |
| w-nightly (first row open, latest closed) | 10:00:00 | 11:00:00 | 600 s | [10:00:00, 11:10:00) | same | 4200 |
| w-short | 14:00:00 | 14:30:00 | 0 s | [14:00:00, 14:30:00) | same | 1800 |
| w-over-a | 16:00:00 | 16:30:00 | 600 s | [16:00:00, 16:40:00) | same | 2400 |
| w-over-b | 16:20:00 | 17:00:00 | 0 s | [16:20:00, 17:00:00) | same | 2400 |
| w-open | 20:00:00 | open | 600 s | [20:00:00, +inf) | [20:00:00, 22:00:00) | 7200 |
| w-deleted (latest row deleted) | | | | excludes nothing | | |
| w-before, w-after (the day before, the day after) | | | | outside the range | | 0 |

`maintenance_seconds` is the union, not the sum: w-over-a and w-over-b overlap in `[16:20, 16:40)`, so together they cover `[16:00, 17:00)` =
3600 s. Total: 1500 + 4200 + 1800 + 3600 + 7200 = **18300**.

### 2. The raw points, availability

```sql
SELECT TimeUnix, Value, Attributes['krateo.sli.error'] AS error
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls' AND ServiceName = 'snowplow'
  AND TimeUnix >= '2026-12-01 09:00:00' AND TimeUnix < '2026-12-01 22:00:00'
ORDER BY TimeUnix;
```

Mark each row excluded if its `TimeUnix` is inside an effective interval above (start included, `end + settle` not).

| TimeUnix | calls | error | excluded by |
|----------|-------|-------|-------------|
| 09:00:00 | 3 | false | w-straddle (the range start) |
| 09:24:59 | 4 | true | w-straddle |
| 09:25:00 | 5 | false | kept: exactly `end + settle` of w-straddle |
| 09:59:59 | 6 | false | kept |
| 10:00:00 | 7 | true | w-nightly (exactly its start) |
| 11:09:59 | 8 | false | w-nightly |
| 11:10:00 | 9 | true | kept: exactly `end + settle` |
| 12:10:00 | 10 | false | kept: w-deleted excludes nothing |
| 13:00:00 | 11 | true | kept |
| 14:00:00 | 12 | true | w-short (exactly its start) |
| 14:29:59 | 13 | false | w-short |
| 14:30:00 | 14 | true | kept: settle 0, exactly its end |
| 16:10:00 | 15 | false | w-over-a |
| 16:30:00 | 16 | true | w-over-a and w-over-b, once |
| 16:50:00 | 17 | false | w-over-b |
| 17:00:00 | 18 | true | kept: exactly the end of w-over-b |
| 19:59:59 | 19 | false | kept |
| 20:00:00 | 20 | true | w-open (exactly its start) |
| 21:59:59 | 21 | false | w-open |

Arithmetic:

- `total_calls` = the calls of the kept rows = 5 + 6 + 9 + 10 + 11 + 14 + 18 + 19 = **92**;
- `sli_errors` = those of them with `error = true` = 9 + 11 + 14 + 18 = **52**;
- `excluded_calls` = the calls of the excluded rows = 3 + 4 + 7 + 8 + 12 + 13 + 15 + 16 + 17 + 20 + 21 = **136**;
- `availability` = 1 - 52 / 92 = **0.43478...** (with `total_calls = 0` it would be `NULL`);
- `window_seconds` = 46800, `maintenance_seconds` = 18300 (step 1).

(The fixture's availability is low on purpose: it has errors at every boundary so that a boundary moved by one second changes the figure.)

### 3. The raw points, page-ready p95

```sql
SELECT TimeUnix, ExplicitBounds, BucketCounts, Count
FROM otel_metrics_histogram
WHERE MetricName = 'traces.span.metrics.duration' AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.page.ready'
  AND Attributes['krateo.navigation.type'] = 'hard' AND Attributes['krateo.page.incomplete'] != 'true'
  AND TimeUnix >= '2026-12-01 09:00:00' AND TimeUnix < '2026-12-01 22:00:00'
ORDER BY TimeUnix;
```

Drop the rows that fall in an effective interval (their `Count` sums to the **excluded count**: 10 + 50 + 40 + 7 + 12 + 100 = **219** in the
fixture). Group the rest by `ExplicitBounds` (never add histograms of different layouts), add `BucketCounts` element by element, and let
`n` be their total. The fixture's kept rows, by upper bound in ms (the bounds are 25, 50, 100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000,
then an overflow bucket):

| bound | 50 | 250 | 750 | 1000 | 1500 | 2000 | 2500 | 5000 | overflow |
|-------|----|-----|-----|------|------|------|------|------|----------|
| calls | 1 | 5 | 1 | 9 | 3 | 2 | 2 | 1 | 1 |
| running total | 1 | 6 | 7 | 16 | 19 | 21 | 23 | 24 | 25 |

`n` = **25**; the rank is `0.95 * 25 = 23.75`. Walk the running total to the first bucket whose total reaches the rank: **5000** (24 >= 23.75). The p95 is
reported as that bucket's **upper bound**, "at most 5000 ms", and its lower bound is the bound before it, 2500: the p95 lies in (2500, 5000]. Target
`p95 <= 2000`: not met. If the rank falls in the overflow bucket the p95 is above 10000 ms and the upper bound is `inf`; with no row left `n = 0` and
there is no p95.

The same fixture holds a soft navigation and an incomplete page that the query's own filters leave out (they are not in the table above), and a flag
`krateo.page.incomplete = 'false'`, which counts (only `'true'` is left out).

### Checking the statement itself

Run `MAINTENANCE 1` and `MAINTENANCE 2` with `clickhouse-client --param_start='2026-12-01 09:00:00' --param_end='2026-12-01 22:00:00'` over the
fixture (`tests/maintenance-sli-docker.py` builds it) and compare: the figures above are what the test asserts, row by row, against a Python
computation that reads the same rows and never the statements.

## Operating it

- **Is the sync alive?** `SELECT max(synced_at) FROM krateo_maintenance_windows` only moves when something changed. Look at the CronJob
  `krateo-observability-maintenance-sync`: its last Job succeeded, and its log says `in sync`, `synced` or `not served`.
- **A window does not exclude.** Check, in order: the object exists (`kubectl get maintenancewindows`); the latest row of its uid is not deleted
  and has the end you expect (query 1); the points you expect to be excluded lie in `[start, end + settle)`; the sync ran after you changed it.
- **A pass fails** with `the list failed`: the job's ServiceAccount cannot list the kind, or the API is unreachable. Nothing was changed, and the next
  pass retries. With `an object cannot be read exactly`: an object has no uid or start, or an `end` or `settle` that does not parse; fix or delete it.
- **Nothing alerts when the store itself is down**: alerts are evaluated against the store. That needs a check from outside the store and is tracked
  separately.
