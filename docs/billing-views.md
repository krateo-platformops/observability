---
type: Configuration
title: observability — the billing views
description: The three ClickHouse materialized views that copy production usage and health rows from the host OTel metric tables into showback.usage_records and cmp.health_records — sources, exclusions, idempotence, the definer, ingestion safety, no backfill, changing a view.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [billing, showback, clickhouse, materialized-view, usage, health]
timestamp: 2026-12-05T00:00:00Z
---

# Billing views

Production usage and health reach the billing tables from the same OTLP rows everything else reads. Three
ClickHouse materialized views copy them, as they are inserted, from the host `otel_metrics_*` tables into the
tables the CMP reads: `showback.usage_records` (rated by showback's own views) and `cmp.health_records` (the
health views and `analyst`). There is one emission format, OTLP, and no second path into these tables from this
chart. This page is the contract; `tests/billing-views-docker.py` proves it on the pinned ClickHouse
(26.10.3.7) on every change.

## What is created, and when

The schema Job and CronJob of the chart (`templates/clickhouse-schema.yaml`, `files/clickhouse-schema.yaml`; see "The ClickHouse schema" in
[configuration.md](configuration.md)) create these, as the ClickHouse user `chart_ddl`. Until 0.1.98 they were `extraConfig.startup_scripts`, which
ClickHouse runs in one try/catch: the first statement that failed (a `NOT_A_LEADER` from the Replicated `default` database during start-up) skipped
every later one and nothing ran them again, so on that install none of the objects below existed. Each step is now applied on its own, with
retries, and guarded by a `SELECT` on the system tables, so a run against a complete schema issues no DDL.

| # | Object | What |
|---|---|---|
| 1 | database `cmp` | Atomic |
| 2 | database `showback` | Atomic |
| 3 | `showback.usage_records` | `ReplacingMergeTree(ingested_at)`, the DDL of the showback component (`ddl/001_usage_records.sql`, column `blueprint`), byte for byte, including the three trailing columns of showback 0.10.0 (composition-level showback): `composition_id`, `blueprint_version`, `class`. On an existing table the chart adds nothing: showback's own startup migration adds them (`ALTER ADD COLUMN`, granted to `showback_app`) |
| 4 | `cmp.health_records` | `ReplacingMergeTree(checked_at)`, the DDL of cmp-usage-collector (`TableDDL`, column `blueprint`), byte for byte, plus an expiry: rows are deleted `global.otelRetention.healthDays` (400) days after `checked_at` ([configuration](configuration.md)). The collector's own statement has no expiry |
| 5 | view `showback.mv_otel_usage_gauge` | gauge and capacity usage, from `default.otel_metrics_gauge` |
| 6 | view `showback.mv_otel_usage_sum` | delta, monotonic counters, from `default.otel_metrics_sum` |
| 7 | view `cmp.mv_otel_health` | `krateo.service.health.status`, from `default.otel_metrics_gauge` |

(The `llm_usage` database that 0.1.83 added is the last step of the same list.)

The two tables have other owners (the showback component and cmp-usage-collector create them the same way, with
the same `IF NOT EXISTS`). The platform makes them first so a view always has a target; whichever creates a table
first wins and the other is a no-op, which is only safe while the DDL stays identical. Change a table in its
owner's repository and here together.

A view is created when its source table and its target exist and it does not. The Job creates the collector tables itself (or finds the
exporters'), so on a fresh install the views come in the same run; with `global.otelDedup.window` 0 the Job does not create the metric tables, the
view is skipped (not failed), and the CronJob, every 15 minutes by default, creates it once the collectors' exporters have made the table.

## What a view copies

**Usage.** `MetricName` starting `krateo.usage.`; the metric is the rest of the name.

| `usage_records` column | From |
|---|---|
| `org` | `ResourceAttributes['krateo.org']`, else `default` |
| `tenant` | `ResourceAttributes['krateo.tenant']`, stamped by the host gateway |
| `blueprint` | `ResourceAttributes['krateo.blueprint']`, stamped by the host gateway from the sender's namespace (not the sender's `service.name`) |
| `resource_id` | `Attributes['krateo.resource.id']` |
| `metric`, `unit` | `MetricName` without `krateo.usage.`, `MetricUnit` |
| `quantity` | `Value` |
| `window_end` | `TimeUnix` (UTC, millisecond) |
| `window_start` | `window_end` minus `ResourceAttributes['krateo.usage.interval']` seconds |
| `tags` | the `krateo.usage.dim.<d>` datapoint attributes, as `<d>`, plus `sandbox_run_id` on an admitted `sandbox-test` row, keys sorted |
| `source` | `otel` |
| `composition_id`, `blueprint_version`, `class` | not set: the views name their columns, so these read their `''` defaults, and `record_id` is the same hash as before |

The gauge view takes rows whose `krateo.usage.kind` is `gauge` or `capacity`. The sum view takes only delta
(`AggregationTemporality = 1`), monotonic sums whose kind is `counter`. A cumulative sum, a non-monotonic sum, or a
row whose kind disagrees with its instrument is not billed (a registry check and the sandbox verdict report those
as kind mismatches before a service reaches production). Histograms are not billed.

**Health.** `krateo.service.health.status` with `Value = 1` (a value-0 row is not a current state). `component` is
`krateo.health.component`, else `_service`; `status` is `krateo.health.status` as the table's Enum8 (an
unrecognised value is stored as `Unknown`, not lost); `reason` is `krateo.health.reason`; `checked_at` is
`TimeUnix`. Every status a component reports is kept, so read the current one as
`argMax(status, checked_at) ... GROUP BY org, tenant, blueprint, component`.

## What never reaches billing

A row is excluded from the two usage views when ANY of these holds:

- `ResourceAttributes['krateo.sandbox.run_id']` is non-empty and `ResourceAttributes['krateo.tenant']` is not `sandbox-test`: a sandbox
  row of any other tenant is never billed (a row of tenant `sandbox-test` with a run id is admitted, see "Sandbox usage" below);
- `ResourceAttributes['k8s.namespace.name']` matches `bp-sbx-%` and the row has no run id: the second belt, for a sandbox row that lost its
  run id (a row WITH a run id is judged by the first rule alone);
- `ResourceAttributes['krateo.tenant']` is empty: a row with no tenant cannot be attributed.

The health view, `cmp.mv_otel_health`, excludes EVERY sandbox row: any non-empty run id (tenant `sandbox-test` included), any `bp-sbx-%`
namespace, and an empty tenant, so a sandbox run's test components never pollute service health.

The test plants each of these beside a production twin that does land (a negative control per exclusion, so a
broken harness cannot pass), for usage and for health.

Rows excluded for lack of a tenant should not exist (the gateway drops what it cannot attribute). To count them:

```sql
SELECT count() FROM default.otel_metrics_gauge WHERE startsWith(MetricName, 'krateo.usage.') AND ResourceAttributes['krateo.sandbox.run_id'] = '' AND ResourceAttributes['krateo.tenant'] = ''
```

Run it again with `otel_metrics_sum`. Anything above zero is a sender that bypassed the gateway.

## Sandbox usage under tenant `sandbox-test`

The usage views admit a row with a non-empty `krateo.sandbox.run_id` ONLY when `ResourceAttributes['krateo.tenant'] = 'sandbox-test'`. Such a row
lands in `showback.usage_records` like any other, with the run id added to `tags` as the key `sandbox_run_id`. The tags stay sorted by key (the
`sandbox_run_id` key sorts among the `krateo.usage.dim.<d>` ones), and `record_id` is computed as above, over the tags, so the same point from two
runs is two records. A row with a run id and any other tenant stays excluded; the `bp-sbx-%` namespace belt applies to rows without a run id; the
empty-tenant exclusion stays. A datapoint dimension named `sandbox_run_id` (`krateo.usage.dim.sandbox_run_id`) is dropped from the tags, so a
sender cannot forge the tag. Rows without a run id keep their tags and `record_id` exactly as before. Pricing a `sandbox-test` row at zero is
the rating side's job: this chart only lands the row and marks it.

## Idempotence

`record_id` is `hex(sipHash128(org, tenant, blueprint, resource_id, metric, window_end, tags))` for usage and
`hex(sipHash128(org, tenant, blueprint, component, checked_at))` for health, so the same source row inserted twice
(a re-delivery, a collector retry) has the same `record_id`, and `ReplacingMergeTree` collapses the copies at merge
time, keeping the latest insert (`ingested_at`, `checked_at`). A re-delivery with a corrected value therefore
replaces the earlier one. Points that differ in a dimension, resource, blueprint, tenant or time have different ids.
Until a merge runs there can be duplicates: read with `FINAL` or aggregate by `record_id`, as showback does.

## The definer

The views run `DEFINER = billing-mv-definer SQL SECURITY DEFINER`, so the inserting user's rights are not used:
`otel_writer` (for the collectors; the charts' default login is still `otelcollector`) and `gateway-writer` need nothing on `showback` or `cmp`, and cannot write or read those tables
(tested). `billing-mv-definer` has one grants item, one statement, exactly:

```
GRANT SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum,
      INSERT ON showback.usage_records, INSERT ON cmp.health_records
```

No CREATE, ALTER, DROP or TRUNCATE, no SELECT on the targets, nothing on logs, traces, `krateo_audit` or the
histogram table. Its Secret `billing-mv-definer` (username, password, password_sha256_hex) is generated once and
kept, read by `CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256` alone. Nothing logs in as it: ClickHouse uses it only as
`SQL SECURITY DEFINER`, so its `networks` allows localhost only, `::1` and `127.0.0.1` as two `ip` items (an IPv4 client
is matched as `::ffff:127.0.0.1`, which `::1` does not cover; the closed `default` user does the same). A login as it
from another address is refused, with the right password too, and the views still write. The test proves both.

The views are CREATED by a different user, `chart_ddl` (the schema Job's), never by the definer or an inserter. Creating a view with
`DEFINER = billing-mv-definer` needs `SET DEFINER` on that user, and ClickHouse also demands `SELECT` on the source tables and `SELECT` and
`INSERT` on the target of whoever creates the view; `chart_ddl`'s one grants statement holds exactly those plus the CREATE and ALTER privileges
of its steps, and nothing on `krateo_audit`, no DROP or TRUNCATE.

## A failing view does not stop ingestion

A materialized view that fails (its target dropped or renamed, a schema drift, a rejected type) fails the INSERT
into its source table unless the inserting session says otherwise. The 2026-07 incident was inserts stopping, so
**metric** inserts run with `materialized_views_ignore_errors = 1`: the source row is stored, the view's failure is
logged (`system.text_log`), and billing misses that point until the target is back. The setting is scoped to
metric inserts ONLY, because it belongs to the inserting session and covers every view on the table it writes:

- `gateway-writer` (the host OTLP gateway, which writes the three metric tables and nothing else) runs under the
  profile `ingest`, `default` plus the setting.
- `otel_writer` (for the host collectors; the charts' default login is still `otelcollector`) stays on `default`: it also feeds the audit and trace views, and a broken
  audit or trace view MUST fail its insert so the collector retries, never a silent gap in the WORM trail. The
  collectors' **metrics** exporter alone carries the setting, as a dedicated exporter instance `clickhouse/metrics`
  whose `connection_params` is `materialized_views_ignore_errors: "1"` (the exporter adds `connection_params` to the DSN,
  and the ClickHouse client takes an unknown DSN key as a setting of the connection). Every metrics pipeline of
  otel-collector-daemonset (0.1.47) and otel-collector-deployment (0.3.26) writes through it; logs, traces and the
  audit exporter keep the plain exporters. The collectors' render tests hold that the setting is on that exporter only.

The test breaks a metric view's target three ways (dropped, renamed, replaced by an incompatible table) and asserts
that the INSERT succeeds as `gateway-writer` and as `otel_writer` WITH the per-connection setting and the source
row is stored; that the SAME insert as `otel_writer` WITHOUT the setting fails (so audit-type inserts stay strict),
as it does for `default` and with the setting turned off per query; and that the views write again once the target
is back. It also proves the audit side: an INSERT into the source table of an audit view (`default.krateo_audit`, which
`otel_writer` feeds) fails while that view's target is broken, and works again when the target is back.

A failure of a billing view is only logged on the metric path. Alert on view errors in `system.text_log` rather than on
insert failures.

## Pricing rule: billing is priced only from `source = 'adapter'`

The views write rows with `source = 'otel'` beside the existing path's `source = 'adapter'`. Billing is priced only
from rows with `source = 'adapter'`; rows with `source = 'otel'` are showback only (they are shown, never rated), so
nothing is rated twice. That rule belongs to the rating view's owner (showback); this chart provides the views only
and changes no rating.

## No backfill

A materialized view sees only rows inserted after it exists. Nothing is copied from the rows already in
`otel_metrics_*`, and none of it is billed. The views are the cutover mechanism, not a migration tool. The 14-day
shadow window, with its cutover date and the reconciliation against the existing rows, starts at the release that
creates the views. Rows from the existing OpenStack path carry `source = 'adapter'` and the views' rows carry
`source = 'otel'`, so the two can be told apart and reconciled.

## Changing a view later

Edit the view's `body` in `files/clickhouse-schema.yaml` and bump the chart. Each view is created with a `COMMENT` that holds a hash of its
definition (`chart-ddl:<16 hex>`, computed at render time from the body, the target and the definer). The Job that the upgrade renders (its name
carries a hash of the whole schema, so a changed body is a new Job) finds a view whose comment is not that hash and changes it in place:
`ALTER TABLE <view> MODIFY QUERY <body>`, then `ALTER TABLE <view> MODIFY COMMENT '<hash>'`. That works on ClickHouse 26.10.3.7 for these views
with a `TO` table (checked, `tests/billing-views-docker.py`, which first creates the views as an install with the previous definition has them,
with no comment, and runs the applier over them), and nothing is dropped: the view keeps its target and its `DEFINER`, and there is no gap in
which rows are not copied. A view that exists with no comment (an install from before the hash) is changed the same way once. A change of the
target table, the definer or the SQL security of a view is not covered by MODIFY QUERY; that needs a reviewed drop and create. The new
definition applies to rows inserted after the change; nothing is backfilled.

## Tests

`tests/billing-views-docker.py` (workflow `check-billing-views`) renders the chart and starts ClickHouse 26.10.3.7 with the rendered users, then
runs the applier (the Job's script, as `chart_ddl`) against it: the first apply without the metric tables (the views skipped), the views changed in
place over an install that has the previous definition, a steady-state apply that issues no DDL (counted in `system.query_log`), a transient
`NOT_A_LEADER` that is retried and a user without the grants that fails visibly, no backfill, the fields of every kind of row, the exclusions
with their controls (and the `sandbox-test` rows that land with `sandbox_run_id`, with their negative controls: another tenant with a run id,
a `bp-sbx-%` namespace with no run id, a sandbox health row), idempotence after `OPTIMIZE ... FINAL`, health with latest-status semantics,
ingestion with a broken metric target (and the audit side staying strict), `chart_ddl`'s exact grants and refusals, and the definer's exact
grants, its localhost-only networks and its refusals.
