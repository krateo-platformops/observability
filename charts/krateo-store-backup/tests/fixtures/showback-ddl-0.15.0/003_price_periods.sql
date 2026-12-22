-- Deduplicated, half-open price periods: the single source the rating view
-- (ddl/006) and the derivation of the lifecycle metrics read prices from.
--
-- * FINAL guarantees a reader never sees a superseded period row
--   (price_list is ReplacingMergeTree: closing a period re-inserts its key,
--   and both versions coexist until a background merge).
-- * The stored convention is half-open [valid_from, valid_to): a period ends
--   exactly where the next one starts. The readers test both bounds INCLUSIVE,
--   so we expose valid_to - 1 second as the inclusive upper bound; an instant
--   equal to a change boundary then matches only the NEW period (second
--   granularity, documented in the README).
CREATE VIEW IF NOT EXISTS {{database}}.price_periods
AS
SELECT
    blueprint,
    metric,
    class,
    price_list_id,
    unit_price,
    currency,
    valid_from,
    valid_to - INTERVAL 1 SECOND AS valid_to_incl
FROM {{database}}.price_list FINAL
