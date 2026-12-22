-- The denominator of the unattributed contract: what a feed saw in a window BEFORE classification, written by
-- POST /v1/observed (feed compute | external | llm). See the `unattributed` view (ddl/017) for the numerator.
CREATE TABLE IF NOT EXISTS {{database}}.usage_observed
(
    feed         LowCardinality(String),
    tenant       LowCardinality(String),
    metric       LowCardinality(String),
    window_start DateTime64(3, 'UTC'),
    window_end   DateTime64(3, 'UTC'),
    quantity     Float64,
    unit         LowCardinality(String),
    source       LowCardinality(String),
    ingested_at  DateTime64(3, 'UTC') DEFAULT now64(3),
    -- Start of the piece of the window this row covers (migration 019 adds it to an existing table, appended last, and to its
    -- sorting key; ClickHouse refuses a DEFAULT expression on a column added to the key, so the default is the epoch). The epoch
    -- means "the piece that starts with its window": a window sampled by one process end to end is one row, and so is every row
    -- from before the column existed. When two processes sampled disjoint parts of a window (a rollout), the later piece has its
    -- own start, each posts its part and the parts are SUMMED, never one replacing the other.
    piece_start  DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(window_start)
ORDER BY (feed, tenant, metric, window_start, piece_start)
