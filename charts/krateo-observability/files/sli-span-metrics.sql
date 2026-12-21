-- ---------------------------------------------------------------------------------------------
-- THE SLI definitions: the single source for every reader (the cmp-slo-* alerts, the HyperDX
-- dashboard of the CMP performance SLOs, the portal's SLOs tab, docs/SLO.md's performance rows).
-- A reader that needs a different number changes THIS file, not its own copy.
--
-- Inputs: the span metrics written by otel-collector-daemonset (>= 0.1.15) -- see docs/SLO.md
-- "Span metrics" for which spans are in scope and what is dropped before the connector
-- (/refreshes, /telemetry/v1/traces, abandoned interactions). Both metrics are DELTA
-- (AggregationTemporality 1): a window's total is a plain sum, no max-min.
--   otel_metrics_sum        traces.span.metrics.calls      Value = calls in the interval
--   otel_metrics_histogram  traces.span.metrics.duration   BucketCounts over ExplicitBounds (ms)
-- SLI classes: ServiceName 'snowplow' = API (SERVER spans), 'krateo-frontend' = UI (RUM spans,
-- by Attributes['span.name']). An SLI error is Attributes['krateo.sli.error'] = 'true': a 5xx or
-- no response, never a 4xx.
--
-- Parameters (ClickHouse query parameters; clickhouse-client: --param_start=... --param_end=...):
--   {start:DateTime64(9)}  {end:DateTime64(9)}   the window, [start, end)
-- The window is [start, end): `end` is EXCLUSIVE. Delta points are stamped with the flush time
-- (TimeUnix), so a request at 14:26:29 lands in a 14:26:43 point. To include a period's last
-- flush, set `end` strictly AFTER that flush's TimeUnix (e.g. the next whole minute), never at it.
--
-- Percentiles: the bucket that holds rank q*n, reported as the interval (lower, upper] in ms.
-- Buckets are upper-inclusive (`le`): a rank equal to the cumulative count at bound b is IN the
-- bucket ending at b, not the next one. No interpolation, so the result is exact about what the
-- histogram can say and nothing more.
-- Bucket LAYOUT: never sum histograms with different ExplicitBounds. The layout changed on
-- 2026-11-11 (0.1.26 added 2000 ms). Every percentile query groups by bounds; a window that spans
-- a layout change returns one row per layout, and a reader must then report NO percentile for that
-- window (as krateo-slo-rollup does) rather than pick one.
--
-- Counts are of the spans the services export. snowplow exported every SERVER span during the
-- 2026-11-10 performance test (its step-4 calls equalled the load generator's request count
-- exactly).
-- ---------------------------------------------------------------------------------------------

-- === SLI 1: Availability, one figure per SLI class ============================================
SELECT
    ServiceName                                                   AS sli_service,
    sum(Value)                                                    AS calls,
    sumIf(Value, Attributes['krateo.sli.error'] = 'true')         AS sli_errors,
    if(calls = 0, NULL, 1 - sli_errors / calls)                   AS availability
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName IN ('snowplow', 'krateo-frontend')
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ServiceName
ORDER BY ServiceName;

-- === SLI 2: API latency p50 / p95 (snowplow, all SERVER spans in scope) =======================
-- Target: p95 <= 500 ms.
WITH
    agg AS (
        SELECT ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'snowplow'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ExplicitBounds
    )
SELECT
    b                                                                          AS bounds_ms,
    arraySum(bc)                                                               AS n,
    arrayFirstIndex(x -> x >= 0.50 * n, arrayCumSum(bc))                       AS i50,
    arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc))                       AS i95,
    if(i50 <= 1, 0, b[i50 - 1])                                                AS p50_lower_ms,
    if(i50 > length(b), inf, b[i50])                                           AS p50_upper_ms,
    if(i95 <= 1, 0, b[i95 - 1])                                                AS p95_lower_ms,
    if(i95 > length(b), inf, b[i95])                                           AS p95_upper_ms,
    p95_upper_ms <= 500                                                        AS p95_within_target
FROM agg
WHERE n > 0;

-- === SLI 3: UI latency p50 / p95, per interaction =============================================
-- Targets: krateo.page.load p95 <= 2000 ms; composition.open, form.submit, page.publish are
-- tracked against the same 2000 ms UI objective. krateo.widget.fetch is NOT a latency SLI: see 4.
WITH
    agg AS (
        SELECT Attributes['span.name'] AS interaction, ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] IN ('krateo.page.load', 'krateo.composition.open',
                                          'krateo.form.submit', 'krateo.page.publish')
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY interaction, ExplicitBounds
    )
SELECT
    interaction,
    b                                                                          AS bounds_ms,
    arraySum(bc)                                                               AS n,
    arrayFirstIndex(x -> x >= 0.50 * n, arrayCumSum(bc))                       AS i50,
    arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc))                       AS i95,
    if(i50 <= 1, 0, b[i50 - 1])                                                AS p50_lower_ms,
    if(i50 > length(b), inf, b[i50])                                           AS p50_upper_ms,
    if(i95 <= 1, 0, b[i95 - 1])                                                AS p95_lower_ms,
    if(i95 > length(b), inf, b[i95])                                           AS p95_upper_ms,
    p95_upper_ms <= 2000                                                       AS p95_within_target
FROM agg
WHERE n > 0
ORDER BY interaction;

-- === SLI 4: Widget fetch failure share (UI) ===================================================
SELECT
    sum(Value)                                                    AS fetches,
    sumIf(Value, Attributes['krateo.sli.error'] = 'true')         AS failed,
    if(fetches = 0, NULL, failed / fetches)                       AS failure_share
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.widget.fetch'
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)};

-- === Error budget burn rate, per SLI class (availability objective 99.9 %) ====================
-- burn = (sli_errors / calls) / (1 - 0.999) over the window; > 14.4 over 1 h is a fast burn.
-- Budget over 30 days needs krateo_slo_daily (charts/krateo-slo-rollup): every otel_* table
-- keeps 7 days. budget = (1 - 0.999) * calls_30d; remaining = 1 - errors_30d / budget.
SELECT
    ServiceName                                                   AS sli_service,
    sum(Value)                                                    AS calls,
    sumIf(Value, Attributes['krateo.sli.error'] = 'true')         AS sli_errors,
    if(calls = 0, NULL, (sli_errors / calls) / (1 - 0.999))       AS burn_rate
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName IN ('snowplow', 'krateo-frontend')
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ServiceName
ORDER BY ServiceName;

-- =============================================================================================
-- 30-day statements, over krateo_slo_daily (charts/krateo-slo-rollup). Every otel_* table keeps
-- 7 days, so a 30-day objective can only be read here. The rollup holds one row per UTC day and
-- (service, span_name, route, sli_error, bounds): a call count when bounds is empty, a summed
-- histogram when it is not (its calls is 0). Read it with FINAL: a refresh writes each recent day
-- again with a newer computed_at, and FINAL keeps only the newest row per key. Every WHERE below
-- is on key columns, which all versions of a row share, so filtering cannot pick an older one.
-- The window is whole UTC days: day >= toDate({start}, 'UTC') AND day < toDate({end}, 'UTC'),
-- the UTC dates of the same instants the statements above read. Same parameters as above, so a
-- reader passes one range to every statement. Midnight bounds are exact; otherwise start's day
-- is in whole and end's day is out whole (start = now - 30 days, end = now: the 30 days before
-- today, today being incomplete).
-- The same percentile and layout rules apply: never sum rows with different bounds.
-- =============================================================================================

-- === 30d-1: Availability and error budget, per SLI class (objective 99.9 %) =================
-- budget = (1 - 0.999) * calls; budget_remaining = 1 - sli_errors / budget (negative = overspent).
-- d.calls / d.sli_error name the columns: unqualified, `calls` is the alias below.
SELECT
    d.service                                                     AS sli_service,
    sum(d.calls)                                                  AS calls,
    sumIf(d.calls, d.sli_error)                                   AS sli_errors,
    if(calls = 0, NULL, 1 - sli_errors / calls)                   AS availability,
    if(calls = 0, NULL, (1 - 0.999) * calls)                      AS error_budget_calls,
    if(calls = 0, NULL, 1 - sli_errors / ((1 - 0.999) * calls))   AS budget_remaining,
    min(d.day)                                                    AS first_day,
    max(d.day)                                                    AS last_day,
    uniqExact(d.day)                                              AS days_with_data
FROM krateo_slo_daily AS d FINAL
WHERE empty(d.bounds)
  AND d.service IN ('snowplow', 'krateo-frontend')
  AND d.day >= toDate({start:DateTime64(9)}, 'UTC') AND d.day < toDate({end:DateTime64(9)}, 'UTC')
GROUP BY d.service
ORDER BY d.service;

-- === 30d-2: API latency p50 / p95 over whole days (snowplow), one row per layout ============
WITH
    agg AS (
        SELECT bounds AS b, sumForEach(bucket_counts) AS bc
        FROM krateo_slo_daily FINAL
        WHERE notEmpty(bounds)
          AND service = 'snowplow'
          AND day >= toDate({start:DateTime64(9)}, 'UTC') AND day < toDate({end:DateTime64(9)}, 'UTC')
        GROUP BY bounds
    )
SELECT
    b                                                                          AS bounds_ms,
    arraySum(bc)                                                               AS n,
    arrayFirstIndex(x -> x >= 0.50 * n, arrayCumSum(bc))                       AS i50,
    arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc))                       AS i95,
    if(i50 <= 1, 0, b[i50 - 1])                                                AS p50_lower_ms,
    if(i50 > length(b), inf, b[i50])                                           AS p50_upper_ms,
    if(i95 <= 1, 0, b[i95 - 1])                                                AS p95_lower_ms,
    if(i95 > length(b), inf, b[i95])                                           AS p95_upper_ms,
    p95_upper_ms <= 500                                                        AS p95_within_target
FROM agg
WHERE n > 0;

-- === 30d-3: UI latency p50 / p95 over whole days, per interaction, one row per layout =======
WITH
    agg AS (
        SELECT span_name AS interaction, bounds AS b, sumForEach(bucket_counts) AS bc
        FROM krateo_slo_daily FINAL
        WHERE notEmpty(bounds)
          AND service = 'krateo-frontend'
          AND span_name IN ('krateo.page.load', 'krateo.composition.open',
                            'krateo.form.submit', 'krateo.page.publish')
          AND day >= toDate({start:DateTime64(9)}, 'UTC') AND day < toDate({end:DateTime64(9)}, 'UTC')
        GROUP BY interaction, bounds
    )
SELECT
    interaction,
    b                                                                          AS bounds_ms,
    arraySum(bc)                                                               AS n,
    arrayFirstIndex(x -> x >= 0.50 * n, arrayCumSum(bc))                       AS i50,
    arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc))                       AS i95,
    if(i50 <= 1, 0, b[i50 - 1])                                                AS p50_lower_ms,
    if(i50 > length(b), inf, b[i50])                                           AS p50_upper_ms,
    if(i95 <= 1, 0, b[i95 - 1])                                                AS p95_lower_ms,
    if(i95 > length(b), inf, b[i95])                                           AS p95_upper_ms,
    p95_upper_ms <= 2000                                                       AS p95_within_target
FROM agg
WHERE n > 0
ORDER BY interaction;

-- ##### DASHBOARD SERIES ###################################################################
-- Everything BELOW this line is for the HyperDX dashboard "CMP performance SLOs" (charts/
-- krateo-observability renders each tile's query from the statement that carries its id). The
-- statements ABOVE are the SLI definitions and are not changed by this section.
--
-- A tile is a time series: the same predicates as the statements above, one row per bucket of
-- {step:UInt32} seconds instead of one row per window. Parameters: {start:DateTime64(9)} and
-- {end:DateTime64(9)} as above (the window is [start, end)), plus {step:UInt32}, the bucket in
-- seconds. With step >= the window, a series statement returns the one value the statement above
-- returns for the same window; tests/slo-dashboard-sql-docker.py holds that, row for row, over the
-- fixture rows of tests/sli-span-metrics-docker.py.
--
-- Markers: a line `-- === SERIES tile=<id> ===` (an SLI tile) or `-- === DIAGNOSTIC tile=<id> ===`
-- (a tile that is not an SLI) starts a tile's statement; it runs to the next `-- === ` line. The
-- chart takes the lines that are not comments, drops the final `;`, and swaps the three parameters
-- for HyperDX's own (see charts/krateo-observability/templates/_slo-dashboard.tpl); a tile that lists
-- its columns there is also wrapped in `SELECT <those columns> FROM (...) ORDER BY ts`; nothing else
-- is changed. So a tile statement has no trailing comment on a code line.
--
-- Differences from the statements above, each by the shape a line chart needs:
--   * one scalar per bucket: a latency tile reports the percentile bucket's UPPER bound (the file's
--     p95_upper_ms), NULL for the overflow bucket where the file reports inf, which no axis can draw;
--   * a bucket that holds two histogram layouts (the 2026-11-11 change, 0.1.26) returns one row per
--     layout, as the statements above do; after the 7-day retention only one layout is left;
--   * a bucket with no calls returns no row, not zero.
--
-- Columns of the failure-share and p95 series, in this order: the first ones are the tile's own and
-- never change; a column is only ever ADDED after them.
--   latency series        ts, p95_ms, p95_lower_ms, samples
--     p95_ms        the UPPER edge of the bucket that holds rank 0.95*n (the file's p95_upper_ms);
--                   NULL for the overflow bucket (the file says inf)
--     p95_lower_ms  the LOWER edge of that SAME bucket (the file's p95_lower_ms): the bound before it,
--                   0 when it is the first bucket; for the overflow bucket it is the last bound, so
--                   the p95 is above p95_lower_ms and p95_ms is NULL. The p95 lies in
--                   (p95_lower_ms, p95_ms]. Same row, same i95: the two cannot disagree.
--     samples       n, the histogram's call count in the slot (arraySum of the summed BucketCounts,
--                   the n the percentile ranks against). A slot that holds two bucket layouts returns
--                   one row per layout, each with the n of its own layout.
--   failure-share series  ts, failure_share, failed, total
--     failed        sum(Value) of the calls with krateo.sli.error = 'true' (the share's numerator)
--     total         sum(Value) of all the calls in the slot (its denominator): failure_share is
--                   failed / total; a slot with no calls has no row (HAVING total > 0)
-- The dashboard tiles (_slo-dashboard.tpl) select only ts and the value column(s) they had before
-- these were added: HyperDX draws EVERY numeric result column of a SQL line tile as a series, so a
-- tile that read the new columns would draw them.

-- === SERIES tile=page-load-p95 ===
-- Page load p95 (ms): SLI 3, krateo.page.load. Target 2000 ms.
WITH
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.page.load'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts, ExplicitBounds
    )
SELECT ts, p95_ms, p95_lower_ms, samples
FROM (
    SELECT ts, b, arraySum(bc) AS n,
           arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
           if(i95 > length(b), NULL, b[i95]) AS p95_ms,
           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,
           n AS samples
    FROM agg
    WHERE n > 0
)
ORDER BY ts;

-- === SERIES tile=composition-open-p95 ===
-- Composition open p95 (ms): SLI 3, krateo.composition.open. Target 2000 ms.
WITH
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.composition.open'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts, ExplicitBounds
    )
SELECT ts, p95_ms, p95_lower_ms, samples
FROM (
    SELECT ts, b, arraySum(bc) AS n,
           arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
           if(i95 > length(b), NULL, b[i95]) AS p95_ms,
           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,
           n AS samples
    FROM agg
    WHERE n > 0
)
ORDER BY ts;

-- === SERIES tile=form-submit-p95 ===
-- Form submit p95 (ms): SLI 3, krateo.form.submit. Target 2000 ms.
WITH
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.form.submit'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts, ExplicitBounds
    )
SELECT ts, p95_ms, p95_lower_ms, samples
FROM (
    SELECT ts, b, arraySum(bc) AS n,
           arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
           if(i95 > length(b), NULL, b[i95]) AS p95_ms,
           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,
           n AS samples
    FROM agg
    WHERE n > 0
)
ORDER BY ts;

-- === SERIES tile=page-publish-p95 ===
-- Page publish p95 (ms): SLI 3, krateo.page.publish. Target 2000 ms.
WITH
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.page.publish'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts, ExplicitBounds
    )
SELECT ts, p95_ms, p95_lower_ms, samples
FROM (
    SELECT ts, b, arraySum(bc) AS n,
           arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
           if(i95 > length(b), NULL, b[i95]) AS p95_ms,
           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,
           n AS samples
    FROM agg
    WHERE n > 0
)
ORDER BY ts;

-- === SERIES tile=api-p95 ===
-- snowplow p95 (ms), all routes, Server spans: SLI 2. Target 500 ms.
WITH
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'snowplow'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts, ExplicitBounds
    )
SELECT ts, p95_ms, p95_lower_ms, samples
FROM (
    SELECT ts, b, arraySum(bc) AS n,
           arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
           if(i95 > length(b), NULL, b[i95]) AS p95_ms,
           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,
           n AS samples
    FROM agg
    WHERE n > 0
)
ORDER BY ts;

-- === SERIES tile=api-failure-share ===
-- snowplow failure share (5xx or no response): SLI 1, 1 - availability, so sli_errors / calls.
SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
       sumIf(Value, Attributes['krateo.sli.error'] = 'true') / sum(Value) AS failure_share,
       sumIf(Value, Attributes['krateo.sli.error'] = 'true') AS failed,
       sum(Value) AS total
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName = 'snowplow'
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ts
HAVING sum(Value) > 0
ORDER BY ts;

-- === SERIES tile=widget-fetch-failure-share ===
-- Widget fetch failure share (5xx or no response; 4xx is not a failure): SLI 4.
SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
       sumIf(Value, Attributes['krateo.sli.error'] = 'true') / sum(Value) AS failure_share,
       sumIf(Value, Attributes['krateo.sli.error'] = 'true') AS failed,
       sum(Value) AS total
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.widget.fetch'
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ts
HAVING sum(Value) > 0
ORDER BY ts;

-- === SERIES tile=widget-fetch-4xx ===
-- Widget fetch 4xx, shown and not counted as failures: the krateo.widget.fetch calls whose
-- http.response.status_code is 400-499, one series per status code (so 401 and 404 are two lines).
-- Not a failure share: a count per bucket. The same rows as SLI 4, so the 4xx here are exactly the
-- calls SLI 4 does not count as failed. 2xx and 5xx calls do not appear; a bucket with no 4xx call
-- of a code returns no row for it.
SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
       Attributes['http.response.status_code'] AS status_code,
       sum(Value) AS widget_fetch_4xx
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName = 'krateo-frontend'
  AND Attributes['span.name'] = 'krateo.widget.fetch'
  AND match(Attributes['http.response.status_code'], '^4[0-9][0-9]$')
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ts, status_code
ORDER BY ts, status_code;

-- === SERIES tile=sli-spans-by-name ===
-- SLI spans counted, by span name: the calls behind every SLI above, one series per span name
-- (both SLI classes). The span metrics are DELTA, so a bucket's calls are a plain sum.
SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
       Attributes['span.name'] AS span_name,
       sum(Value) AS calls
FROM otel_metrics_sum
WHERE MetricName = 'traces.span.metrics.calls'
  AND ServiceName IN ('snowplow', 'krateo-frontend')
  AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
GROUP BY ts, span_name
ORDER BY ts, span_name;

-- ##### DASHBOARD DIAGNOSTICS ##############################################################
-- Tiles that are NOT SLIs. Two read what snowplow's RUM ingest drops: snowplow's own counters,
-- not the span metrics, and those are CUMULATIVE (AggregationTemporality 2, monotonic: measured on
-- a production cluster, 2026-11-29; the span metrics above are DELTA, 1). So a bucket's value is the INCREASE:
-- per series (resource, attributes, start time), each point minus the point before it, a point
-- below the one before it (a reset) counting whole. The first point of a series in the window is
-- only a baseline: the statement reads 5 minutes before {start}, so the first bucket is not short
-- by a point, and a series that begins inside the window loses its first point, as a PromQL
-- increase() does. A new snowplow pod is a new series (4 start times in 7 days on a production cluster).

-- === DIAGNOSTIC tile=rum-attributes-dropped ===
-- RUM attributes dropped by snowplow: the increase of snowplow_rum_ingest_attributes_dropped_total.
SELECT ts, sum(inc) AS `dropped attributes`
FROM (
    SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
           TimeUnix,
           row_number() OVER w AS rn,
           lagInFrame(Value) OVER w AS prev,
           if(Value >= prev, Value - prev, Value) AS inc
    FROM otel_metrics_sum
    WHERE MetricName = 'snowplow_rum_ingest_attributes_dropped_total'
      AND TimeUnix >= {start:DateTime64(9)} - INTERVAL 5 MINUTE AND TimeUnix < {end:DateTime64(9)}
    WINDOW w AS (PARTITION BY cityHash64(ResourceAttributes, Attributes), StartTimeUnix
                 ORDER BY TimeUnix ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
WHERE rn > 1 AND TimeUnix >= {start:DateTime64(9)}
GROUP BY ts
ORDER BY ts;

-- === DIAGNOSTIC tile=rum-spans-dropped-name ===
-- RUM spans dropped for their NAME (a naming mistake if > 0): the increase of
-- snowplow_rum_ingest_spans_total where outcome = 'dropped_name'.
SELECT ts, sum(inc) AS dropped_name
FROM (
    SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
           TimeUnix,
           row_number() OVER w AS rn,
           lagInFrame(Value) OVER w AS prev,
           if(Value >= prev, Value - prev, Value) AS inc
    FROM otel_metrics_sum
    WHERE MetricName = 'snowplow_rum_ingest_spans_total'
      AND Attributes['outcome'] = 'dropped_name'
      AND TimeUnix >= {start:DateTime64(9)} - INTERVAL 5 MINUTE AND TimeUnix < {end:DateTime64(9)}
    WINDOW w AS (PARTITION BY cityHash64(ResourceAttributes, Attributes), StartTimeUnix
                 ORDER BY TimeUnix ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
WHERE rn > 1 AND TimeUnix >= {start:DateTime64(9)}
GROUP BY ts
ORDER BY ts;

-- === DIAGNOSTIC tile=abandoned-share ===
-- Abandoned share per action, FROM SAMPLED TRACES (a sudden fall with steady traffic = the flag
-- broke). NOT an SLI and not a count of traffic: it reads otel_traces, which the tail sampler thins,
-- so it is a share of the SAMPLED interactions. Per action (span name), the share of the RUM spans
-- snowplow ingested for it that carry krateo.interaction.abandoned = 'true'. A bucket with no sampled
-- interaction of an action returns no row for it.
SELECT toDateTime(toStartOfInterval(Timestamp, INTERVAL {step:UInt32} SECOND)) AS ts,
       SpanName,
       countIf(SpanAttributes['krateo.interaction.abandoned'] = 'true') / count() AS abandoned
FROM otel_traces
WHERE ServiceName = 'krateo-frontend'
  AND ScopeName = 'snowplow/rum-ingest'
  AND SpanName IN ('krateo.composition.open', 'krateo.form.submit', 'krateo.page.publish')
  AND Timestamp >= {start:DateTime64(9)} AND Timestamp < {end:DateTime64(9)}
GROUP BY ts, SpanName
ORDER BY ts, SpanName;

-- ##### MAINTENANCE-AWARE STATEMENTS #######################################################
-- Planned maintenance windows (docs/maintenance-windows.md). An administrator declares a window as
-- a MaintenanceWindow object; the sync job of charts/krateo-observability keeps the declared
-- windows in krateo_maintenance_windows, and the statements below leave the time inside them out.
-- Nothing above this line changed: the statements above count every point, windows or not.
-- MAINTENANCE 4, 5 and 6 are the maintenance-aware twins of SLI 1, of the burn rate and of 30d-1;
-- the 30-day twin reads krateo_slo_daily, which splits each day by in_maintenance (see its comment
-- for what it cannot leave out).
--
-- THE RULE, in every statement of this section: a data point with time t is EXCLUDED iff some
-- window W of the table, not deleted, has W.start <= t < W.end + W.settle (a window with no end
-- is open: t >= W.start). t is the point's TimeUnix (the 60 s flush time of a delta point) or a
-- log record's Timestamp. The latest row of a uid is its state (argMax by synced_at); a deleted
-- window excludes nothing. With no window, or with no table rows, nothing is excluded and each
-- statement returns what the same statement without the rule returns, with 0 excluded.
-- A stored start or end outside 1970-01-01..2200-01-01 is read as the nearest of the two, and a
-- settle as at most one year. That is only a DEFENSIVE bound, so that no value a row can hold makes
-- a statement fail. The contract is settle <= 24 h: the sync refuses a settle over 24 h (the object
-- is skipped and named in a WARN) and clamps times to the same range, with a warning.
--
-- Each statement runs over a caller-chosen [start, end) (parameters as above) and returns, next to
-- its figure, window_seconds (end - start) and maintenance_seconds: the length of the UNION of the
-- windows' effective intervals [start, end + settle) clipped to [start, end), overlaps counted
-- once, an open window running to `end`. The excluded amount is the points it removed.
--
-- AVAILABILITY IS CALL-BASED: it is calls not counted as errors over all calls and says nothing
-- about a period in which nobody called (an outage with no traffic is invisible to it). With no
-- calls the figure is NULL, never 100 %.

-- === MAINTENANCE 1: API availability (snowplow), maintenance excluded =========================
-- Same call counts and error rule as SLI 1 above (an error is krateo.sli.error = 'true').
-- Columns: total_calls and sli_errors are over the points NOT excluded; excluded_calls is what the
-- rule removed; availability = 1 - sli_errors / total_calls.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv
SELECT
    sumIf(Value, NOT excl)                                                    AS total_calls,
    sumIf(Value, NOT excl AND Attributes['krateo.sli.error'] = 'true')        AS sli_errors,
    sumIf(Value, excl)                                                        AS excluded_calls,
    if(total_calls = 0, NULL, 1 - sli_errors / total_calls)                   AS availability,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                             AS maintenance_seconds
FROM (
    SELECT Value, Attributes, arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv) AS excl
    FROM otel_metrics_sum
    WHERE MetricName = 'traces.span.metrics.calls'
      AND ServiceName = 'snowplow'
      AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
);

-- === MAINTENANCE 2: page-ready p95 (krateo.page.ready), maintenance excluded ==================
-- Target: p95 <= 2000 ms. Hard navigations only (krateo.navigation.type = 'hard') and complete
-- pages only (krateo.page.incomplete is not 'true'; a complete page has no such key): the two
-- dimensions the span-metrics connector of otel-collector-daemonset >= 0.1.53 emits, as
-- Attributes['krateo.navigation.type'] and Attributes['krateo.page.incomplete']. The percentile
-- rule is the one of SLI 3: the bucket that holds rank 0.95 * n, upper-inclusive, reported as its
-- upper bound; one row per bucket layout (a reader reports NO percentile for a window with two).
-- Columns: n is the call count of the points NOT excluded, excluded_count the call count the rule
-- removed. With no point left the one row has n = 0 and a NULL p95 (the excluded count and the
-- maintenance time are still reported).
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv,
    agg AS (
        SELECT ExplicitBounds AS b, sumForEach(BucketCounts) AS bc
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.page.ready'
          AND Attributes['krateo.navigation.type'] = 'hard'
          AND Attributes['krateo.page.incomplete'] != 'true'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
          AND NOT arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)
        GROUP BY ExplicitBounds
    ),
    layouts AS (
        SELECT b, bc FROM agg WHERE arraySum(bc) > 0
        UNION ALL
        SELECT CAST([], 'Array(Float64)'), CAST([], 'Array(UInt64)') WHERE (SELECT count() FROM agg WHERE arraySum(bc) > 0) = 0
    )
SELECT
    b                                                                          AS bounds_ms,
    arraySum(bc)                                                               AS n,
    arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc))                       AS i95,
    if(n = 0, NULL, if(i95 <= 1, 0, b[i95 - 1]))                               AS p95_lower_ms,
    if(n = 0, NULL, if(i95 > length(b), inf, b[i95]))                          AS p95_upper_ms,
    if(n = 0, NULL, p95_upper_ms <= 2000)                                      AS p95_within_target,
    (SELECT sum(Count)
     FROM otel_metrics_histogram
     WHERE MetricName = 'traces.span.metrics.duration'
       AND ServiceName = 'krateo-frontend'
       AND Attributes['span.name'] = 'krateo.page.ready'
       AND Attributes['krateo.navigation.type'] = 'hard'
       AND Attributes['krateo.page.incomplete'] != 'true'
       AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
       AND arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv))           AS excluded_count,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                             AS maintenance_seconds
FROM layouts;

-- === MAINTENANCE 3: error rate (log lines), maintenance excluded ==============================
-- The definition of sli-queries.sql SLI 3 (error-rate): application log lines at ERROR or above
-- (SeverityNumber >= 17), per namespace, with the same filters (no k8s events, no observability
-- stack, no krateo-budget-evaluator), over [start, end) instead of 5-minute buckets of the last
-- 24 h. Columns: errors and total_lines are over the records NOT excluded; excluded_records is the
-- in-scope records the rule removed (any severity); errors_per_5m = errors per 5 minutes of the
-- time that was NOT in maintenance (NULL when none was left).
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv
SELECT
    ResourceAttributes['k8s.namespace.name']                                  AS namespace,
    countIf(NOT excl AND SeverityNumber >= 17)                                AS errors,
    countIf(NOT excl)                                                         AS total_lines,
    countIf(excl)                                                             AS excluded_records,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                             AS maintenance_seconds,
    if(window_seconds - maintenance_seconds <= 0, NULL, errors * 300 / (window_seconds - maintenance_seconds)) AS errors_per_5m
FROM (
    SELECT ResourceAttributes, SeverityNumber, arrayExists(x -> Timestamp >= x.1 AND Timestamp < x.2, iv) AS excl
    FROM otel_logs
    WHERE ResourceAttributes['telemetry.source'] != 'k8s-events'
  AND ServiceName NOT IN ('krateo-observability', 'krateo-alert-troubleshooter', 'krateo-alert-provider', 'incident-controller', 'incident-provider', 'krateo-clickstack', 'krateo-clickstack-clickhouse-clickhouse', 'krateo-clickstack-keeper-keeper', 'krateo-clickstack-mongodb', 'clickhouse-mcp-server', 'clickhouse-operator', 'incident-agent', 'autopilot', 'agentiko', 'kagent', 'repo-mcp-server', 'krateo-budget-evaluator')
      AND Timestamp >= {start:DateTime64(9)} AND Timestamp < {end:DateTime64(9)}
)
GROUP BY namespace
ORDER BY namespace;

-- === MAINTENANCE 4: Availability per SLI class (SLI 1), maintenance excluded ===================
-- The twin of SLI 1 above: the same columns with the same names, over the points NOT excluded, plus
-- window_seconds and maintenance_seconds as in MAINTENANCE 1. A class whose every point was excluded
-- keeps its row (calls 0, availability NULL); a class with no point in [start, end) has no row, as
-- in SLI 1. With no window each row is the one SLI 1 returns, and maintenance_seconds is 0.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv
SELECT
    sli_service,
    sumIf(Value, NOT excl)                                                    AS calls,
    sumIf(Value, NOT excl AND Attributes['krateo.sli.error'] = 'true')        AS sli_errors,
    if(calls = 0, NULL, 1 - sli_errors / calls)                               AS availability,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                             AS maintenance_seconds
FROM (
    SELECT ServiceName AS sli_service, Value, Attributes, arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv) AS excl
    FROM otel_metrics_sum
    WHERE MetricName = 'traces.span.metrics.calls'
      AND ServiceName IN ('snowplow', 'krateo-frontend')
      AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
)
GROUP BY sli_service
ORDER BY sli_service;

-- === MAINTENANCE 5: Error budget burn rate per SLI class, maintenance excluded ================
-- The twin of "Error budget burn rate, per SLI class" above, over any [start, end): a reader runs it
-- over the page window and, with start = end - 1 h, over the last hour. Same columns and names, over
-- the points NOT excluded, plus window_seconds and maintenance_seconds as in MAINTENANCE 1. The rate
-- is a ratio of the points that are left, so a window needs no rescaling of the objective.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv
SELECT
    sli_service,
    sumIf(Value, NOT excl)                                                    AS calls,
    sumIf(Value, NOT excl AND Attributes['krateo.sli.error'] = 'true')        AS sli_errors,
    if(calls = 0, NULL, (sli_errors / calls) / (1 - 0.999))                   AS burn_rate,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                             AS maintenance_seconds
FROM (
    SELECT ServiceName AS sli_service, Value, Attributes, arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv) AS excl
    FROM otel_metrics_sum
    WHERE MetricName = 'traces.span.metrics.calls'
      AND ServiceName IN ('snowplow', 'krateo-frontend')
      AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
)
GROUP BY sli_service
ORDER BY sli_service;

-- === MAINTENANCE 6: 30d-1 Availability and error budget per SLI class, maintenance excluded ===
-- The twin of 30d-1 above, over krateo_slo_daily FINAL (charts/krateo-slo-rollup >= 0.1.9). The
-- rollup splits every day's calls by in_maintenance (the rule above applied to each point's TimeUnix
-- when the day was last recomputed); this statement leaves the in_maintenance rows out. Same columns
-- and names as 30d-1 (calls, sli_errors, availability, error_budget_calls, budget_remaining are over
-- the rows NOT flagged; first_day, last_day and days_with_data are over all the rows of the class,
-- so a day whose every call was in maintenance still counts as a day with data), plus:
--   window_seconds        end - start, as in MAINTENANCE 1 (not rounded to the whole days the figure reads)
--   maintenance_seconds   as in MAINTENANCE 1: the union of the windows' effective intervals clipped
--                         to [start, end). It is what the WINDOWS say, whether or not the rollup could
--                         apply them to the days they fall on.
--   maintenance_not_applied_seconds
--                         the part of maintenance_seconds the rollup has NOT left out. The rollup only
--                         recomputes its last recomputeDays days (6 by default), and a day is
--                         computed once and not again after that, so a window declared or moved
--                         later than a day's computation cannot reach that day. Exactly: over the UTC
--                         days of [toDate(start), toDate(end)) that have a rollup row, let a day's
--                         computed_at be the newest computed_at of its rows; a window covers a day
--                         APPLIED when that computed_at >= the window's latest synced_at, and NOT
--                         applied when it is earlier. The figure is the length of the union of the
--                         windows' intervals, cut to [start, end) and to each day, over all days
--                         that have a row, minus the same union over the days on which the window is
--                         applied (so time two windows cover, one applied and one not, is applied).
--                         A day with no rollup row holds nothing to leave out and counts for neither.
--                         It is 0 when every window reaches the days it covers. A window deleted or
--                         shortened after a day was computed is not counted here: the day keeps the
--                         older exclusion until it is recomputed or expires.
-- With no window, or no table row, each row is the one 30d-1 returns (the in_maintenance rows do not
-- exist), plus 0 for the two times.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle,
               max(synced_at) AS w_synced
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t,
               w_synced AS s
        FROM wins
    ),
    day_ca AS (
        SELECT day, max(computed_at) AS ca
        FROM krateo_slo_daily FINAL
        WHERE day >= toDate({start:DateTime64(9)}, 'UTC') AND day < toDate({end:DateTime64(9)}, 'UTC')
        GROUP BY day
    ),
    pieces AS (
        SELECT greatest(e.f, toDateTime64(c.day, 9, 'UTC'), {start:DateTime64(9)}) AS a,
               least(e.t, toDateTime64(c.day + 1, 9, 'UTC'), {end:DateTime64(9)}) AS z,
               toDateTime64(c.ca, 3, 'UTC') >= e.s AS applied
        FROM eff AS e CROSS JOIN day_ca AS c
    )
SELECT
    d.service                                                     AS sli_service,
    sumIf(d.calls, NOT d.in_maintenance)                          AS calls,
    sumIf(d.calls, d.sli_error AND NOT d.in_maintenance)          AS sli_errors,
    if(calls = 0, NULL, 1 - sli_errors / calls)                   AS availability,
    if(calls = 0, NULL, (1 - 0.999) * calls)                      AS error_budget_calls,
    if(calls = 0, NULL, 1 - sli_errors / ((1 - 0.999) * calls))   AS budget_remaining,
    min(d.day)                                                    AS first_day,
    max(d.day)                                                    AS last_day,
    uniqExact(d.day)                                              AS days_with_data,
    (toUnixTimestamp64Nano({end:DateTime64(9)}) - toUnixTimestamp64Nano({start:DateTime64(9)})) / 1e9 AS window_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9
     FROM (SELECT greatest(f, {start:DateTime64(9)}) AS a, least(t, {end:DateTime64(9)}) AS z FROM eff)
     WHERE z > a)                                                 AS maintenance_seconds,
    (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9 FROM pieces WHERE z > a)
      - (SELECT intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9 FROM pieces WHERE z > a AND applied)
                                                                  AS maintenance_not_applied_seconds
FROM krateo_slo_daily AS d FINAL
WHERE empty(d.bounds)
  AND d.service IN ('snowplow', 'krateo-frontend')
  AND d.day >= toDate({start:DateTime64(9)}, 'UTC') AND d.day < toDate({end:DateTime64(9)}, 'UTC')
GROUP BY d.service
ORDER BY d.service;

-- ##### MAINTENANCE-AWARE DASHBOARD SERIES #################################################
-- The three statements above as time series, for the dashboard tiles: the same rule and filters,
-- one row per bucket of {step:UInt32} seconds (buckets aligned to multiples of the step since
-- the epoch, as above). EVERY bucket of the window has a row, including a bucket with no point at
-- all, because a bucket that was stopped for maintenance is exactly the one whose excluded time
-- must show: its figure is NULL (or n = 0) and maintenance_seconds is the excluded time of THAT
-- bucket. With one bucket for the whole window a series returns the figures of the statement above.
-- Tiles draw only their own columns (the chart wraps them, as for the series above); a tile with
-- id <x>-excluded draws maintenance_seconds from the statement of <x>.

-- === SERIES tile=api-availability-maint ===
-- API availability per bucket, maintenance excluded (MAINTENANCE 1). Call-based.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv,
    buckets AS (
        SELECT toDateTime(b) AS ts,
               greatest(toDateTime64(b, 9), {start:DateTime64(9)}) AS lo,
               least(toDateTime64(b + toUInt32({step:UInt32}), 9), {end:DateTime64(9)}) AS hi
        FROM (SELECT arrayJoin(range(intDiv(toUInt32(toUnixTimestamp({start:DateTime64(9)})), toUInt32({step:UInt32})) * toUInt32({step:UInt32}),
                                     toUInt32(toUnixTimestamp({end:DateTime64(9)})) + toUInt32({step:UInt32}),
                                     toUInt32({step:UInt32}))) AS b)
        WHERE hi > lo
    ),
    maint AS (
        SELECT ts, intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9 AS maintenance_seconds
        FROM (SELECT ts, greatest(lo, x.1) AS a, least(hi, x.2) AS z FROM buckets ARRAY JOIN iv AS x)
        WHERE z > a
        GROUP BY ts
    ),
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               sumIf(Value, NOT arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)) AS total_calls,
               sumIf(Value, NOT arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)
                            AND Attributes['krateo.sli.error'] = 'true') AS sli_errors,
               sumIf(Value, arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)) AS excluded_calls
        FROM otel_metrics_sum
        WHERE MetricName = 'traces.span.metrics.calls'
          AND ServiceName = 'snowplow'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
        GROUP BY ts
    )
SELECT buckets.ts AS ts,
       if(agg.total_calls = 0, NULL, 1 - agg.sli_errors / agg.total_calls) AS availability,
       agg.total_calls AS total_calls,
       agg.excluded_calls AS excluded_calls,
       maint.maintenance_seconds AS maintenance_seconds
FROM buckets
LEFT JOIN agg ON agg.ts = buckets.ts
LEFT JOIN maint ON maint.ts = buckets.ts
ORDER BY ts;

-- === SERIES tile=page-ready-p95-maint ===
-- Page-ready p95 per bucket, maintenance excluded (MAINTENANCE 2): the UPPER bound of the bucket
-- that holds rank 0.95 * n, NULL in the overflow bucket and where no point is left.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv,
    buckets AS (
        SELECT toDateTime(b) AS ts,
               greatest(toDateTime64(b, 9), {start:DateTime64(9)}) AS lo,
               least(toDateTime64(b + toUInt32({step:UInt32}), 9), {end:DateTime64(9)}) AS hi
        FROM (SELECT arrayJoin(range(intDiv(toUInt32(toUnixTimestamp({start:DateTime64(9)})), toUInt32({step:UInt32})) * toUInt32({step:UInt32}),
                                     toUInt32(toUnixTimestamp({end:DateTime64(9)})) + toUInt32({step:UInt32}),
                                     toUInt32({step:UInt32}))) AS b)
        WHERE hi > lo
    ),
    maint AS (
        SELECT ts, intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9 AS maintenance_seconds
        FROM (SELECT ts, greatest(lo, x.1) AS a, least(hi, x.2) AS z FROM buckets ARRAY JOIN iv AS x)
        WHERE z > a
        GROUP BY ts
    ),
    agg AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts,
               ExplicitBounds AS b, sumForEach(BucketCounts) AS bc, sum(Count) AS cnt
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.page.ready'
          AND Attributes['krateo.navigation.type'] = 'hard'
          AND Attributes['krateo.page.incomplete'] != 'true'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
          AND NOT arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)
        GROUP BY ts, ExplicitBounds
    ),
    pct AS (
        SELECT ts, b, arraySum(bc) AS n,
               arrayFirstIndex(x -> x >= 0.95 * n, arrayCumSum(bc)) AS i95,
               if(i95 > length(b), NULL, b[i95]) AS p95_ms,
               toNullable(if(i95 <= 1, 0, b[i95 - 1])) AS p95_lower_ms
        FROM agg
        WHERE n > 0
    ),
    excl AS (
        SELECT toDateTime(toStartOfInterval(TimeUnix, INTERVAL {step:UInt32} SECOND)) AS ts, sum(Count) AS excluded_count
        FROM otel_metrics_histogram
        WHERE MetricName = 'traces.span.metrics.duration'
          AND ServiceName = 'krateo-frontend'
          AND Attributes['span.name'] = 'krateo.page.ready'
          AND Attributes['krateo.navigation.type'] = 'hard'
          AND Attributes['krateo.page.incomplete'] != 'true'
          AND TimeUnix >= {start:DateTime64(9)} AND TimeUnix < {end:DateTime64(9)}
          AND arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv)
        GROUP BY ts
    )
SELECT buckets.ts AS ts,
       pct.p95_ms AS p95_ms,
       pct.p95_lower_ms AS p95_lower_ms,
       pct.n AS samples,
       excl.excluded_count AS excluded_count,
       maint.maintenance_seconds AS maintenance_seconds
FROM buckets
LEFT JOIN pct ON pct.ts = buckets.ts
LEFT JOIN excl ON excl.ts = buckets.ts
LEFT JOIN maint ON maint.ts = buckets.ts
ORDER BY ts, p95_ms;

-- === SERIES tile=error-rate-maint ===
-- Error lines per bucket, maintenance excluded (MAINTENANCE 3), all namespaces together.
WITH
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM krateo_maintenance_windows
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv,
    buckets AS (
        SELECT toDateTime(b) AS ts,
               greatest(toDateTime64(b, 9), {start:DateTime64(9)}) AS lo,
               least(toDateTime64(b + toUInt32({step:UInt32}), 9), {end:DateTime64(9)}) AS hi
        FROM (SELECT arrayJoin(range(intDiv(toUInt32(toUnixTimestamp({start:DateTime64(9)})), toUInt32({step:UInt32})) * toUInt32({step:UInt32}),
                                     toUInt32(toUnixTimestamp({end:DateTime64(9)})) + toUInt32({step:UInt32}),
                                     toUInt32({step:UInt32}))) AS b)
        WHERE hi > lo
    ),
    maint AS (
        SELECT ts, intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z)) / 1e9 AS maintenance_seconds
        FROM (SELECT ts, greatest(lo, x.1) AS a, least(hi, x.2) AS z FROM buckets ARRAY JOIN iv AS x)
        WHERE z > a
        GROUP BY ts
    ),
    agg AS (
        SELECT toDateTime(toStartOfInterval(Timestamp, INTERVAL {step:UInt32} SECOND)) AS ts,
               countIf(NOT arrayExists(x -> Timestamp >= x.1 AND Timestamp < x.2, iv) AND SeverityNumber >= 17) AS errors,
               countIf(NOT arrayExists(x -> Timestamp >= x.1 AND Timestamp < x.2, iv)) AS total_lines,
               countIf(arrayExists(x -> Timestamp >= x.1 AND Timestamp < x.2, iv)) AS excluded_records
        FROM otel_logs
        WHERE ResourceAttributes['telemetry.source'] != 'k8s-events'
  AND ServiceName NOT IN ('krateo-observability', 'krateo-alert-troubleshooter', 'krateo-alert-provider', 'incident-controller', 'incident-provider', 'krateo-clickstack', 'krateo-clickstack-clickhouse-clickhouse', 'krateo-clickstack-keeper-keeper', 'krateo-clickstack-mongodb', 'clickhouse-mcp-server', 'clickhouse-operator', 'incident-agent', 'autopilot', 'agentiko', 'kagent', 'repo-mcp-server', 'krateo-budget-evaluator')
          AND Timestamp >= {start:DateTime64(9)} AND Timestamp < {end:DateTime64(9)}
        GROUP BY ts
    )
SELECT buckets.ts AS ts,
       agg.errors AS errors,
       agg.total_lines AS total_lines,
       agg.excluded_records AS excluded_records,
       maint.maintenance_seconds AS maintenance_seconds
FROM buckets
LEFT JOIN agg ON agg.ts = buckets.ts
LEFT JOIN maint ON maint.ts = buckets.ts
ORDER BY ts;
