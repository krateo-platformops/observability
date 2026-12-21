-- schema.sql of krateo-slo-rollup 0.1.8 as rendered with its default values (the table and the view an existing install has).
-- tests/apply-docker.py creates this state and migrates it with the current apply.sh. Frozen: never edit.
-- One row per (UTC day, service, span name, route, error flag, bucket bounds): that day's
-- total, recomputed whole by each refresh, so the newest computed_at wins. Read it with FINAL.
-- A row is either a call count (bounds empty) or a duration histogram (bounds set), because the
-- two metrics live in two source tables. Bounds are in the key so that buckets from two bucket
-- layouts never land in one row: they can only be summed when their bounds are identical.
CREATE TABLE IF NOT EXISTS krateo_slo_daily
(
    day           Date,
    service       LowCardinality(String),
    span_name     LowCardinality(String),
    route         LowCardinality(String),
    sli_error     Bool,
    bounds        Array(Float64),
    calls         UInt64,
    bucket_counts Array(UInt64),
    computed_at   DateTime
)
ENGINE = ReplacingMergeTree(computed_at)
PARTITION BY toYYYYMM(day)
ORDER BY (day, service, span_name, route, sli_error, bounds)
TTL day + toIntervalDay(40);

-- Refreshable, not insert-triggered: it runs on ClickHouse's scheduler and is not part of any
-- INSERT into the source tables, so its failure cannot fail the exporter's insert. Rows are
-- deltas (AggregationTemporality = 1), each the count for its own interval, so a day is their
-- sum; a cumulative row would be a running total, and is left out rather than summed.
CREATE MATERIALIZED VIEW IF NOT EXISTS krateo_slo_daily_mv
REFRESH EVERY 1 HOUR APPEND TO krateo_slo_daily
AS
SELECT day, service, span_name, route, sli_error, bounds, calls, bucket_counts, now() AS computed_at
FROM
(
    SELECT
        toDate(TimeUnix, 'UTC')                                 AS day,
        ServiceName                                             AS service,
        Attributes['span.name']                                 AS span_name,
        Attributes['http.route']                                AS route,
        Attributes['krateo.sli.error'] = 'true'                 AS sli_error,
        CAST([], 'Array(Float64)')                              AS bounds,
        toUInt64(round(sum(Value)))                             AS calls,
        CAST([], 'Array(UInt64)')                               AS bucket_counts
    FROM otel_metrics_sum
    WHERE MetricName = 'traces.span.metrics.calls'
      AND AggregationTemporality = 1
      AND TimeUnix >= toStartOfDay(now(), 'UTC') - toIntervalDay(5)
    GROUP BY day, service, span_name, route, sli_error
    UNION ALL
    SELECT
        toDate(TimeUnix, 'UTC')                                 AS day,
        ServiceName                                             AS service,
        Attributes['span.name']                                 AS span_name,
        Attributes['http.route']                                AS route,
        Attributes['krateo.sli.error'] = 'true'                 AS sli_error,
        ExplicitBounds                                          AS bounds,
        toUInt64(0)                                             AS calls,
        sumForEach(BucketCounts)                                AS bucket_counts
    FROM otel_metrics_histogram
    WHERE MetricName = 'traces.span.metrics.duration'
      AND AggregationTemporality = 1
      AND TimeUnix >= toStartOfDay(now(), 'UTC') - toIntervalDay(5)
    GROUP BY day, service, span_name, route, sli_error, bounds
);
