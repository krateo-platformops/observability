-- The roster: the set of tenants the reader found alive in its latest complete listing. Written by POST /v1/roster, one row, replaced by each
-- newer roster (the version is roster_at, so a roster delivered late never overwrites a newer one).
--   tenants    every tenant alive at roster_at
--   roster_at  when the reader took the listing
-- A (feed, tenant) whose tenant is not in the latest roster is retired: it is no longer expected to report, so it is never stale. Nothing
-- else is derived from the roster; ingested usage is never touched. No row at all = no roster ever received = nothing is retired.
CREATE TABLE IF NOT EXISTS {{database}}.tenant_roster
(
    id         UInt8 DEFAULT 1,
    tenants    Array(String),
    roster_at  DateTime64(3, 'UTC'),
    updated_at DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(roster_at)
ORDER BY id
