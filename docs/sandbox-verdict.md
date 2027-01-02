---
type: Configuration
title: observability — GET /sandbox-verdict, the verdict of a sandbox run
description: The ClickHouse HTTP handler that judges one sandbox run from the telemetry rows the host gateway stored — parameters, the closed verdict set, every reason, the user and its limits, the OpenAPI document, examples and cost bounds.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [sandbox, verdict, clickhouse, http-handler, openapi, sql]
timestamp: 2026-11-30T00:00:00Z
---

# GET /sandbox-verdict

A sandbox run emits usage metrics and a health metric through the child collector and the host
[OTLP gateway](gateway.md), which stores them in `otel_metrics_gauge`, `otel_metrics_sum` and
`otel_metrics_histogram` with the run key in the resource attribute `krateo.sandbox.run_id`. This handler
reads those rows and answers **one JSON object**: whether the run emitted what its blueprint's contract declared,
and whether the service said it was healthy. It is a ClickHouse `predefined_query_handler`
(`clickstack.clickhouse.cluster.spec.settings.extraConfig.http_handlers`, next to `/events`; the catch-all
`/` rule stays last), shipped in krateo-observability `0.1.85`, so the SQL exists once, in this chart.

- The statement: `charts/krateo-observability/files/sandbox-verdict.sql`. `values.yaml` carries it byte for
  byte (a subchart's values cannot read a file); `tests/clickstack-render.py` and
  `tests/sandbox-verdict-docker.py` fail on the first differing byte.
- The OpenAPI 3 document: `charts/krateo-observability/files/sandbox-verdict.openapi.yaml`, the contract of the call
  (`GET /sandbox-verdict`, basic authentication, response 200). The consumer is a platform Job that calls the endpoint
  directly; nothing is generated from the document.
- The address can be https: `clickhouseEndpoints.sandbox.tls.enabled` (`0.1.148`), together with the caller's own switch, see [clickhouse-tls](clickhouse-tls.md#the-readers-with-a-secret).
- The login: Secret `clickhouse-sandbox-endpoint` (`server-url`, `username`, `password`), the ClickHouse user
  `sandbox-reader`. Secret `sandbox-reader` holds the same login with `password_sha256_hex`, and stays in the release
  namespace (ClickHouse reads its hash there).

## Where the login Secret is rendered (`0.1.88`)

The verdict Job runs in a dedicated platform namespace (`krateo-sandbox-verdict`), owned and created by the
blueprint-sandbox chart, and mounts `clickhouse-sandbox-endpoint`. A Secret cannot be mounted across namespaces, so:

| `sandboxVerdict.endpointSecret.namespace` | Result |
|---|---|
| `""` (default) | `clickhouse-sandbox-endpoint` is rendered in the release namespace, as in `0.1.85` to `0.1.87` (identical output). |
| `"<ns>"` | `clickhouse-sandbox-endpoint` is rendered **only** in `<ns>`: one copy, `metadata.namespace` set. It is built from the same render's password as Secret `sandbox-reader`, so the two cannot differ. |

The value is a string: empty, or a lowercase DNS label (the schema refuses anything else). Secret `sandbox-reader` and
`clickhouse-portal-endpoint` do not move, and the ClickHouseCluster spec does not depend on the value.

**Precondition: the namespace must exist before this release is applied.** The chart does not create it and does not
look it up (`lookup` returns nothing under `helm template`, so a guard would pass in CI and mean nothing). Apply
blueprint-sandbox first, or earlier in the same roll; otherwise the apply fails with `namespace not found`.

## The call

```
GET /sandbox-verdict?param_run_id=<run>&param_blueprint=<blueprint>&param_declared=<literal>&param_deadline=<UTC>
Authorization: Basic <sandbox-reader:password>
```

| Parameter | ClickHouse type | Meaning |
|---|---|---|
| `param_run_id` | `String` | the run key; not empty |
| `param_blueprint` | `String` | the blueprint of the rows (resource attribute `krateo.blueprint`, stamped by the host gateway from the sandbox namespace's annotation `krateo.io/blueprint`); not empty |
| `param_declared` | `Array(Tuple(String, String, String))` | `[(name,unit,kind),...]`, 1 to 200 entries; `kind` is the contract's kind: `gauge`, `capacity` or `counter` |
| `param_deadline` | `DateTime('UTC')` | `YYYY-MM-DD hh:mm:ss`, UTC, within 24 hours of the server's clock |

The names are ClickHouse's own for a typed query parameter: `param_<name>` for the placeholder
`{<name>:Type}`. ClickHouse parses every value as its type **before** the statement runs, so a malformed
`declared` (`[(broken`, pairs instead of triples, no quotes) or `deadline` is an **HTTP 4xx with ClickHouse's
error text**, never a verdict, and a missing parameter is the same. The values are never part of the SQL text.

The answer is `application/json`, exactly one line (ClickHouse's `JSONEachRow`, one row **always**; the
statement is a top-level aggregate with no `FROM`, so no input, however empty, gives zero rows):

```json
{"verdict":"pending","reasons":[{"metric":"requests.total","reason":"declared_missing"}],"observed_metrics":2,"health":{"components":1,"not_ok":[]},"evaluated_at":"2026-12-01T09:12:03Z","deadline":"2026-12-01T09:30:00Z","run_id":"run-7f3a","blueprint":"openstack"}
```

| Field | Type | Meaning |
|---|---|---|
| `verdict` | string | one of `pass`, `fail`, `pending`, `invalid_request` |
| `reasons` | array of `{metric, reason}` | one entry per failed criterion, sorted by reason then metric; empty exactly when `pass` |
| `observed_metrics` | integer | distinct `krateo.usage.*` metric names the run emitted, in any of the three tables |
| `health` | `{components, not_ok}` | components with a value-1 health row, and the ones whose latest status is not `OK` |
| `evaluated_at`, `deadline` | string, UTC `YYYY-MM-DDThh:mm:ssZ` | the server's clock when it answered; the deadline as parsed |
| `run_id`, `blueprint` | string | echoed |

## The verdict

1. **Input first, inside the SQL.** `run_id` and `blueprint` not empty; `declared` between 1 and 200 entries;
   every kind in `gauge | capacity | counter`; the deadline within 24 hours of `now()`. Any violation is
   `invalid_request` with the reasons below, **never a pass**, and an invalid request reads no table.
2. Otherwise **the verdict is decided at the deadline, over the whole window**: while `now() < deadline` it is
   always `pending`, never `pass`, even when every criterion is already met (the reasons are the progress, and may
   be empty); from the deadline it is `pass` when there is no failure reason, else `fail`. Zero rows is `pending`
   before the deadline (every declared metric `declared_missing`, plus `health_missing`) and `fail` from it. There
   is no partial pass and no early pass: a poller reads `pass` only at or after the deadline.

| Reason | `metric` | When |
|---|---|---|
| `declared_missing` | the declared name | no row named `krateo.usage.<name>` in any of the three tables |
| `unit_mismatch` | the declared name | a row for it whose `MetricUnit` is not the declared unit |
| `kind_mismatch` | the declared name | a row for it in the wrong table family (see below), or whose datapoint attribute `krateo.usage.kind` is not the declared kind (an absent attribute included) |
| `undeclared_metric` | the observed name, without `krateo.usage.` | a `krateo.usage.*` metric the run emitted that is not declared. **Fail, not warn.** |
| `interval_missing` | the declared counter | a series of it with no resource attribute `krateo.usage.interval` |
| `counter_gap` | the declared counter | a series of it with a gap above 1.5 intervals between two consecutive points |
| `counter_stopped` | the declared counter | a series of it whose last point is older than `reference - 1.5 x interval`, `reference` being the deadline (an adapter that died mid-run) |
| `health_missing` | empty | no value-1 `krateo.service.health.status` row in the window |
| `health_not_ok` | the component | the latest value-1 row of that component says anything but `OK` |
| `run_id_empty`, `blueprint_empty`, `declared_size_out_of_range`, `deadline_out_of_range` | empty | invalid input (only with `invalid_request`) |
| `kind_invalid` | the declared name | a declared kind outside the three (only with `invalid_request`) |

**Kind mapping (contract v1).** A declared `gauge` or `capacity` is observed in `otel_metrics_gauge`; a declared
`counter` in `otel_metrics_sum` as a **delta, monotonic** sum (`AggregationTemporality = 1`, `IsMonotonic`). A cumulative or
non-monotonic sum, a counter sent as a gauge, and **any `krateo.usage.*` metric in `otel_metrics_histogram`** are kind
mismatches (the contract has no histogram; `sandbox-reader` reads that table only to see them). The gauge/`capacity`
difference is carried by the datapoint attribute `krateo.usage.kind`, which must equal the declared kind.

**Names.** A declared metric `<name>` is observed as `krateo.usage.<name>`, verbatim; the unit is compared verbatim.

**Counters emit every interval.** Per series (metric and datapoint attributes) the largest gap between consecutive
points, within the window, must not exceed 1.5 times the resource attribute `krateo.usage.interval` (seconds): one
missed interval is a gap of about two, timestamp jitter stays near one. Zero deltas are points like any other. A counter must also **keep emitting to the last interval before the deadline**: a series whose last
point (milliseconds) is older than `reference - 1.5 x interval` is `counter_stopped`, where `reference` is
`least(now(), deadline)`: from the deadline it is the deadline itself, so an adapter that died mid-run fails at the
deadline; before it, it is now, so a live run is not accused for the time it has not yet run (the reason appears once
1.5 intervals have passed without a point, and goes away if the points resume). A series with no
`krateo.usage.interval` is `interval_missing` only. The SQL condition is
`last_ms < toUnixTimestamp(least(now(), deadline)) * 1000 - interval * 1500`, per series, for a declared counter.

**Health.** The gauge `krateo.service.health.status` with value `1` marks the current state (a row with another value
is ignored). For each `krateo.health.component` the **latest** value-1 row decides (`argMax` by `TimeUnix`);
it is healthy only when `krateo.health.status` is exactly `OK` (the vocabulary is `OK | Warning | Critical | Unknown`;
anything else is not OK). An older `OK` under a newer `Critical` is `Critical`, and the reverse is `OK`. The unit
is not compared.

**Scope.** Rows of this run (`ResourceAttributes['krateo.sandbox.run_id']`), this blueprint (`ResourceAttributes['krateo.blueprint']`, whatever `ServiceName` the rows carry) and this
time window only: `TimeUnix` from `deadline - 24 hours` to `deadline + 5 minutes`. Another run's rows, another
blueprint's rows (the same run id included), rows with no `krateo.blueprint`, rows older or later than the window never change the answer.

## The user, and what it costs

`sandbox-reader` has ONE grants item, ONE statement: `GRANT SELECT ON default.otel_metrics_gauge, SELECT ON
default.otel_metrics_sum, SELECT ON default.otel_metrics_histogram`. Nothing else: no logs, traces, `krateo_audit`,
`cmp`, `showback`, no system table, no INSERT or DDL. **A row filter** on `otel_metrics_histogram` (users.d
`databases`, ClickHouse's row policy named for this user alone) limits it to `startsWith(MetricName, 'krateo.usage.')`; every other
user reads that table unfiltered.

Its profile `sandbox_reader`, written out in full: `readonly 2`, `max_execution_time 10`, `max_threads 2`,
`max_rows_to_read 20,000,000`, `max_bytes_to_read 2 GiB`, `max_memory_usage 512 MiB`, `max_concurrent_queries_for_user 8`
(const), `cancel_http_readonly_queries_on_client_close 1`, and constraints that refuse a raise. A statement over a
bound is an HTTP error, not a verdict.

Each call scans five slices at most: the usage rows of the gauge, sum and histogram tables, the sum table again for the
counters' gaps, and the health rows of the gauge table. Each is bound by the daily partitions of a 24 hour and 5 minute window, the table's sort
key on the metric name (`krateo.usage.*`) and the run id and blueprint filters, and the profile's row and byte limits cap whatever the
index lets through. This is a bound, not a measurement: a statement over a limit is an HTTP error, which a poller reads as not ready. The
caller is expected to poll (a few minutes between calls is enough) and the end-to-end latency of the rows is 10 to 60 seconds,
so the deadline should leave room: `3 x health.interval + 2 minutes` after the run starts is the suggested default.

## What CI proves

`.github/workflows/check-sandbox-verdict.yaml` (`tests/sandbox-verdict-docker.py`) starts ClickHouse 26.10.3.7 with this
checkout's rendered users and HTTP handlers, creates the three tables with the ClickHouse exporter's DDL, plants
rows and calls the real handler over HTTP as `sandbox-reader` with basic authentication. One case per branch with an
explicit expected verdict and reason list: `pending` while every criterion is met and the deadline is ahead, `pass` from the deadline; `pending` and `fail` with zero rows; every reason; both orders of
older and newer health rows; counter gaps and jitter; `counter_stopped` with its boundary at 89 and 91 seconds before the deadline; the window's edges; another run's and another blueprint's rows, rows with no blueprint, and the same blueprint under another `service.name`;
each `invalid_request`; the malformed and missing parameters as HTTP errors. Every answer is ONE row and is validated
against the OpenAPI response schema (`jsonschema`, `openapi-spec-validator`, both pinned). It then asserts the grant
scope, the row filter (and that other users see every histogram row), and the profile's limits and constraints.
`tests/clickstack-render.py` and the kind upgrade suite (`--expect-change sandbox-verdict`) hold the release to
exactly this user, profile, Secrets and one rule.

## Examples

```
curl -u sandbox-reader:$PW -G http://<clickhouse>:8123/sandbox-verdict \
  --data-urlencode "param_run_id=run-7f3a" \
  --data-urlencode "param_blueprint=openstack" \
  --data-urlencode "param_declared=[('instances.count','count','gauge'),('requests.total','1','counter')]" \
  --data-urlencode "param_deadline=2026-12-01 09:30:00"
```

- Zero rows, before the deadline: `verdict: pending`, reasons `declared_missing` for each metric and `health_missing`.
- A declared counter sent as a gauge: `kind_mismatch` for it (and nothing else), `pending` before the deadline and `fail` after.
- 201 entries in `declared`: `invalid_request`, reason `declared_size_out_of_range`.
- `param_declared=[(broken`: an HTTP error (4xx) with ClickHouse's error text, no verdict.
