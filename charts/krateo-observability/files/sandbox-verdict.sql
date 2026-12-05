-- GET /sandbox-verdict: the sandbox run's verdict, judged from the telemetry rows the host gateway stored.
-- Served by ClickHouse as a predefined_query_handler (clickstack.clickhouse.cluster.spec.settings.extraConfig
-- .http_handlers) for the user sandbox-reader. docs/sandbox-verdict.md is the contract; this file is the one
-- statement, and values.yaml carries it byte for byte (tests/clickstack-render.py compares the two).
--
-- Parameters (ClickHouse parses each one before the query runs; a malformed value is an HTTP error, never a pass):
--   run_id   String                                  the run key (resource attribute krateo.sandbox.run_id)
--   blueprint String                                 the blueprint the rows carry (resource attribute krateo.blueprint, stamped by the host gateway)
--   declared Array(Tuple(String, String, String))    (name, unit, kind), kind in gauge | capacity | counter
--   deadline DateTime('UTC')                          the verdict is decided AT it: `pass` or `fail` from it, `pending` before it
--
-- Always ONE row (a top-level aggregate with no FROM), verdict in pass | fail | pending | invalid_request.
-- The whole window is judged: before the deadline the verdict is always `pending` (never an early `pass`, even when every
-- criterion is already met); from it, `pass` only with no reason, else `fail`.
-- Reads only rows of this run and blueprint in [deadline - 24 hours, deadline + 5 minutes]; an invalid request reads nothing.
-- A metric is declared as <name> and observed as krateo.usage.<name>.
WITH
    -- Input validation, first. Each flag is its own column so the reason can name it.
    v AS (
        SELECT
            ({run_id:String} != '')                                                             AS ok_run,
            ({blueprint:String} != '')                                                          AS ok_blueprint,
            (length({declared:Array(Tuple(String, String, String))}) BETWEEN 1 AND 200)        AS ok_size,
            arrayAll(d -> d.3 IN ('gauge', 'capacity', 'counter'), {declared:Array(Tuple(String, String, String))}) AS ok_kind,
            (abs(toInt64(toUnixTimestamp({deadline:DateTime('UTC')})) - toInt64(toUnixTimestamp(now()))) <= 86400) AS ok_deadline,
            (ok_run AND ok_blueprint AND ok_size AND ok_kind AND ok_deadline)                     AS ok
    ),
    -- What the run emitted under krateo.usage.*: the table family, the metric name, its unit, the datapoint's
    -- krateo.usage.kind. A sum is the family `sum` only when it is delta and monotonic; any other sum is `sum_other`.
    em AS (
        SELECT DISTINCT
            'gauge'                               AS fam,
            substring(MetricName, 14)             AS name,
            MetricUnit                            AS unit,
            Attributes['krateo.usage.kind']       AS kind
        FROM default.otel_metrics_gauge
        WHERE (SELECT ok FROM v)
          AND ResourceAttributes['krateo.blueprint'] = {blueprint:String}
          AND ResourceAttributes['krateo.sandbox.run_id'] = {run_id:String}
          AND TimeUnix >= {deadline:DateTime('UTC')} - INTERVAL 24 HOUR
          AND TimeUnix <= {deadline:DateTime('UTC')} + INTERVAL 5 MINUTE
          AND startsWith(MetricName, 'krateo.usage.')
        UNION ALL
        SELECT DISTINCT
            if(AggregationTemporality = 1 AND IsMonotonic, 'sum', 'sum_other'),
            substring(MetricName, 14),
            MetricUnit,
            Attributes['krateo.usage.kind']
        FROM default.otel_metrics_sum
        WHERE (SELECT ok FROM v)
          AND ResourceAttributes['krateo.blueprint'] = {blueprint:String}
          AND ResourceAttributes['krateo.sandbox.run_id'] = {run_id:String}
          AND TimeUnix >= {deadline:DateTime('UTC')} - INTERVAL 24 HOUR
          AND TimeUnix <= {deadline:DateTime('UTC')} + INTERVAL 5 MINUTE
          AND startsWith(MetricName, 'krateo.usage.')
        UNION ALL
        SELECT DISTINCT
            'histogram',
            substring(MetricName, 14),
            MetricUnit,
            Attributes['krateo.usage.kind']
        FROM default.otel_metrics_histogram
        WHERE (SELECT ok FROM v)
          AND ResourceAttributes['krateo.blueprint'] = {blueprint:String}
          AND ResourceAttributes['krateo.sandbox.run_id'] = {run_id:String}
          AND TimeUnix >= {deadline:DateTime('UTC')} - INTERVAL 24 HOUR
          AND TimeUnix <= {deadline:DateTime('UTC')} + INTERVAL 5 MINUTE
          AND startsWith(MetricName, 'krateo.usage.')
    ),
    -- Counters: per series (metric name and datapoint attributes) the declared interval (resource attribute
    -- krateo.usage.interval, seconds), the largest gap in milliseconds between consecutive points and the time of
    -- the last point in milliseconds.
    gaps AS (
        SELECT
            substring(MetricName, 14)                                                                           AS name,
            toInt64(max(toUInt32OrZero(ResourceAttributes['krateo.usage.interval'])))                           AS iv,
            arrayMax(arrayDifference(arraySort(groupArray(toUnixTimestamp64Milli(TimeUnix)))))                  AS gap_ms,
            toInt64(max(toUnixTimestamp64Milli(TimeUnix)))                                                      AS last_ms
        FROM default.otel_metrics_sum
        WHERE (SELECT ok FROM v)
          AND ResourceAttributes['krateo.blueprint'] = {blueprint:String}
          AND ResourceAttributes['krateo.sandbox.run_id'] = {run_id:String}
          AND TimeUnix >= {deadline:DateTime('UTC')} - INTERVAL 24 HOUR
          AND TimeUnix <= {deadline:DateTime('UTC')} + INTERVAL 5 MINUTE
          AND startsWith(MetricName, 'krateo.usage.')
          AND AggregationTemporality = 1 AND IsMonotonic
        GROUP BY name, Attributes
    ),
    -- Health: the latest value-1 row of krateo.service.health.status per component decides.
    hl AS (
        SELECT
            Attributes['krateo.health.component']                       AS component,
            argMax(Attributes['krateo.health.status'], TimeUnix)        AS status
        FROM default.otel_metrics_gauge
        WHERE (SELECT ok FROM v)
          AND ResourceAttributes['krateo.blueprint'] = {blueprint:String}
          AND ResourceAttributes['krateo.sandbox.run_id'] = {run_id:String}
          AND TimeUnix >= {deadline:DateTime('UTC')} - INTERVAL 24 HOUR
          AND TimeUnix <= {deadline:DateTime('UTC')} + INTERVAL 5 MINUTE
          AND MetricName = 'krateo.service.health.status'
          AND Value = 1
        GROUP BY component
    ),
    {run_id:String}                                                         AS run,
    {blueprint:String}                                                      AS bp,
    {declared:Array(Tuple(String, String, String))}                         AS decl,
    {deadline:DateTime('UTC')}                                              AS dl,
    (SELECT ok FROM v)                                                      AS valid,
    (SELECT groupArray((fam, name, unit, kind)) FROM em)                    AS em_arr,
    (SELECT groupArray((name, iv, gap_ms, last_ms)) FROM gaps)              AS gap_arr,
    (SELECT groupArray((component, status)) FROM hl)                        AS hl_arr,
    arrayMap(x -> x.2, em_arr)                                              AS em_names,
    arrayMap(d -> d.1, decl)                                                AS decl_names,
    -- One list per criterion. kind_mm: a declared gauge or capacity must be a gauge-family row, a counter a delta
    -- monotonic sum, and the row's krateo.usage.kind must equal the declared kind. A declared name seen in any other
    -- family (a counter sent as a gauge, anything in a histogram, a cumulative sum) is a kind mismatch, not missing.
    arrayDistinct(arrayFilter(n -> NOT has(decl_names, n), em_names))       AS undeclared,
    arrayFilter(d -> NOT has(em_names, d.1), decl)                          AS missing,
    arrayFilter(d -> arrayExists(x -> x.2 = d.1 AND x.3 != d.2, em_arr), decl) AS unit_mm,
    arrayFilter(d -> arrayExists(x -> x.2 = d.1
                                      AND (x.1 != if(d.3 = 'counter', 'sum', 'gauge') OR x.4 != d.3), em_arr), decl) AS kind_mm,
    -- A declared counter emits every interval, zero deltas included: a gap above 1.5 intervals between two of its
    -- points is a missed interval (1.5 absorbs timestamp jitter); no krateo.usage.interval is its own reason.
    arrayFilter(d -> d.3 = 'counter' AND arrayExists(g -> g.1 = d.1 AND g.2 = 0, gap_arr), decl)                AS interval_mm,
    arrayFilter(d -> d.3 = 'counter' AND arrayExists(g -> g.1 = d.1 AND g.2 > 0 AND g.3 > g.2 * 1500, gap_arr), decl) AS gap_mm,
    -- A counter keeps emitting up to the last interval before the deadline: a series whose last point is older than
    -- 1.5 intervals before the deadline (an adapter that died mid-run) is counter_stopped. Before the deadline the
    -- reference is now(), so a live run is not accused for the time it has not yet run; from the deadline it is the
    -- deadline itself.
    arrayFilter(d -> d.3 = 'counter' AND arrayExists(g -> g.1 = d.1 AND g.2 > 0
                                      AND g.4 < toInt64(toUnixTimestamp(least(now(), dl))) * 1000 - g.2 * 1500, gap_arr), decl) AS stopped_mm,
    arrayFilter(h -> h.2 != 'OK', hl_arr)                                   AS hl_bad,
    arraySort(r -> (r.2, r.1), arrayConcat(
        arrayMap(n -> CAST((n, 'undeclared_metric'), 'Tuple(metric String, reason String)'), undeclared),
        arrayMap(d -> CAST((d.1, 'declared_missing'), 'Tuple(metric String, reason String)'), missing),
        arrayMap(d -> CAST((d.1, 'unit_mismatch'), 'Tuple(metric String, reason String)'), unit_mm),
        arrayMap(d -> CAST((d.1, 'kind_mismatch'), 'Tuple(metric String, reason String)'), kind_mm),
        arrayMap(d -> CAST((d.1, 'interval_missing'), 'Tuple(metric String, reason String)'), interval_mm),
        arrayMap(d -> CAST((d.1, 'counter_gap'), 'Tuple(metric String, reason String)'), gap_mm),
        arrayMap(d -> CAST((d.1, 'counter_stopped'), 'Tuple(metric String, reason String)'), stopped_mm),
        arrayMap(h -> CAST((h.1, 'health_not_ok'), 'Tuple(metric String, reason String)'), hl_bad),
        arrayMap(i -> CAST(('', 'health_missing'), 'Tuple(metric String, reason String)'), if(length(hl_arr) = 0, [1], []))
    ))                                                                      AS found,
    arraySort(r -> (r.2, r.1), arrayConcat(
        arrayMap(i -> CAST(('', 'run_id_empty'), 'Tuple(metric String, reason String)'), if((SELECT ok_run FROM v), [], [1])),
        arrayMap(i -> CAST(('', 'blueprint_empty'), 'Tuple(metric String, reason String)'), if((SELECT ok_blueprint FROM v), [], [1])),
        arrayMap(i -> CAST(('', 'declared_size_out_of_range'), 'Tuple(metric String, reason String)'), if((SELECT ok_size FROM v), [], [1])),
        arrayMap(d -> CAST((d.1, 'kind_invalid'), 'Tuple(metric String, reason String)'), arrayFilter(d -> d.3 NOT IN ('gauge', 'capacity', 'counter'), decl)),
        arrayMap(i -> CAST(('', 'deadline_out_of_range'), 'Tuple(metric String, reason String)'), if((SELECT ok_deadline FROM v), [], [1]))
    ))                                                                      AS refused,
    if(valid, found, refused)                                               AS why
SELECT
    multiIf(NOT valid, 'invalid_request', now() < dl, 'pending', empty(why), 'pass', 'fail')   AS verdict,
    why                                                                                         AS reasons,
    toUInt32(length(arrayDistinct(em_names)))                                                   AS observed_metrics,
    CAST((toUInt32(length(hl_arr)), arrayMap(h -> h.1, hl_bad)), 'Tuple(components UInt32, not_ok Array(String))') AS health,
    formatDateTime(now(), '%Y-%m-%dT%H:%i:%SZ', 'UTC')                                          AS evaluated_at,
    formatDateTime(dl, '%Y-%m-%dT%H:%i:%SZ', 'UTC')                                             AS deadline,
    run                                                                                         AS run_id,
    bp                                                                                          AS blueprint
FORMAT JSONEachRow
