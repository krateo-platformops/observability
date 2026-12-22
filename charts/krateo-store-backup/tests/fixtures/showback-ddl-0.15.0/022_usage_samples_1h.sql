-- Hourly rollup of usage_samples_1m: per hour the number of minutes seen, their sum, their peak and the newest minute's value. Written by
-- showback's rollup loop from the raw table (an INSERT ... SELECT over closed hours), not by a materialized view: a view would add a
-- re-posted minute twice. ReplacingMergeTree, so re-rolling an hour replaces it. Never expired: it is what outlives the raw minutes.
CREATE TABLE IF NOT EXISTS {{database}}.usage_samples_1h
(
    feed           LowCardinality(String),
    tenant         LowCardinality(String),
    composition_id String,
    metric         LowCardinality(String),
    unit           LowCardinality(String),
    hour           DateTime('UTC') CODEC(DoubleDelta, ZSTD(1)),
    minutes        UInt32,
    total          Float64,
    peak           Float64,
    latest         Float64,
    latest_at      DateTime('UTC'),
    rolled_at      DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(rolled_at)
PARTITION BY toYYYYMM(hour)
ORDER BY (tenant, feed, composition_id, metric, hour)
