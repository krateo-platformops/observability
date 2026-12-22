-- The windows a lease-epoch fence can touch (see ddl/005b): per (source, Lease, window) the lowest and highest piece order that was ever
-- posted, order = piece_lease_at * 2^32 + piece_epoch. One Lease has one holder at a time, whatever it samples, so in a window with ONE order
-- no series can have two, and the fence needs nothing from it; a window with two (a handover) is the only place a fence can act. The key is
-- deliberately coarse (no tenant, no series): this table has one row per Lease per window (thousands, not one per series), so showback_fence
-- finds the handover windows without reading the history, and reads usage_records only for those. It is a superset filter: a re-post by another
-- epoch (same record id, replaced in usage_records) leaves the earlier order here, which at worst names a window the fence then finds has
-- nothing to trim. Filled by mv_usage_fence_candidates (ddl/001c) at insert; expires with the raw retention (migration 015 rule).
CREATE TABLE IF NOT EXISTS {{database}}.fence_candidates
(
    source       String,
    piece_lease  String,
    window_start DateTime64(3, 'UTC'),
    lo           SimpleAggregateFunction(min, UInt64),
    hi           SimpleAggregateFunction(max, UInt64)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(window_start)
ORDER BY (source, piece_lease, window_start)
