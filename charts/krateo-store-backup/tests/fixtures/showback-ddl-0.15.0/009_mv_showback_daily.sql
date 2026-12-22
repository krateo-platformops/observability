-- Dedup-aware daily rollup: a REFRESHABLE materialized view (ClickHouse
-- >= 24.12) that periodically recomputes the whole rollup from the
-- DEDUPLICATED rated table (FINAL) and atomically swaps it into
-- showback_daily.
--
-- Why refreshable instead of an insert-time incremental MV: re-delivery of a
-- record_id inserts a second physical row into showback_records; the
-- ReplacingMergeTree collapses it only at merge time, but an insert-time MV
-- has already summed both copies into the rollup and SummingMergeTree keeps
-- summing forever -> permanent double count. Reading FROM ... FINAL at
-- refresh time sums exactly one (the newest) version of every record_id.
--
-- rated = 1 filter: uncovered usage (dead-letter, ddl/007) must not
-- contribute a fake zero cost to totals. Showback-only usage (source 'otel', cost 0, no
-- currency) is kept: its quantity is the point of showing it.
--
-- Freshness: rollups lag ingest by at most the refresh interval;
-- /v1/admin/rerate forces an immediate out-of-schedule refresh.
--
-- Raw retention (migration 015, retention.rawMonths). The raw table is expired after
-- {{raw_months}} months (0 = never), so a plain full recompute would erase every day older than that on the
-- next refresh. Instead a refresh recomputes only the live days (live_from onwards: a day all of
-- whose rows are still inside the retention) from the raw table, and carries every other day over
-- from this table's current content: "days that raw has rows for from live_from on" are replaced,
-- the rest is kept. A retention of 0 (keep raw forever) makes live_from the epoch, i.e. the full recompute.
-- The month count is baked in at creation; a start with another value drops and recreates this view
-- (the target table, so the history, is kept).
CREATE MATERIALIZED VIEW IF NOT EXISTS {{database}}.mv_showback_daily
REFRESH EVERY 5 MINUTE
TO {{database}}.showback_daily
AS
WITH if({{raw_months}} = 0, toDate('1970-01-02'), toDate(now() - INTERVAL {{raw_months}} MONTH) + 1) AS live_from
SELECT day, org, tenant, blueprint, metric, currency, quantity, cost
FROM
(
    SELECT
        toDate(window_start) AS day,
        org,
        tenant,
        blueprint,
        metric,
        currency,
        sum(quantity)             AS quantity,
        sum(assumeNotNull(cost))  AS cost
    FROM {{database}}.showback_rated
    WHERE window_start >= toDateTime64(live_from, 3, 'UTC') AND (rated = 1 OR rating_status = 'showback_only')
    GROUP BY day, org, tenant, blueprint, metric, currency

    UNION ALL

    SELECT day, org, tenant, blueprint, metric, currency, quantity, cost
    FROM {{database}}.showback_daily
    WHERE day NOT IN (SELECT DISTINCT toDate(window_start) FROM {{database}}.showback_records WHERE window_start >= toDateTime64(live_from, 3, 'UTC'))
)
