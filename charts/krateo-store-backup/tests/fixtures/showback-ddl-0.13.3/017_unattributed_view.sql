-- The unattributed contract: per (feed, tenant, metric, window), what the feed observed minus what was attributed.
-- observed comes from usage_observed (POST /v1/observed); attributed is derived here from the rows the feed produced:
--
--   compute   sum(quantity) of the host-meter usage rows of the window that name a composition
--   external  the number of ledger managed-resources of the metric alive in the window whose composition is a known
--             composition resource (counts are exact)
--   llm       sum(quantity) of the gateway usage rows of the metric in the window, for the tenant; an observed row whose
--             tenant is '*' is the gateway's total across tenants and is compared with the sum over every tenant
--
-- observed is the sum over the pieces of a window (usage_observed.piece_start, migration 019), attributed the sum of the usage rows
-- of the window, whichever pieces they come from.
--
-- unattributed = observed - attributed; the checker (internal/checker) logs a non-zero one, above float noise, with the
-- marker showback.unattributed.nonzero. Read this view with a window filter: it scans what it is asked about.
CREATE VIEW IF NOT EXISTS {{database}}.unattributed
AS
SELECT feed, tenant, metric, window_start, window_end, unit, observed, attributed, observed - attributed AS unattributed
FROM
(
    SELECT o.feed AS feed, o.tenant AS tenant, o.metric AS metric, o.window_start AS window_start, o.window_end AS window_end,
           o.unit AS unit, o.quantity AS observed, ifNull(a.q, 0) AS attributed
    FROM (SELECT feed, tenant, metric, window_start, max(obs_end) AS window_end, any(obs_unit) AS unit, sum(obs_q) AS quantity
         FROM (SELECT feed, tenant, metric, window_start, window_end AS obs_end, unit AS obs_unit, quantity AS obs_q FROM {{database}}.usage_observed FINAL WHERE feed = 'compute')
         GROUP BY feed, tenant, metric, window_start) AS o
    LEFT JOIN
    (
        SELECT tenant, metric, window_start, sum(quantity) AS q
        FROM {{database}}.usage_records FINAL
        WHERE source = 'host-meter' AND composition_id != ''
        GROUP BY tenant, metric, window_start
    ) AS a ON a.tenant = o.tenant AND a.metric = o.metric AND a.window_start = o.window_start

    UNION ALL

    SELECT o.feed, o.tenant, o.metric, o.window_start, o.window_end, o.unit, o.quantity, ifNull(a.q, 0)
    FROM (SELECT feed, tenant, metric, window_start, max(obs_end) AS window_end, any(obs_unit) AS unit, sum(obs_q) AS quantity
         FROM (SELECT feed, tenant, metric, window_start, window_end AS obs_end, unit AS obs_unit, quantity AS obs_q FROM {{database}}.usage_observed FINAL WHERE feed = 'external')
         GROUP BY feed, tenant, metric, window_start) AS o
    LEFT JOIN
    (
        SELECT w.tenant AS tenant, w.metric AS metric, w.window_start AS window_start, toFloat64(uniqExact(r.resource_id)) AS q
        FROM (SELECT DISTINCT tenant, metric, window_start, window_end FROM {{database}}.usage_observed FINAL WHERE feed = 'external') AS w
        INNER JOIN
        (
            SELECT tenant, metric, resource_id, composition_id, revision_start AS s,
                   least(
                       if(next_start = toDateTime64(0, 3, 'UTC'), toDateTime64('2106-01-01 00:00:00', 3, 'UTC'), next_start),
                       ifNull(ended_at, toDateTime64('2106-01-01 00:00:00', 3, 'UTC'))) AS e
            FROM
            (
                SELECT tenant, metric, resource_id, composition_id, revision_start, ended_at,
                       leadInFrame(revision_start) OVER (PARTITION BY tenant, resource_id, metric ORDER BY revision_start ASC ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS next_start
                FROM {{database}}.resource_revisions FINAL
                WHERE type = 'managed-resource'
            )
            WHERE composition_id != ''
        ) AS r ON r.tenant = w.tenant AND r.metric = w.metric
        WHERE r.s < w.window_end AND r.e > w.window_start
          AND r.composition_id IN (SELECT resource_id FROM {{database}}.resource_revisions FINAL WHERE type = 'composition')
        GROUP BY w.tenant, w.metric, w.window_start
    ) AS a ON a.tenant = o.tenant AND a.metric = o.metric AND a.window_start = o.window_start

    UNION ALL

    SELECT o.feed, o.tenant, o.metric, o.window_start, o.window_end, o.unit, o.quantity, ifNull(a.q, 0)
    FROM (SELECT feed, tenant, metric, window_start, max(obs_end) AS window_end, any(obs_unit) AS unit, sum(obs_q) AS quantity
         FROM (SELECT feed, tenant, metric, window_start, window_end AS obs_end, unit AS obs_unit, quantity AS obs_q FROM {{database}}.usage_observed FINAL WHERE feed = 'llm' AND tenant != '*')
         GROUP BY feed, tenant, metric, window_start) AS o
    LEFT JOIN
    (
        SELECT tenant, metric, window_start, sum(quantity) AS q
        FROM {{database}}.usage_records FINAL
        WHERE source = 'gateway'
        GROUP BY tenant, metric, window_start
    ) AS a ON a.tenant = o.tenant AND a.metric = o.metric AND a.window_start = o.window_start

    UNION ALL

    SELECT o.feed, o.tenant, o.metric, o.window_start, o.window_end, o.unit, o.quantity, ifNull(a.q, 0)
    FROM (SELECT feed, tenant, metric, window_start, max(obs_end) AS window_end, any(obs_unit) AS unit, sum(obs_q) AS quantity
         FROM (SELECT feed, tenant, metric, window_start, window_end AS obs_end, unit AS obs_unit, quantity AS obs_q FROM {{database}}.usage_observed FINAL WHERE feed = 'llm' AND tenant = '*')
         GROUP BY feed, tenant, metric, window_start) AS o
    LEFT JOIN
    (
        SELECT metric, window_start, sum(quantity) AS q
        FROM {{database}}.usage_records FINAL
        WHERE source = 'gateway'
        GROUP BY metric, window_start
    ) AS a ON a.metric = o.metric AND a.window_start = o.window_start
)
