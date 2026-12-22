-- Monthly per-tag view. Same consumer contract as ddl/010: never sum across
-- different tag_key values (each key is a complete partitioning of spend).
CREATE VIEW IF NOT EXISTS {{database}}.showback_monthly_by_tag
AS
SELECT
    toStartOfMonth(day) AS month,
    org,
    tenant,
    blueprint,
    metric,
    currency,
    tag_key,
    tag_value,
    sum(quantity) AS quantity,
    sum(cost)     AS cost
FROM {{database}}.showback_daily_by_tag
GROUP BY month, org, tenant, blueprint, metric, currency, tag_key, tag_value
