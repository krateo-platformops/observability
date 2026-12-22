-- Per-tag refreshable rollup: same dedup-aware full-recompute strategy as
-- ddl/009 (FROM ... FINAL, rated = 1, atomic swap into the target).
-- The tags map is exploded per (tag_key, tag_value); records with no tags
-- fall into the empty-key null bucket so untagged spend stays visible.
--
-- Raw retention (migration 015, retention.rawMonths). The raw table is expired after
-- {{raw_months}} months (0 = never), so a plain full recompute would erase every day older than that on the
-- next refresh. Instead a refresh recomputes only the live days (live_from onwards: a day all of
-- whose rows are still inside the retention) from the raw table, and carries every other day over
-- from this table's current content: "days that raw has rows for from live_from on" are replaced,
-- the rest is kept. A retention of 0 (keep raw forever) makes live_from the epoch, i.e. the full recompute.
-- The month count is baked in at creation; a start with another value drops and recreates this view
-- (the target table, so the history, is kept).
CREATE MATERIALIZED VIEW IF NOT EXISTS {{database}}.mv_showback_daily_by_tag
REFRESH EVERY 5 MINUTE
TO {{database}}.showback_daily_by_tag
AS
WITH if({{raw_months}} = 0, toDate('1970-01-02'), toDate(now() - INTERVAL {{raw_months}} MONTH) + 1) AS live_from
SELECT day, org, tenant, blueprint, metric, currency, tag_key, tag_value, quantity, cost
FROM
(
    SELECT
        toDate(window_start) AS day,
        org,
        tenant,
        blueprint,
        metric,
        currency,
        tag.1 AS tag_key,
        tag.2 AS tag_value,
        sum(quantity)             AS quantity,
        sum(assumeNotNull(cost))  AS cost
    FROM {{database}}.showback_rated
    ARRAY JOIN if(empty(tags), [('', '')], arrayZip(mapKeys(tags), mapValues(tags))) AS tag
    WHERE window_start >= toDateTime64(live_from, 3, 'UTC') AND (rated = 1 OR rating_status = 'showback_only')
    GROUP BY day, org, tenant, blueprint, metric, currency, tag_key, tag_value

    UNION ALL

    SELECT day, org, tenant, blueprint, metric, currency, tag_key, tag_value, quantity, cost
    FROM {{database}}.showback_daily_by_tag
    WHERE day NOT IN (SELECT DISTINCT toDate(window_start) FROM {{database}}.showback_records WHERE window_start >= toDateTime64(live_from, 3, 'UTC'))
)
