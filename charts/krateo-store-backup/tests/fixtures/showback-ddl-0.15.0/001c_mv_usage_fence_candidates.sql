-- Feeds fence_candidates (ddl/001b) from every usage row that carries an epoch (a Lease and its tenure).
CREATE MATERIALIZED VIEW IF NOT EXISTS {{database}}.mv_usage_fence_candidates
TO {{database}}.fence_candidates
AS
SELECT
    source, piece_lease, window_start,
    min(toUInt64(piece_lease_at) * 4294967296 + assumeNotNull(piece_epoch)) AS lo,
    max(toUInt64(piece_lease_at) * 4294967296 + assumeNotNull(piece_epoch)) AS hi
FROM {{database}}.usage_records
WHERE piece_epoch IS NOT NULL AND piece_lease != ''
GROUP BY source, piece_lease, window_start
