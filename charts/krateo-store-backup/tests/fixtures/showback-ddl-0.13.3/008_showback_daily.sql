-- Daily rollup (no tag dimension). Plain MergeTree: the refreshable rollup
-- view (ddl/009) atomically REPLACES the whole table on every refresh, so no
-- incremental-merge engine semantics are needed (and none could be trusted:
-- an incremental SummingMergeTree fed per-insert double-counts re-delivered
-- record_ids because the dedup of the source ReplacingMergeTree only happens
-- at merge time, after the insert-time MV already summed the duplicate).
CREATE TABLE IF NOT EXISTS {{database}}.showback_daily
(
    day       Date,
    org       LowCardinality(String),
    tenant    LowCardinality(String),
    blueprint LowCardinality(String),
    metric    LowCardinality(String),
    currency  LowCardinality(String),
    quantity  Float64,
    cost      Float64
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (org, tenant, blueprint, metric, currency, day)
