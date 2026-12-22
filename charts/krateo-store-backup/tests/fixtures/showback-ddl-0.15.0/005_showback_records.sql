-- Rated records: usage x price valid in the usage period.
-- ReplacingMergeTree on rated_at so a re-delivery/re-rate of a record_id
-- supersedes older rows. Readers that need exact per-record data must read
-- FINAL (the rollup refresh in ddl/009 and 011 does).
--
-- rated = 0 marks usage with no covering price period: cost is NULL (never a
-- silent zero) and the row is surfaced by the showback_unrated dead-letter
-- view (ddl/007) while being excluded from every rollup.
--
-- rating_status says why: 'rated', 'unpriced' (no covering price period: a tariff gap)
-- or 'showback_only'. Usage whose source is 'otel' (telemetry measured inside the
-- child) is showback only and is NEVER priced: it carries cost 0 and no price, stays
-- in the rollups as quantity, and is not a tariff gap, so it is not in showback_unrated.
CREATE TABLE IF NOT EXISTS {{database}}.showback_records
(
    record_id     String,
    org           LowCardinality(String),
    tenant        LowCardinality(String),
    blueprint     LowCardinality(String),
    resource_id   String,
    metric        LowCardinality(String),
    quantity      Float64,
    unit          LowCardinality(String),
    unit_price    Float64,
    cost          Nullable(Float64),
    currency      LowCardinality(String),
    price_list_id String,
    rated         UInt8,
    rating_status LowCardinality(String) DEFAULT if(rated = 1, 'rated', 'unpriced'),
    window_start  DateTime64(3, 'UTC'),
    window_end    DateTime64(3, 'UTC'),
    tags          Map(LowCardinality(String), String),
    rated_at      DateTime64(3, 'UTC'),
    -- Composition-level showback (see ddl/001): copied from the usage row by the rating view.
    composition_id    String DEFAULT '',
    blueprint_version LowCardinality(String) DEFAULT '',
    class             LowCardinality(String) DEFAULT '',
    -- Pieces (migration 019 adds these to an existing table, appended last). The span of the window this row covers when one process
    -- sampled only part of it (a rollout hands the sampling over). Not in the sorting key, and a field, never a tag. The epoch means
    -- "starts with its window" (piece_start) and "ends with its window" (piece_end): every row from before, and every window one process
    -- covered end to end, reads that. Readers sum rows, so nothing reads these but an operator.
    piece_start       DateTime64(3, 'UTC'),
    piece_end         DateTime64(3, 'UTC'),
    -- The lease epoch of the process that sampled the piece (migration 023, appended last): the Lease's leaseTransitions when it acquired
    -- it. NULL = a writer that sends none (every row from before): rated as it always was. Not in a key. Where two pieces of one window
    -- overlap, the one with the LOWER epoch is trimmed by the overlap when it is rated (internal/store/fence.go, never at insert).
    piece_epoch       Nullable(UInt32),
    -- The Lease the epoch belongs to ("<namespace>/<name>") and the Lease's creation time (Unix seconds); '' and 0 when no epoch is sent.
    -- An epoch is comparable only within one Lease, and a Lease deleted and recreated restarts at 0, so pieces are ordered by
    -- (piece_lease_at, piece_epoch) and only within one piece_lease (internal/store/fence.go).
    piece_lease       String DEFAULT '',
    piece_lease_at    UInt32 DEFAULT 0
)
ENGINE = ReplacingMergeTree(rated_at)
PARTITION BY toYYYYMM(window_start)
ORDER BY (org, tenant, blueprint, metric, resource_id, window_start, record_id)
