# krateo-slo-rollup

A daily rollup of the SLI span metrics, so the 30-day SLO statements (availability, error budget,
latency) can be read: see [Reading it](#reading-it).

Every `otel_*` table keeps 7 days, so nothing in ClickHouse can answer a 30-day question. This
chart keeps one small table, `krateo_slo_daily`, with per-day totals of
`traces.span.metrics.calls` and `traces.span.metrics.duration` (from
`otel-collector-daemonset` ≥ 0.1.15; see [SLO](../../docs/SLO.md)) and a retention of its own.

It adds **no new ingest path** and **nothing to the insert path** of the source tables.

## What it deploys

| object | purpose |
|---|---|
| `…-scripts` ConfigMap | the DDL and the apply logic |
| `…-apply` CronJob | every `apply.schedule`: creates the table and the view if missing, migrates an older table in place and replaces a view that is not the wanted one (0.1.9), applies a changed TTL, and fails if the view has stopped refreshing |

There is **no Helm hook**, as in `krateo-audit-worm`: the CronJob owns the schema, so the objects
appear on the first run after install. Until the collector has created `otel_metrics_sum` and
`otel_metrics_histogram` the Job fails with a clear message and the next run retries. Source
tables with no rows are fine: the refresh succeeds and writes nothing, so the chart is safe to
install before any span metric exists.

## Credentials

The Job runs as **krateo-observability's `slo_rollup` ClickHouse user**, which exists for this
chart, by default: `clickhouse.credentialsSecret.name` is `clickhouse-slo-rollup-credentials`, of
which only `username` and `password` are read (`password_sha256_hex` is the server's).
krateo-observability (≥ 0.1.42) ships the user and creates the Secret with it, in its release
namespace; **the Secret must exist before the first CronJob run**, or the Job's pod cannot start.
Install this chart in the same namespace.

Its grants are the least the chart needs, and nothing on `system.*`:

```
GRANT SELECT, INSERT, ALTER ADD COLUMN, ALTER ORDER BY, ALTER TTL, CREATE TABLE ON default.krateo_slo_daily TO slo_rollup
GRANT CREATE VIEW, DROP VIEW ON default.krateo_slo_daily_mv TO slo_rollup
GRANT SELECT ON default.krateo_maintenance_windows TO slo_rollup
GRANT SELECT ON default.otel_metrics_histogram TO slo_rollup
GRANT SELECT ON default.otel_metrics_sum TO slo_rollup
```

(`ALTER ADD COLUMN` and `ALTER ORDER BY` are the one in-place migration of a 0.1.8 table, `DROP VIEW` the replacement of
its view, and the window table is what the view reads for the planned-maintenance split: see
[Planned maintenance](#planned-maintenance-019). Needs krateo-observability >= 0.1.110; with the earlier grants the
migration is refused, the Job fails with the statement an operator can run, and the old table and view keep working.)

The view is created by `slo_rollup` and refreshes as its definer, so the refresh runs with those
grants too. Up to 0.1.1 the default was the collector's writer, `otel-clickhouse-credentials`: an
identity that can insert into and create any table in `default`, which a rollup that only reads two
of them has no business holding. Pointing `clickhouse.credentialsSecret` at another Secret still
works; that user needs at least the grants above.

## What the table holds

| column | meaning |
|---|---|
| `day` | UTC day of the row's `TimeUnix` (the end of its interval) |
| `service` | `ServiceName` |
| `span_name` | `Attributes['span.name']`; empty only on the connector's overflow row |
| `route` | `Attributes['http.route']`; empty when the span has none |
| `sli_error` | `Attributes['krateo.sli.error'] = 'true'`: 5xx or no response, never a 4xx |
| `bounds` | `ExplicitBounds`; empty on a call-count row |
| `calls` | that day's sum of `Value`; 0 on a histogram row |
| `bucket_counts` | that day's `BucketCounts`, summed element by element; empty on a call-count row |
| `computed_at` | when the refresh wrote this row |
| `in_maintenance` | (0.1.9) `Bool`, last in the sorting key: the point's time was inside a declared maintenance window when the day was computed. Rows written before 0.1.9 read `false` |

Every key has BOTH values of `in_maintenance`: the one that holds the day's points and a zero row for the other (a histogram's
zeros have the same length). That is what makes a changed window reach the table: ReplacingMergeTree keeps the newest row of each
full key, so a refresh that moves a key's calls from one value to the other also replaces the row it left behind, and the day's
total (the sum of both values) is the same for every statement that reads the table, maintenance-aware or not.

The error count is `sum(calls)` over `sli_error` rows, not a column of its own: the flag is in the
key so that latency can also be read per outcome.

A key has two rows because the two metrics live in two tables: one for the count, one for the
histogram. `bounds` is in the key so that buckets are only ever summed on identical bounds: if the
bucket layout changes, the old and new layouts stay in separate rows.

Rows are DELTA (`AggregationTemporality = 1`): each is the count for its own interval, so a day is
their plain sum. Anything else in the tables is filtered out, including a cumulative row, which is
a running total and would inflate the sum. Should the connector ever move off DELTA the rollup
stops growing rather than going wrong, and the apply Job reports it as stale once no delta row is
left in the recompute window.

## Why a refreshable view, not an insert-triggered one

An ordinary materialized view runs inside the writer's `INSERT`. Measured on ClickHouse 26.8:

| when the view fails, or its target is gone | result |
|---|---|
| view's query throws, default settings | the writer's `INSERT` **fails**; the rows are already in the source, so the exporter's retry duplicates the whole batch |
| target table dropped, default settings | the writer's `INSERT` **fails** and the rows are **lost** |
| `materialized_views_ignore_errors = 1` in the view's own `SETTINGS` | **ignored**: the `INSERT` still fails |
| `materialized_views_ignore_errors = 1` in the writer's session | the `INSERT` succeeds, the view's rows are dropped |

So that setting only works in the writer's session, which this chart does not own:
`otel_metrics_sum` is written by both collectors for every metric on the platform, and the setting
would have to go on both exporters and be released before this chart, which could not check it. A
user-level setting is no better: `krateo_audit_worm_mv` is written by the same user and must fail
loudly. And what it buys is a rollup that goes silently wrong.

A **refreshable** materialized view runs on ClickHouse's own scheduler, as a separate query. No
insert waits for it, so a failure cannot reach the exporter: with the rollup table dropped, inserts
into the source tables carry on, and the next apply and refresh restore it. Each refresh recomputes
the last `rollup.recomputeDays` whole days from the sources. That also means:

- **Install backfills.** The first refresh picks up what the sources hold, up to 6 days.
- **It heals.** The refresh can stop for up to 5 days, and it recovers whole days when it restarts.
- **It lags.** The current day is up to `rollup.refreshEvery` behind. The 30-day statements read
  whole days before `end`'s day, so with `end` = now they do not read the current day.
- **It costs one small query per refresh**, on the sources' primary key and daily partitions.

Exporter retries that duplicate rows in the sources are counted, in the raw tables and here alike.

## Why ReplacingMergeTree

Each refresh writes a day's **total**, not an increment, so the engine must keep the newest row
rather than add them: a SummingMergeTree or AggregatingMergeTree would count every refresh again.
`computed_at` is the version. It also keeps the buckets a plain `Array(UInt64)`, which neither
engine would sum without a Nested `…Map` column or `AggregateFunction` states.

The price is that **every read needs `FINAL`**, because the old rows live until a merge. A day that
disappears from the sources writes no rows, so a dropped source partition cannot wipe it here.

## Reading it

Read the table with the 30-day statements of
[`ops/slo-alert/sli-span-metrics.sql`](../../ops/slo-alert/sli-span-metrics.sql), the single source
of the SLI definitions, and with nothing else: **30d-1** availability and error budget per SLI class
(`snowplow` = API, `krateo-frontend` = UI), **30d-2** API p50 / p95, **30d-3** UI p50 / p95 per
interaction (and, 0.1.9, **MAINTENANCE 6**, the maintenance-aware twin of 30d-1). The first three are the file's last three SLI statements and take the same `start` / `end` query
parameters as the span-metric ones (`clickhouse-client --param_start=… --param_end=…`). A figure
that needs a different query changes that file, not a copy of it. The rules they apply:

- **Whole UTC days, read with `FINAL`.** The window is `day >= toDate({start}, 'UTC') AND day <
  toDate({end}, 'UTC')`. Midnight bounds are exact; otherwise `start`'s day is in whole and `end`'s
  day out whole, so `start` = now − 30 days, `end` = now reads the 30 complete days before today.
  `FINAL` keeps only the newest `computed_at` of a day that was refreshed more than once.
- **A percentile is a bucket interval, never interpolated.** It is the bucket holding rank `q·n` in
  the running total of the summed `bucket_counts`, reported as `(lower, upper]` ms. Buckets are
  upper-inclusive (`le`): a rank equal to the running total at a bound is in the bucket ending at
  that bound. A rank in the overflow bucket (past the last bound, 10 s) reports upper `inf`. The
  histogram cannot say where in the bucket the percentile lies, so the statements do not guess.
- **Never sum histograms with different `bounds`.** The statements group by `bounds`: a window
  that spans a bucket-layout change (otel-collector-daemonset 0.1.26 added 2000 ms on 2026-11-11)
  returns one row per layout, and the window has **no** percentile; a reader reports none rather
  than pick a row.

Counts are of the spans the services export, and nothing in the rollup scales them. On 2026-11-10
snowplow exported every SERVER span: the performance test's Load A step 4's span-metric calls
(158,332) equalled the load generator's request count
([`ops/perf/2026-11-10/results.tsv`](../../ops/perf/2026-11-10/results.tsv)). If snowplow's
SERVER spans are ever sampled, `calls` becomes a sample and every ratio and percentile here an
estimate.

A breakdown the statements do not give, such as per route, is a diagnostic, not an SLO figure. Read
it by the same rules: add the column to the `GROUP BY` next to `bounds`, keep `FINAL` and whole
days, and report bucket intervals.

## Planned maintenance (0.1.9)

A downtime declared as a `MaintenanceWindow` is left out of the portal's figures by one rule, in every statement of
[`docs/maintenance-windows.md`](../../docs/maintenance-windows.md): a data point with time `t` is excluded iff some window
that is not deleted has `start <= t < end + settle` (an open window: `t >= start`). The refreshable view applies that rule
to each point's `TimeUnix` and writes the day's calls and bucket counts split by `in_maintenance`; **MAINTENANCE 6** of the
SLI file (the twin of 30d-1) sums the rows that are not flagged and reports `window_seconds`, `maintenance_seconds` and
`maintenance_not_applied_seconds`.

**The limit: `rollup.recomputeDays` (6).** The view recomputes only the last `rollup.recomputeDays` whole UTC days
(today included), because the sources keep 7 days and a day partly expired there would overwrite its complete total here.
A day older than that is never written again, so a window declared, moved or deleted AFTER a day was last computed cannot
change that day: the figure keeps the maintenance the day was computed with. Within the last 6 days the next refresh
(`rollup.refreshEvery`, an hour) brings every day up to date, a deleted window included.

**`maintenance_not_applied_seconds`** is how much of that the figure could not yet leave out. For each UTC day that has a
rollup row, the day's `computed_at` is the newest of its rows; a window is APPLIED on the day when that is not earlier than the
window's latest state (`synced_at` in `krateo_maintenance_windows`) and NOT applied when it is earlier. The column is the length
of the union of the windows' intervals cut to the range and to each day, over those days, minus the same union over the days on
which the window is applied (time covered by one applied window is applied). It is `0` whenever every window reached the days it
covers, which is the normal case, and above `0` for a window that reaches back further than the last 6 days, or that was
synced after the day's last refresh. A reader shows a note only when it is above `0`. Not counted: a day with no row at all
(it holds nothing to leave out), and a window deleted or shortened after a day was computed (the day keeps the older exclusion
until it is recomputed or expires).

**The window table is a value.** `maintenanceTable` (default `default.krateo_maintenance_windows`, the table
krateo-observability's sync fills) is the table the view reads. Empty turns the split off: every row is written with
`in_maintenance = false` and the maintenance-aware statement then returns what 30d-1 returns. If it is set and the table does not
exist (the sync is disabled, or this user cannot see it), the apply Job logs a `WARN`, creates and keeps the plain view and exits
0, so the refresh never fails on a missing table; the run after the table appears replaces the view by the maintenance one.

**Upgrading an existing install.** The first run of 0.1.9 against a 0.1.8 table sends ONE statement,
`ALTER TABLE krateo_slo_daily ADD COLUMN in_maintenance Bool, MODIFY ORDER BY (day, service, span_name, route, sli_error, bounds, in_maintenance)`
(ClickHouse allows a sorting-key change only for a column added in the same ALTER, and refuses an explicit `DEFAULT` there; the
type's default is `false`, so every existing row reads `false`). Nothing is dropped and no row is rewritten. It then drops and
re-creates the VIEW (the only thing it drops) with the new definition; the next refresh writes the recent days with both
values. A second run sends nothing. If the user lacks `ALTER ADD COLUMN` or `ALTER ORDER BY` the Job fails and names the
statement, and the old table and view keep refreshing.

## Retention

`rollup.ttlDays` (default 40: a 30-day window plus a margin) goes into the `CREATE TABLE`, so it
applies when the table is created. A row expires once `day + ttlDays` has passed, so a value below 31
can delete the first day of a 30-day window before it is read, and the schema refuses it (minimum 31
since 0.1.3; it was 29, from the chart's original 28-day window). `CREATE … IF NOT EXISTS` leaves an existing table alone, so the
apply step compares the live TTL with the value and runs `ALTER TABLE … MODIFY TTL` when they
differ, and does nothing when they match.

The `slo_rollup` user has `ALTER TTL` on the rollup table, so a changed value applies on the next
run. A user without that grant (the collector's `otelcollector` has none:
[disk-full runbook](../../docs/clickhouse-disk-full.md)) makes the Job **fail**, with the exact
statement in its log, until someone with `ALTER TTL` on the table runs it or the grant is added. The
table keeps its old TTL in the meantime.

`rollup.refreshEvery`, `rollup.recomputeDays` and any change to the view's query apply at view
creation only. Changing them means dropping the view (not the table); the next apply recreates it.
(0.1.9 replaces the view itself when it is not the wanted shape: a 0.1.8 view, the other of the
two shapes, or a view of another window table; any other change still needs a manual DROP VIEW.
A run creates only an object that `system.tables` lacks and sends no DDL
otherwise, so the operator's replicated `default` database gets no Keeper DDL log entry from the
15-minute run.) `rollup.recomputeDays` must stay below the sources' retention: a day that
is partly expired there would replace its complete total here.

## Detecting a stopped view

A failing refresh is not visible to `slo_rollup` (`system.view_refreshes` needs its own grant,
and refresh errors stay there). So the apply Job fails with `stale:` when a source row older than
`apply.staleAfterSeconds` was written after the newest `computed_at`. A quiet cluster has no such
row, so it does not false-alarm.

## Removing it

`helm uninstall` removes the CronJob and leaves the table and the view, which keeps refreshing
into the table. To remove them: `DROP VIEW krateo_slo_daily_mv`, then `DROP TABLE
krateo_slo_daily`, with an ops principal (`slo_rollup` cannot drop).

## Proof

`tests/e2e-kind.sh` (manual; refuses anything but a `kind-*` context) runs the chart's real Job on
kind, as `slo_rollup` with exactly the grants above (checked with `SHOW GRANTS`), against the
exporter's real table DDL; the fixture is inserted by a second user with the collector's grants. See
the script's header for the steps. It covers the CronJob reading `slo_rollup`'s Secret and not the
collector's; missing and empty sources; known rows read with the 30-day statements of
`ops/slo-alert/sli-span-metrics.sql` (cut from the file as committed, as
`tests/sli-span-metrics-docker.py` does), against hand-computed availability, error budget and
p50 / p95 bucket intervals, over midnight, mid-day and now − 30 days windows, with two bucket
layouts kept to one row each; re-running as a no-op; install over existing rows; a dropped rollup
table with the writer's insert still succeeding; a stopped view; a TTL change with the shipped
grants and with `ALTER TTL` revoked; and four mutations of the SQL, each of which must fail; and (0.1.9) a table of the 0.1.8 schema with rows in it migrated in place
(no row lost, the key extended), the migration run twice (a no-op), the window table absent, appearing and dropped (the view falls back and
back). `tests/apply-docker.py` holds the same against a plain ClickHouse in docker, and the maintenance-aware statements of the SLI file are held by
`tests/maintenance-sli-docker.py` against an independent computation. `tests/rollup_test.yaml` is the `helm unittest` suite.

## Limits

- **Needs ClickHouse ≥ 24.10**, where refreshable views stopped being experimental. The platform
  runs 26.10.3.7 (krateo-observability's pin), which the kind proof runs too; the Job's client image
  is 26.8.
- **Coverage starts at install**, less the backfill. A reader must check the first `day` before
  calling a window complete. Days older than the backfill stay absent.
- **The overflow row is kept**, with `span_name` and `route` empty and `sli_error` false: if the
  connector's cardinality cap is hit, those calls count as successes of no route.
- **Route cardinality is the connector's**: one row per day per surviving combination. Page-level
  RUM routes are client-supplied, so the cap in the collector is what bounds them.

## ClickHouse over TLS

`clickhouse.tls` (default `enabled: false`; the render is then exactly what it was without it). When enabled, the jobs of this chart connect to `clickhouse.tls.port` (9440) instead of `clickhouse.port`,
with `secure` on and the CA from the ConfigMap `clickhouse.tls.caConfigMap.name` (key `ca.crt`, in the release's namespace) mounted at `clickhouse.tls.mountPath`. The chart renders a client config
(`/etc/clickhouse-client/config.xml`) that is secure, `verificationMode: strict` and trusts no other CA; the scripts are not changed, they already pass `--port "$CH_PORT"`. The server's certificate must come from that CA; its name is not checked by clickhouse-client (measured, also with strict), so any server of that CA is accepted.
An enabled switch with no CA name is refused at render. The server must listen on the encrypted port first (the platform chart's ClickHouse settings.tls).
