-- One row per (feed, tenant): the watermark and freshness record. Written by POST /v1/heartbeat.
--   last_observed_at  the newest heartbeat with status 'ok' (a complete successful snapshot, idle ones included); only 'ok'
--                     advances it. The epoch when the feed has never been observed.
--   status            the status of the newest heartbeat: ok | unreachable | unauthorized | forbidden_kind | no_credential | never_observed
--   first_seen_at     when the first heartbeat of any status arrived (a feed that never starts is told by its age)
--   last_window_end   the end of the newest window the derivation completed for the feed (informational)
-- Derivation of a window is gated on last_observed_at >= window end + grace, so a stalled feed never reads as zero.
CREATE TABLE IF NOT EXISTS {{database}}.feed_state
(
    feed             LowCardinality(String),
    tenant           LowCardinality(String),
    last_observed_at DateTime64(3, 'UTC'),
    last_window_end  DateTime64(3, 'UTC'),
    status           LowCardinality(String),
    detail           String,
    first_seen_at    DateTime64(3, 'UTC'),
    updated_at       DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (feed, tenant)
