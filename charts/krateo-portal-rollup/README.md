# krateo-portal-rollup

Per-minute ClickHouse rollups for the portal's observability page, fed on insert by materialized
views. The page's four heaviest stages re-read and re-parse a day or a week of `otel_logs`,
`otel_metrics_gauge` or `otel_metrics_histogram` on every call (about 1.3 GB, twice, for the error
digest); with the rollups a call reads the minutes it needs. The statements that read the rollups,
and the proof they return what the originals return, are in
[docs/portal-rollups.md](../../docs/portal-rollups.md). **This chart changes no RESTAction.**

## What it deploys

| object | purpose |
|---|---|
| `…-scripts` ConfigMap | the DDL, one view and one backfill per rollup, and the apply logic |
| `…-apply` CronJob | every `apply.schedule`: creates what is missing, applies a changed TTL, runs the one-time backfill |

Tables (all in `clickhouse.database`, TTL `rollup.ttlDays` = 8 days), each with a view `<table>_mv`:

| table | engine | fed by | rows |
|---|---|---|---|
| `krateo_portal_error_1m` | AggregatingMergeTree | error lines of `otel_logs` | per minute, service, message cut to 160 chars |
| `krateo_portal_usage_1m` | AggregatingMergeTree | `otel_metrics_gauge`, the two pod metrics | per minute, metric, namespace, pod |
| `krateo_portal_hist_1m` | AggregatingMergeTree | `otel_metrics_histogram`, the four reconcile phases | per minute and series: min and max of Sum and Count |
| `krateo_portal_log_stream` | MergeTree, ORDER BY (TimestampTime, Timestamp) | error and non-snowplow warn lines | raw rows, only the columns the stage selects, and the digest's grouping message |
| `krateo_portal_log_services` | AggregatingMergeTree | every `otel_logs` row | one row per service |

and `krateo_portal_rollup_state`, which holds each rollup's cutover and whether its backfill ran.

There is **no Helm hook**: the CronJob owns the schema, as in `krateo-audit-worm` and
`krateo-slo-rollup`, so the objects appear on the first run after install.

## Why insert-triggered views, not refreshable ones

`krateo-slo-rollup` uses a refreshable view because its question is a daily total that tolerates
an hour of lag and the view must not be able to fail the exporter's insert. Here the portal asks for
a rolling window ending now, so a refresh would always be late, and recomputing a day to refresh a
minute is what the stages already do. The views are the same kind as `krateo-audit-worm`'s mirror:
they run in the insert, they cost the collector's insert a JSON parse per log row for the two
log views, and a view that fails fails that insert (a login with `materialized_views_ignore_errors`
is told OK and the rollup misses the rows). The views are `DEFINER = CURRENT_USER SQL SECURITY DEFINER`:
they run with `portal_rollup`'s rights, so the rows of every login count, also of one that may only
INSERT, and no writer needs a new grant.

**Do not remove the user `portal_rollup` while the views exist** (krateo-observability below 0.1.78):
inserts into the sources then fail. Drop the five views first, then the tables.

A block that a collector sends a second time is counted once: the tables that count rows have the same
`non_replicated_deduplication_window` as their source.

## Upgrade from 0.1.6 or older

Views and tables of those versions have another definition, their figures are not those of 0.1.7, and the
apply Job may not drop anything. It fails and prints, per rollup, the two statements for an administrator (the view first, then the table).
The next runs create both again and backfill them. Until `backfilled` is logged, the page has to read
the sources.

## Backfill

An insert-triggered view sees only rows inserted after it exists, so the last `backfill.days`
days (8: the sources keep 7 and drop whole day partitions) of the sources are copied once. The seam is cut by **event time**:

1. The first run that finds a view missing picks a cutover (the next minute boundary at least
   `backfill.cutoverAheadSeconds` ahead), records it in `krateo_portal_rollup_state`, and creates the
   view so that it takes only rows whose event time is at or after it. Every such row is inserted
   after the view exists.
2. A later run, `backfill.lagSeconds` after the cutover, deletes the table's rows before the
   cutover (none, unless an earlier attempt died halfway), copies the sources' rows before it, and
   marks the state. Rows before the cutover are the backfill's alone, rows from it on the view's
   alone, so nothing is counted twice and none is missed, however late a row is inserted.

A view that was dropped is created again with a new cutover and backfilled again. Until the
backfill has run a rollup is missing the minutes between its cutover and the backfill: the Job log
says `backfilled` per table.

## Credentials

The Job runs as krateo-observability's `portal_rollup` user (krateo-observability >= 0.1.78); its
Secret `clickhouse-portal-rollup-credentials` must exist before the first run. Install this chart in
the same namespace. Its grants, per table and in one statement, are in
`charts/krateo-observability/values.yaml`; they include `ALTER DELETE` on its own tables and nothing
on `krateo_audit` or any other table.

## Tests

`helm unittest charts/krateo-portal-rollup` (the DDL and the apply script as rendered), and
`tests/portal-rollups-docker.py` (the whole thing against a real ClickHouse; workflow
`check-portal-rollups`).

## ClickHouse over TLS

`clickhouse.tls` (default `enabled: false`; the render is then exactly what it was without it). When enabled, the jobs of this chart connect to `clickhouse.tls.port` (9440) instead of `clickhouse.port`,
with `secure` on and the CA from the ConfigMap `clickhouse.tls.caConfigMap.name` (key `ca.crt`, in the release's namespace) mounted at `clickhouse.tls.mountPath`. The chart renders a client config
(`/etc/clickhouse-client/config.xml`) that is secure, `verificationMode: strict` and trusts no other CA; the scripts are not changed, they already pass `--port "$CH_PORT"`. The server's certificate must come from that CA; its name is not checked by clickhouse-client (measured, also with strict), so any server of that CA is accepted.
An enabled switch with no CA name is refused at render. The server must listen on the encrypted port first (the platform chart's ClickHouse settings.tls).
