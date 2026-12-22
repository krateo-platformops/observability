-- Monthly rollup as a plain view over the daily rollup: always consistent with
-- daily, no extra storage, cheap because daily is already pre-aggregated.
CREATE VIEW IF NOT EXISTS {{database}}.showback_monthly
AS
SELECT
    toStartOfMonth(day) AS month,
    org,
    tenant,
    blueprint,
    metric,
    currency,
    sum(quantity) AS quantity,
    sum(cost)     AS cost
FROM {{database}}.showback_daily
GROUP BY month, org, tenant, blueprint, metric, currency
