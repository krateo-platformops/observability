-- Range dictionary over the versioned price list: the temporal lookup used by
-- the rating materialized view (dictGet with the usage window_start selects
-- the price valid at that point in time).
--
-- Sourced from price_periods (deduplicated + half-open, see ddl/003) so a
-- window starting exactly at a price-change instant rates at the NEW price.
-- range_lookup_strategy 'max' is belt-and-braces: if overlapping ranges ever
-- slip in (e.g. a dictionary reload racing a period close), the period with
-- the latest valid_from wins instead of silently resurrecting the old price.
--
-- The dictionary reads price_periods through its OWN connection, so it needs credentials: the
-- ones showback itself is configured with (rendered into the SOURCE clause from the app config).
-- Without them it reads as `default`, which breaks pricing on a ClickHouse that closes that user. CREATE OR REPLACE (not IF NOT EXISTS) so a changed user or a rotated
-- password reaches an existing dictionary on the next start.
--
-- unit_price DEFAULT 0 is never used to rate: the rating MV (ddl/006) checks
-- coverage via the price_list_id sentinel ('' = no period matched) and emits
-- rated = 0 / NULL cost instead of a silent zero-rate.
CREATE OR REPLACE DICTIONARY {{database}}.price_dict
(
    blueprint     String,
    metric        String,
    class         String,
    price_list_id String DEFAULT '',
    unit_price    Float64 DEFAULT 0,
    currency      String DEFAULT '',
    valid_from    DateTime,
    valid_to_incl DateTime
)
PRIMARY KEY blueprint, metric, class
SOURCE(CLICKHOUSE(DB '{{database}}' TABLE 'price_periods'{{source_auth}}))
LIFETIME(MIN 30 MAX 90)
LAYOUT(COMPLEX_KEY_RANGE_HASHED(RANGE_LOOKUP_STRATEGY 'max'))
RANGE(MIN valid_from MAX valid_to_incl)
