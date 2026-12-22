-- Versioned price list: one row per (blueprint, metric, class, valid_from) validity period.
-- A price change never mutates history: the open period is closed (valid_to set)
-- and a new period row is inserted. ReplacingMergeTree on updated_at lets the
-- "close the open period" step be a plain re-insert of the same key.
--
-- class is the field mapping of a hashmap price list: '' is the metric's default price, a non-empty
-- class prices usage of that class (for example a database size). blueprint '*' prices a metric for
-- every blueprint. Rating resolves the most specific match first (ddl/006). class is in the
-- sorting key, so two classes with the same valid_from are two rows (migration 017 rebuilds an
-- older price_list, which was keyed without it).
CREATE TABLE IF NOT EXISTS {{database}}.price_list
(
    price_list_id String,
    blueprint     LowCardinality(String),
    metric        LowCardinality(String),
    class         LowCardinality(String) DEFAULT '',
    unit          LowCardinality(String),
    unit_price    Float64,
    currency      LowCardinality(String) DEFAULT 'EUR',
    valid_from    DateTime('UTC'),
    valid_to      DateTime('UTC') DEFAULT toDateTime('2106-02-07 06:28:15', 'UTC'),
    updated_at    DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (blueprint, metric, class, valid_from)
