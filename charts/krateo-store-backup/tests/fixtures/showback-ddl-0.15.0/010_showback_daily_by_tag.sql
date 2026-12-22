-- Daily rollup exploded per tag. Each (tag_key, tag_value) pair is its own
-- partitioning of spend; untagged usage lands in the '' (null-bucket) tag_key.
--
-- IMPORTANT consumer contract: every tag_key is a COMPLETE partitioning of
-- total spend (a record with N tag keys appears under each of its N keys).
-- Summing across DIFFERENT tag_key values multiplies cost by N. Always pin a
-- single tag_key (or group by tag_key) when totalling.
--
-- Plain MergeTree: content is atomically replaced by the refreshable rollup
-- view (ddl/011), see ddl/008 for the rationale.
CREATE TABLE IF NOT EXISTS {{database}}.showback_daily_by_tag
(
    day       Date,
    org       LowCardinality(String),
    tenant    LowCardinality(String),
    blueprint LowCardinality(String),
    metric    LowCardinality(String),
    currency  LowCardinality(String),
    tag_key   LowCardinality(String),
    tag_value String,
    quantity  Float64,
    cost      Float64
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (org, tenant, blueprint, metric, currency, tag_key, tag_value, day)
