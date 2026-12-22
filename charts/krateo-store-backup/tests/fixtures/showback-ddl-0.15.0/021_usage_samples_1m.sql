-- One-minute utilization samples: what a feed saw in one minute, per tenant, per composition (composition_id '' = the feed's total for the
-- tenant, as usage_observed is for a window) and per metric. A MONITORING series, never a billing one: nothing reads this table to rate,
-- the rating view reads usage_records only, so a window is still priced once per five minutes whatever is stored here.
-- ReplacingMergeTree on ingested_at: a re-post of a minute replaces it (a retry never doubles). The retention TTL
-- (SAMPLES_RETENTION_DAYS) is applied after the DDL pass, idempotently, like the raw retention; the hourly rollup (022) is kept.
CREATE TABLE IF NOT EXISTS {{database}}.usage_samples_1m
(
    feed           LowCardinality(String),
    tenant         LowCardinality(String),
    composition_id String,
    metric         LowCardinality(String),
    unit           LowCardinality(String),
    minute         DateTime('UTC') CODEC(DoubleDelta, ZSTD(1)),
    quantity       Float64 CODEC(Gorilla, ZSTD(1)),
    source         LowCardinality(String),
    ingested_at    DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMMDD(minute)
ORDER BY (tenant, feed, composition_id, metric, minute)
