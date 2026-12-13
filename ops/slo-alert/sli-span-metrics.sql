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
