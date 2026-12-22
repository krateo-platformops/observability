-- The resource ledger (Gnocchi-style): typed resources with a start, an end and one revision row per change of their
-- attributes. Written by POST /v1/resources; showback derives hourly usage rows from it (internal/derive).
--
-- A change of class or size inserts a new revision row (a new revision_start); closing a resource re-inserts the SAME key
-- (the last revision) with ended_at set, the idiom price_list uses. The end of a revision is not stored: it is the next
-- revision's start, or ended_at, derived at read time. Not partitioned and no TTL (a row per change); raw retention
-- (retention.rawMonths) applies to the usage tables only.
--
--   type            'composition' | 'managed-resource'
--   composition_id  '' = owned by no composition (an unowned object)
--   resource_id     composition: its UID; managed-resource: the object's UID
--   metric          the meter name of a managed-resource; '' for a composition
--   started_at      the object's own creationTimestamp; revision_start is when THIS attribute set became effective
--   ended_estimated 1 when the end was inferred from a later sighting
CREATE TABLE IF NOT EXISTS {{database}}.resource_revisions
(
    tenant            LowCardinality(String),
    org               LowCardinality(String),
    composition_id    String,
    resource_id       String,
    type              LowCardinality(String),
    blueprint         LowCardinality(String),
    blueprint_version LowCardinality(String),
    metric            LowCardinality(String),
    attributes        Map(LowCardinality(String), String),
    quantity          Float64,
    unit              LowCardinality(String),
    started_at        DateTime64(3, 'UTC'),
    ended_at          Nullable(DateTime64(3, 'UTC')),
    ended_estimated   UInt8,
    revision_start    DateTime64(3, 'UTC'),
    source            LowCardinality(String),
    ingested_at       DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY (tenant, composition_id, resource_id, metric, revision_start)
