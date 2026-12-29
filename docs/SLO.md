---
type: Runbook
title: observability — platform SLIs / SLOs
description: The service-level indicators the observability stack exposes (availability, latency, error-rate), the span metrics performance alerts are built from (exact metric names and attribute keys), the objectives tracked against them, and where the ClickHouse/HyperDX queries, dashboards and breach alerts live (ops/slo-alert/).
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [slo, sli, observability, alerting, hyperdx, clickhouse]
timestamp: 2026-08-13T00:00:00Z
---

# Platform SLIs / SLOs

Reference for the service-level indicators exposed by the observability stack
and the objectives tracked against them. The queries, dashboard layout and
breach alerts live in [`ops/slo-alert/`](../ops/slo-alert/).

## SLIs

All three SLIs are computed from telemetry already collected by the stack —
no additional instrumentation is required for services that emit OTLP traces
and structured logs. Each has **one** definition, in one file; every reader (the `cmp-slo-*`
alerts, the portal's SLOs tab, the HyperDX dashboard, the performance rows below) uses it, and a
reader that needs a different number changes that file rather than keeping its own copy.

| SLI | Definition | Source | Query |
|-----|------------|--------|-------|
| **Availability** | `1 - sli_errors / calls` per SLI class (`snowplow` = API, `krateo-frontend` = UI), an error being `krateo.sli.error = 'true'` (5xx or no response, never 4xx); for the UI, also the `krateo.widget.fetch` failure share | [span metrics](#span-metrics-the-inputs-for-performance-alerts): `traces.span.metrics.calls` (`otel_metrics_sum`) | [`ops/slo-alert/sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) |
| **Latency** | p50 / p95 bucket: API over all snowplow SERVER spans in scope, UI per interaction (`krateo.page.load`, `krateo.composition.open`, `krateo.form.submit`, `krateo.page.publish`) | span metrics: `traces.span.metrics.duration` (`otel_metrics_histogram`) | [`ops/slo-alert/sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) |
| **Error-rate** | `ERROR`/`FATAL` structured log lines per namespace | `otel_logs` | [`ops/slo-alert/sli-queries.sql`](../ops/slo-alert/sli-queries.sql), SLI 3 |

**Planned maintenance.** A declared downtime can be left out of availability, page-ready p95 and error rate: the statements `MAINTENANCE 1` to
`3` at the end of the SLI file, the dashboard's maintenance tiles, and the manual recompute are in [maintenance-windows.md](maintenance-windows.md).
Their twins for the portal (`MAINTENANCE 4` to `6`: availability, the burn rate and the 30-day availability over `krateo_slo_daily`) are described there too; the
30-day one can leave out only what the rollup recomputed (its last 6 days) and reports the rest as `maintenance_not_applied_seconds`.

Availability and latency are **not** computed from `otel_traces` scans: those were a second
definition (errors by `StatusCode` rather than `krateo.sli.error`, over a different span set from
the one the alerts read) and are gone.

`sli-span-metrics.sql` takes its window as ClickHouse query parameters, `[start, end)`:
`clickhouse-client --param_start='…' --param_end='…' --queries-file ops/slo-alert/sli-span-metrics.sql`.

- **Percentile rule.** A percentile is the bucket that holds rank `q × n`, reported as the
  interval `(lower, upper]` in ms. Buckets are upper-inclusive (`le`): a rank equal to the
  cumulative count at bound *b* is in the bucket that ends at *b*, not the next one (95 of 100
  spans at ≤ 250 ms is a p95 of (100, 250], not (250, 500]). A rank in the first bucket reports
  lower 0; a rank in the overflow bucket reports upper `inf`. No interpolation: the result says
  exactly what the histogram can say and nothing more.
- **Layout rule.** Never sum histograms with different `ExplicitBounds`. The layout changed on
  2026-11-11 (otel-collector-daemonset 0.1.26 added the 2000 ms bound). Every percentile query
  groups by bounds, so a window that spans a layout change returns one row per layout, and the
  reader then reports **no** percentile for that window rather than pick one.
- **Window rule.** Delta points are stamped with the flush time (`TimeUnix`), so a window must
  reach past the first collector flush after the period it measures; `end` is exclusive, so a
  window ending exactly on that flush's `TimeUnix` leaves it out.

[`tests/sli-span-metrics-docker.py`](../tests/sli-span-metrics-docker.py) runs every statement in
a throwaway ClickHouse against fixture rows for each rule above, and against the committed rows of the
2026-11-10 performance test, which it reproduces (e.g. `krateo.form.submit` p95 (100, 250]).

## Span metrics (the inputs for performance alerts)

Performance (SLO) alerts are built from metrics, not from scans of `otel_traces`: the node-local
collector (`charts/otel-collector-daemonset` ≥ 0.1.15) runs the `span_metrics` connector over a
fixed set of spans and writes a call counter and a duration histogram to ClickHouse next to every
other metric. An alert-provider `Metric` CR references them by the names below. The pipeline itself
is described in [configuration](./configuration.md#chartsotel-collector-daemonset--node-level-collector).

**Spans in scope, and nothing else:**

| ServiceName | Which spans | SLI |
|-------------|-------------|-----|
| `snowplow` | SpanKind `SERVER` | API |
| `krateo-frontend` | instrumentation ScopeName `snowplow/rum-ingest` | UI (`krateo.page.load`, `krateo.page.ready`, `krateo.composition.open`, `krateo.form.submit`, `krateo.page.publish`, `krateo.widget.fetch`) |

Spans whose `http.route` is `/refreshes` (the SSE stream) or `/telemetry/v1/traces` (the RUM
ingest itself) are **dropped** before the connector (the CMP team's performance SLOs). They are excluded here rather than
in the `Metric` CR because alert-provider labels match `Attributes` by exact value only, so a CR
cannot say "route is not x". They are still in `otel_traces`.

**Abandoned interactions are excluded, not counted as errors** (the CMP team's span contract for the performance SLOs;
otel-collector-daemonset ≥ 0.1.16). A span with `krateo.interaction.abandoned` equal to the
**bool** `true` is dropped before the connector and stays in `otel_traces`. The CMP team's
abandoned-flag self-check watches the abandoned share against its 7-day baseline, so a frontend
bug that marks real slowness as abandoned cannot silently improve p95. The flag comes from
snowplow's rum-ingest, which forwards it only as a bool `true` and only on
`krateo.composition.open`, `krateo.form.submit` and `krateo.page.publish` (snowplow #1061, Fixes
#1060, expected in 1.12.65); it drops `false`, strings, numbers and arrays. Until that release
no span carries the key and the rule matches nothing. A string `"true"` does **not** match the
rule: the span is counted (snowplow never forwards one).

**A stopped request loop is excluded, not counted as an error** (otel-collector-daemonset ≥ 0.1.60). When the portal stops a
widget's request loop it reports one span, `krateo.widget.read.loop` (service `krateo-frontend`, status `ERROR`, no HTTP status).
A guard that did its job is not a failed call, so a span of exactly that name is dropped before the connector: it makes no point
in `traces.span.metrics.calls` or `traces.span.metrics.duration`, and it stays in `otel_traces`, where the alert
`sre-widget-request-loop` reads it. Any other `ERROR` span without an HTTP status is still counted.

**A report of a dropped live list isn't counted as a failed call** (otel-collector-daemonset 0.1.71). The portal reports a dropped live list as one span,
`krateo.live.list.dropped` (service `krateo-frontend`, always status `ERROR`). A span of exactly that name is dropped before the
connector as well: it makes no point in `traces.span.metrics.calls` or `traces.span.metrics.duration`, and it stays in
`otel_traces`. No default alert counts it.

**Metrics, exactly as they land:**

| MetricName | Table | Type | Unit (`MetricUnit`) |
|------------|-------|------|---------------------|
| `traces.span.metrics.calls` | `otel_metrics_sum` | monotonic sum, `Value` = spans | empty |
| `traces.span.metrics.duration` | `otel_metrics_histogram` | explicit-bucket histogram over span duration | `ms` |

- **`ServiceName`** column: `snowplow` or `krateo-frontend`.
- **`ResourceAttributes`**: `{'service.name': …}` and nothing else. The pipeline drops every other
  resource attribute (pod name, SDK details, browser user agent) so restarts and pods do not
  multiply rows.
- **`Attributes`** (all values are strings, ClickHouse `Map(LowCardinality(String), String)`):

  | Key | Values | Present on |
  |-----|--------|------------|
  | `service.name` | `snowplow`, `krateo-frontend` | every row but the overflow row |
  | `span.name` | e.g. `GET /call`, `krateo.page.load` | every row but the overflow row |
  | `status.code` | `STATUS_CODE_UNSET`, `STATUS_CODE_OK`, `STATUS_CODE_ERROR` | every row but the overflow row |
  | `krateo.sli.error` | `true`, `false` | every row but the overflow row |
  | `http.route` | a route template, e.g. `/call` (snowplow's own; on RUM spans, a snowplow route or the portal's) | spans that carry it |
  | `http.response.status_code` | the raw code, e.g. `200`, `404`, `500` | spans that carry it |
  | `krateo.navigation.type` | `hard` (a document load), `in-app` (a route change) | `krateo.page.ready` spans (otel-collector-daemonset ≥ 0.1.53) |
  | `krateo.page.incomplete` | `true` | only a `krateo.page.ready` whose 12000 ms timeout fired; a complete page has no such key |
  | `otel.metric.overflow` | `true` | only the overflow row, if the cardinality cap is ever hit; it carries no other key |

  A key the span did not carry is **absent** from the map, not empty-valued: ClickHouse returns `''`
  for `Attributes['http.route']` either way, so filter with `mapContains` when the difference
  matters. `span.kind` and `collector.instance.id`, which the connector adds by default, are
  turned off (see configuration).
- **`ScopeName`**: `spanmetricsconnector`.
- **`krateo.sli.error` is the SLI's error flag; 4xx is not an error.** It is set before the
  connector:
  - `true` when `http.response.status_code >= 500`;
  - `true` when the span has **no** `http.response.status_code` and its status is `ERROR` (no
    response at all: abort, network failure, CORS);
  - `false` otherwise, 4xx included.

  Use it, not `status.code`, for availability: the browser's fetch instrumentation sets status
  `ERROR` at `>= 400`, so `status.code` would count a RUM 404 as an error. Only
  `http.response.status_code` is read; every source in scope emits that key (as an int), and none
  emits the old `http.status_code`. `http.response.status_code` keeps the raw code.
- **`krateo.page.ready`** (otel-collector-daemonset ≥ 0.1.53) is one browser span per navigation, a
  hard load or an in-app route change, ending when every widget of the route has resolved. Its
  `http.route` is the router's template, never a concrete URL. It has no `http.response.status_code`
  and its status stays `UNSET`, so `krateo.sli.error` is `false`. A page still unresolved after 12000
  ms is kept and counted with `krateo.page.incomplete` = `true`: its duration lands in the overflow
  bucket (`> 10000`), so it can only push the percentile up. The browser sends the flag as a boolean
  and only when true; the connector keeps it a bool on the OTLP row and `otel_metrics_*.Attributes['krateo.page.incomplete']` is exactly the string `true` (measured on ClickHouse 26.10 through the chart's own exporter), and a complete page has no key
  at all (no default value is configured, so test with `mapContains`, not `= 'false'`). Page-ready
  counts of widgets (`krateo.page.widgets`, `krateo.page.widgets_errored`) stay on the trace and are
  not dimensions. An abandoned `krateo.page.ready` is excluded like any other abandoned span.
  `krateo.page.load` is still emitted for a hard load, so **compute the page-ready objective from
  `krateo.page.ready` alone**: adding the two counts every hard load twice.
  What the two counts mean, as the frontend defines them: `krateo.page.widgets` is the number of widget reads
  active ON SCREEN when the span ends, the application's own chrome (header, navigation) included, not only the
  widgets of the routed page, because the frontend has no page-scoped registry of widgets;
  `krateo.page.widgets_errored` is how many of those are in the error state, never more than the first. Both are
  integers, always sent together, on every way the span can end, abandoned spans included. So they describe the
  screen, and comparing them between two routes compares the routes plus the same chrome.
- **Temporality: DELTA** (`AggregationTemporality = 1`). Each row is the count for its own
  interval (`StartTimeUnix` → `TimeUnix`, flushed every 60 s); an interval with no spans writes no
  row. A window's total is a plain `sum` over rows, across nodes and collector restarts, with no
  per-series reset handling: `sum(Value)` for calls, `sumForEach(BucketCounts)` and `sum(Count)`
  for the histogram. HyperDX 2.35.0, which evaluates the alert-provider's tiles, reads
  `AggregationTemporality = 1` rows as already-per-interval for both sums and histograms.
- **Histogram buckets** (`ExplicitBounds`, ms): `[25, 50, 100, 250, 500, 750, 1000, 1500, 2000,
  2500, 5000, 10000]`, so `BucketCounts` has 13 entries; the last is `> 10000`. Bucket *i* counts
  durations `≤ ExplicitBounds[i]` and `> ExplicitBounds[i-1]`. These resolve a p95 anywhere from
  50 ms to 10 s and are not tuned to any target; the targets are deploy-time configuration. The one
  exception is 2000 (otel-collector-daemonset 0.1.26): it sits at the UI page-load objective's
  boundary (p95 ≤ 2000 ms), so that objective is decidable rather than falling in (1500, 2500].
  Rows written before 0.1.26 have the old 11-bound layout; anything summing buckets must group by
  `ExplicitBounds` (the daily rollup does).
- **Retention:** the same 7-day TTL as every `otel_metrics_*` table. For the 28-day window, see
  [the daily rollup](#28-day-rollup).
- **Where the spans come from.** snowplow exports its own spans to the node-local agent
  (`OTEL_EXPORTER_OTLP_ENDPOINT=http://$(HOST_IP):4318`, the agent's hostPort) and forwards the
  browser's RUM spans to the same endpoint after rebuilding them from an allowlist (five span
  names; `http.route`, `http.request.method`, `http.response.status_code`; resource reduced to
  `service.name=krateo-frontend`; scope `snowplow/rum-ingest`).
- **UI caveat: today the `krateo-frontend` rows are absent, and when RUM is on only one UI SLI has
  data.**
  - The frontend's RUM is **off by default**. It starts only when the frontend's
    `OTEL_COLLECTOR_URL` is set (to `<SNOWPLOW_API_BASE_URL>/telemetry/v1/traces`): the frontend
    chart ships it empty, the installer sets no value, and `ui/src/index.tsx` gates on that key
    alone (`OTEL_TRACES_ENDPOINT` by itself does not start tracing).
  - When on, the frontend emits only **`krateo.widget.fetch`** (kind `CLIENT`). Nothing emits
    `krateo.page.load`, `krateo.composition.open`, `krateo.form.submit` or
    `krateo.page.publish` yet (`ui/src/otel/spanContract.ts`: "NOTHING EMITS THIS YET"). Alerts
    on those four names have no data until the frontend ships them.

### Cardinality

Rows per flush (60 s) per node agent, per metric:

- **snowplow:** one row per (`span.name`, `http.route`, `http.response.status_code`,
  `krateo.sli.error`). `span.name` is `<METHOD> <route>`, so it does not multiply `http.route`.
  snowplow registers about 40 method+route patterns; a request no pattern serves has no route and
  is named `<METHOD>`. With the ~15 status codes an HTTP API realistically returns, that is about
  (40 + 7) × 15 ≈ 700. `status.code` and `krateo.sli.error` both follow the code (`ERROR` and
  `true` exactly for 5xx and panics), so in practice neither multiplies. The **loose bound**
  counts `krateo.sli.error` as an independent ×2: **≈ 1,400**.
- **krateo-frontend:** 5 span names × `http.route` × `http.response.status_code` ×
  `status.code` × `krateo.sli.error` (×2). On `krateo.widget.fetch` the route must be one snowplow serves (checked against
  its live mux). On the four page-level spans it is the portal router's pattern, which snowplow
  can only shape-check, so it is client-supplied.
- **krateo.page.ready:** its rows add `krateo.navigation.type` (2 values) and `krateo.page.incomplete`
  (present or not), so at most 4 rows per route and `status.code`/`krateo.sli.error` pair (which
  follow one value here), on top of the five frontend span names above. No other span carries either
  key, so no existing series multiplies. The two widget counters are not dimensions, because
  each distinct count would be its own row.
- **Hard cap:** `aggregation_cardinality_limit: 2000` per service per agent per flush, above
  snowplow's loose bound. Under DELTA the connector's state is cleared at every flush, so the cap
  holds per interval: at most 2001 rows (the extra one is `otel.metric.overflow=true`) per
  service per metric per agent per minute, whatever a client sends. Quiet intervals write
  nothing.

### Page ready per route

Both read `krateo.page.ready` only, from the same two metrics (window as in the SQL file's
`{start}`/`{end}` parameters):

```sql
-- p95 of page ready per route and navigation type: the bucket holding rank 0.95 * n
-- (read as "at most <upper> ms", per the percentile rule under SLIs; upper-inclusive, no interpolation)
SELECT Attributes['http.route'] AS route, Attributes['krateo.navigation.type'] AS navigation,
       ExplicitBounds AS bounds, sumForEach(BucketCounts) AS buckets, sum(Count) AS n
FROM otel_metrics_histogram
WHERE MetricName = 'traces.span.metrics.duration' AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.page.ready'
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY route, navigation, bounds
```

Walk `buckets` until the running sum reaches `0.95 * n`; the bound at that index is the p95, "at most
that many ms". If the rank falls in the last bucket the p95 is above 10000 ms. Rows with different
`bounds` are never summed (layout rule).

```sql
-- number of incomplete loads
SELECT Attributes['http.route'] AS route, sum(Value) AS incomplete_loads
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls' AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.page.ready'
  AND mapContains(Attributes, 'krateo.page.incomplete')
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY route
```

The share of incomplete loads is that count over the same query without the `mapContains` line. Add
`Attributes['krateo.navigation.type']` to the `GROUP BY` to split hard loads from route changes.

## 28-day rollup

The `otel_*` tables keep 7 days, so the 30-day availability objective and error budget (and the
chart's rolling 28-day window) read
[`charts/krateo-slo-rollup`](../charts/krateo-slo-rollup/README.md): one table, `krateo_slo_daily`,
kept for 40 days by default and refreshed hourly from the two metrics above.

- **What it holds.** One row per UTC day, `ServiceName`, `span.name`, `http.route`,
  `krateo.sli.error` and bucket layout: the day's call count (`bounds` empty), or its bucket counts
  summed element by element (`bounds` set). Delta rows only. The error count is the calls of the
  `krateo.sli.error` rows. Read it with `FINAL`: a refresh writes each recent day again, and only the
  newest `computed_at` counts.
- **The statements.** The 30-day reads are the last three statements of
  [`sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql), after the five span-metric ones:
  30d-1 availability and error budget per SLI class (`error_budget_calls` = 0.1 % of calls,
  `budget_remaining` = 1 − errors / budget, negative once overspent), 30d-2 API p50 / p95, 30d-3 UI
  p50 / p95 per interaction. They take the same `start` / `end` parameters, read as whole UTC days:
  `day >= toDate(start, 'UTC') AND day < toDate(end, 'UTC')`. Midnight bounds are exact; otherwise
  `start`'s day is in whole and `end`'s day out whole, so `start` = now − 30 days, `end` = now reads
  the 30 complete days before today. Running the whole file with `--queries-file` needs the rollup
  installed: without `krateo_slo_daily` the five span-metric statements run and the 30-day ones fail.
- **Same percentile and layout rules.** The rollup's readers use the bucket-interval rule of
  `sli-span-metrics.sql` (the percentile rule under [SLIs](#slis)): a percentile is the bucket
  `(lower, upper]` that holds rank `q × n`, upper-inclusive, no interpolation, and a rank in the
  overflow bucket (past 10 s) reports upper `inf`. Rows with different `bounds` are never summed: a
  window that spans a layout change returns one row per layout and reports no percentile. The
  chart's README reads the table the same way, and its kind proof (`tests/e2e-kind.sh`) runs these
  three statements against the rollup it builds (0.1.3; up to 0.1.2 it had an interpolating query
  of its own).
- **Counts are of the spans snowplow exports.** On 2026-11-10 that was every SERVER span: the performance test's Load A
  step 4's span-metric calls (158,332) equalled the load generator's request count exactly
  ([`ops/perf/2026-11-10/results.tsv`](../ops/perf/2026-11-10/results.tsv)). Nothing in the rollup scales counts, so if snowplow's SERVER spans are ever
  sampled, `calls` becomes a sample and error ratios and percentiles become estimates.
- **Coverage starts at install**, plus up to 6 days of backfill. A window reaching further back is
  incomplete, and has to be reported as such.
- **It cannot affect ingestion.** The view is refreshable, not insert-triggered. The README has
  what was measured, and why `materialized_views_ignore_errors` would not do.

## SLOs (default targets)

Targets are deployment configuration (`ops/slo-alert/.env`), not code.
Defaults:

| Objective | Target | Window |
|-----------|--------|--------|
| Availability | ≥ 99.9 % | 30-day rolling |
| API request latency | p95 ≤ 500 ms | 5-minute buckets |
| UI interaction latency | p95 ≤ 2 s | 5-minute buckets |
| Error-rate | ≤ 10 lines at `SeverityNumber >= 17` / 5 m / namespace, excluding the observability stack and `krateo-budget-evaluator` | 5-minute buckets |

**Error budget:** at 99.9 % availability the monthly budget is ~43 minutes of
failed requests. The burn-rate query in
[`sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) reports consumption per SLI class;
a burn rate above ~14× on the 1-hour window is a fast-burn (page-worthy)
signal.

## Dashboards

- **Portal SLOs tab** (Observability → SLOs, portal 1.8.281 and later; platform admins only) is the
  **primary view** of the CMP SLOs. It sends the statements of
  [`sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) byte-exact: the portal vendors that file, so a
  change to it must be re-vendored by the portal before the tab shows it. The tab links to the HyperDX dashboard
  at `<observabilityConsoleUrl>/dashboards/list?tag=slo,cmp` (HyperDX's dashboards list filtered by tag, AND,
  case-insensitive), shown only where the portal's `observabilityConsoleUrl` is set. The dashboard's tags `slo` and
  `cmp` (hard-coded in `templates/_slo-dashboard.tpl`) are therefore a **contract**: changing them breaks that link.
- **HyperDX dashboard "CMP performance SLOs"** is the operators' **deep-dive** (ad-hoc slicing by any attribute),
  not the primary view. It is shipped by `krateo-observability` (0.1.67) through
  HyperDX's own dashboard provisioner, from a ConfigMap in the namespace `krateo-dashboards`. A text tile at the
  top (since 0.1.97) points readers at the portal tab; below it, twelve
  raw-SQL line tiles, in the layout of the dashboard on a production cluster: the seven SLI tiles and two more over the
  span metrics, two diagnostics over snowplow's RUM-ingest counters, and the abandoned share per action,
  which reads SAMPLED traces (`otel_traces`) and is not an SLI. Every tile's query is the statement under its marker in
  [`sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) (below its `DASHBOARD SERIES` line), with
  only the window and bucket parameters swapped for HyperDX's (and, for the five p95 tiles and the two
  failure shares, a wrapper `SELECT <the tile's own columns> FROM (...) ORDER BY ts`: see the series
  columns below), so a number changes in that file and nowhere else. The dashboard on a production cluster that was made through the API before this
  (`6af31a07…`) is separate: the provisioned one coexists with it, by name, until it is deleted.
- **Confirming a dashboard change reached HyperDX** takes two checks, one per hop. First, the
  `dashboard-watcher` sidecar of the HyperDX pod (quay.io/kiwigrid/k8s-sidecar) logs `Writing /dashboards/...cmp-performance-slos.json`
  on every change of the ConfigMap, so that line says the file HyperDX reads was rewritten. Second, HyperDX's own
  provisioner upserts the dashboard from that file, and upstream does not log the upsert. Confirm it through HyperDX's
  dashboards list: the chart's kind test (`tests/slo-dashboard-kind.py`) reads the session API `/api/dashboards` and checks
  the dashboard and its tiles there.
- **Series columns for the portal (0.1.77).** The series statements return more than the dashboard draws. A
  latency series is `ts, p95_ms, p95_lower_ms, samples`: `p95_ms` is the upper edge of the histogram bucket holding
  the p95 (NULL for the overflow bucket), `p95_lower_ms` the lower edge of that same bucket (0 for the first
  bucket, the last bound for the overflow bucket), `samples` the call count of the slot (the `n` the percentile ranks
  against; one row per bucket layout when a slot holds two). A failure-share series is
  `ts, failure_share, failed, total`: the failed calls and all calls whose ratio is the share; a slot with no calls
  has no row. The earlier columns, their names, order and values are unchanged, and the new ones come after them.
  HyperDX draws every numeric column of a SQL line tile as a series (app 2.46.0), so the chart wraps those seven
  tiles to select `ts` and the one value column they always had: the dashboard renders as before.

The portal tab and the dashboard must both read [`ops/slo-alert/sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql)
(and SLI 3 of [`sli-queries.sql`](../ops/slo-alert/sli-queries.sql) for error-rate), not queries
of their own.

The SLO alerts are the alert-provider Alerts `cmp-slo-api-p95`, `cmp-slo-api-error-ratio` and
`cmp-slo-metrics-overflow`, over the Metrics `slo-span-calls` and `slo-span-duration` (the same span
metrics). krateo-observability ships them as defaults from 0.1.52, with the specs of the CMP team's SLO
generator; see [alerts.md](alerts.md#slo-objects-0152).
[`ops/slo-alert/bootstrap-slo-alerts.sh`](../ops/slo-alert/bootstrap-slo-alerts.sh) also creates
HyperDX saved-search breach alerts (span and log-line counts); they route through the standard
alert channels (portal / alert-proxy / email).

## Performance results

Performance runs are captured here so the tracked SLOs stay tied to measured
baselines. Record one row per run:

| Date | Scenario | Load | Availability | API p95 (ms) | UI p95 (ms) | Notes |
|------|----------|------|--------------|--------------|-------------|-------|
| 2026-11-10 13:56:52–14:17:50Z | Load A steps 1–3: **API baseline**, in-cluster, API only | 6 → 12 → 25 VUs, 55–150 req/s, 129,939 requests | 100.000 % (0 SLI errors) | (0, 25] | — | Error-free envelope of Load A. Real portal reads (58 dashboard + 11 blueprint-form GETs) straight to `snowplow:8081` (not through the gateway) as 3 tenant users; the CMP team's load generator, `rum_upload: false`. |
| 2026-11-10 13:56:52–14:26:30Z (aborted) | Load A, all steps: **API stress**, in-cluster | up to 50 VUs, ~310 req/s; 288,271 requests (step 4: 158,332) | 99.960 % (114 SLI errors, all HTTP 5xx; step 4: 99.928 %) | (0, 25] | — | All 114 5xx fell at 14:25–14:27Z, 98 of them slower than 5 s (83 over 10 s). ClickHouse sat at its 4-CPU limit from step 1 and sse-proxy `/events` timed out from step 2, before sse-proxy's ClickHouse fix. **Stress, not a baseline.** |
| 2026-11-10 15:12–15:41Z | Load B: UI key actions, real browser | 1 tenant, 60 iterations (form → Review → Create → Confirm → composition page), portal 1.8.106 | 100.000 % (0 of 4,715 widget fetches failed) | — | composition.open (250, 500]; form.submit (100, 250]; widget.fetch (100, 250] | p50: composition.open (250, 500], form.submit (50, 100], widget.fetch (50, 100]. 60 composition.open and 60 form.submit spans. |
| 2026-11-11 09:30–10:00Z | Page load (after otel-collector-daemonset 0.1.26 added the 2000 ms bound) | 60 document loads on /dashboard, /blueprints, /compositions as a tenant | 100.000 % | — | page.load (500, 750]: **PASS** (target ≤ 2000) | p50 (500, 750]. |
| 2026-12-09 11:19:39–11:40:30Z | Load A steps 1–3: **API baseline through the public edge**, second install | 6 → 12 → 25 VUs (300 / 300 / 600 s), 3 service-account identities; 197,149 requests | 100.000 % (0 SLI errors) | (0, 25] p50; (25, 50] p95, in every step | — | Requests went from an in-cluster pod through the public edge and the gateway to snowplow (on 2026-11-10 they went straight to `snowplow:8081`). Trimmed window [11:21:39, 11:38:30): 159,887 calls; per step, trimmed by 1 min: 11,287 / 21,739 / 113,320, all p95 (25, 50]. Completeness: span metrics 197,149 calls vs the load generator's own 197,059 HTTP 200 (+0.05 %, other snowplow traffic in the window; the generator saw no other status). `rum_upload: false`. |
| 2026-12-09 10:20:30–10:47:39Z | Load B: UI key actions, real browser, second install | 60 form submits (in-cluster Chromium) | 100.000 % (2,151 API calls, 0 SLI errors) | (0, 25] | no data | Browser telemetry was off on this install (no RUM endpoint configured), so no `krateo-frontend` rows: the UI SLIs were not measured. API figures are snowplow's calls in the window. |
| 2026-12-09 10:52:17–11:09:37Z | Page load, second install | 60 document loads (real browser) | 100.000 % (1,511 API calls, 0 SLI errors) | (25, 50] | no data | As Load B: no RUM on this install, so `krateo.page.load` was not measured. |

Not yet measured: `krateo.page.publish` (needs frontend ≥ 1.8.37 and a disposable install).

All figures come from the span metrics on a production cluster (`traces.span.metrics.calls/duration`, delta
histograms with bounds 25, 50, 100, 250, 500, 750, 1000, 1500, 2500, 5000, 10000 ms), so a
percentile is the bucket it falls in, not an interpolated value. The 2026-12-09 rows come from a second install, read with
[`sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) (SLIs 1–4 and the burn rate) over the load
generator's windows, with the bounds of otel-collector-daemonset 0.1.26 and later (2000 ms added); the windows
and the statements' output are in [`ops/perf/2026-12-09/`](../ops/perf/2026-12-09/). The rows, the script and its
output are in [`ops/perf/2026-11-10/`](../ops/perf/2026-11-10/): re-run them with
`python3 ops/perf/2026-11-10/compute.py`. A window ends at the first collector flush after it
closes, not at the wall-clock end: Load A's 5xx landed in the 14:26:43Z and 14:27:43Z flushes,
after the 14:26:30Z abort. Run details (scenario, VUs, steps) are the CMP team's. The source rows left
ClickHouse's 7-day retention on 2026-11-17 and 2026-11-18, so the committed rows are the only copy.

How to capture a run:

1. Execute the load/e2e scenario (see `demo/tests/`) and note its start and end (UTC).
2. Run [`ops/slo-alert/sli-span-metrics.sql`](../ops/slo-alert/sli-span-metrics.sql) over the
   run's window: `clickhouse-client --param_start='<run start>' --param_end='<end>'
   --queries-file ops/slo-alert/sli-span-metrics.sql`. The window ends at the first collector
   flush after the run, not at its wall-clock end (`end` is exclusive, so pass a time after that
   flush's `TimeUnix`, e.g. the next whole minute). If the window spans a bucket-layout change
   (two rows for one percentile), report no percentile for it.
3. Append the resulting numbers to the table above, and commit the raw rows (the otel_* tables
   keep 7 days) next to the run's output, as `ops/perf/2026-11-10/` does.
