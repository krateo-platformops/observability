-- Near-real-time rating: every usage insert is rated with the price valid at
-- window_start, read from price_periods (ddl/003) at the moment of the insert: a price
-- written just before a usage row applies to it at once, with nothing to reload and no
-- second connection. Historization holds across price changes because the lookup key is
-- the usage period, not now().
--
-- Coverage sentinel: price_list_id is required to be non-empty on ingest, so an empty one
-- means no price period covers window_start. Such rows are written with rated = 0 and
-- cost = NULL (dead-letter, see ddl/007) instead of being silently zero-rated.
--
-- The price is looked up in the periods of the usage row's key, one LEFT JOIN per level; of
-- the periods that cover the window (both bounds inclusive, valid_to_incl = valid_to - 1 s)
-- the one with the latest valid_from wins, so overlapping periods never resurrect an old
-- price. No object of the database holds a credential: the view reads with the rights of
-- the writer of the usage row.
--
-- Usage with source = 'otel' is showback only: it is never priced, whatever the price list
-- holds for its (blueprint, metric). It is written with rated = 0, no price, cost 0 and
-- rating_status 'showback_only' (never NULL, so it is not mistaken for a tariff gap), and
-- the rollups keep its quantity. Every other source is priced as before.
--
-- The same holds for a zero-price tenant (rating.zeroPriceTenants, default sandbox-test: the tenant that blueprint
-- sandbox test runs are metered under): whatever its source, its rows are never priced, never NULL, kept and listed at
-- cost 0 with rating_status 'showback_only', so they never add to any tenant's spend. Pricing is by (blueprint, metric),
-- not by tenant, so a test run of a priced blueprint would otherwise be billed at the normal rate. The list is baked in
-- at creation; a start with another list drops and recreates this view (showback_records is kept, see migrate_016.go),
-- and POST /v1/admin/rerate re-rates a window under the current list.
--
-- Class-aware, most specific first (composition-level showback). The price a window rates at is the first
-- covering period of: (blueprint, metric, class), (blueprint, metric, ''), ('*', metric, class), ('*', metric, '').
-- A usage row with no class looks up class '' at every level, so rows from before the class existed rate as before.
-- Nothing covering at any level is the unpriced sentinel, exactly as before.
--
-- Usage whose source is 'charge' (a Charge of the tenant, written by showback itself) is its own price: the quantity is
-- the amount of the charge in the currency named by the unit, at unit price 1, so a charge needs no price list row.

CREATE MATERIALIZED VIEW IF NOT EXISTS {{database}}.mv_usage_to_showback
TO {{database}}.showback_records
AS
WITH
    toDateTime(window_start) AS ts,
    -- The covering period of each level: of the periods of its key, the one with the latest valid_from among those that cover ts
    -- (both bounds inclusive, valid_to_incl is valid_to - 1 s), or the all-default tuple when none does.
    arrayFirst(p -> p.1 <= ts AND ts <= p.2, arrayReverseSort(p -> p.1, ps1)) AS hit1,
    arrayFirst(p -> p.1 <= ts AND ts <= p.2, arrayReverseSort(p -> p.1, ps2)) AS hit2,
    arrayFirst(p -> p.1 <= ts AND ts <= p.2, arrayReverseSort(p -> p.1, ps3)) AS hit3,
    arrayFirst(p -> p.1 <= ts AND ts <= p.2, arrayReverseSort(p -> p.1, ps4)) AS hit4,
    multiIf(hit1.3 != '', 1, hit2.3 != '', 2, hit3.3 != '', 3, hit4.3 != '', 4, 0) AS price_level,
    multiIf(price_level = 1, hit1, price_level = 2, hit2, price_level = 3, hit3, hit4) AS hit
SELECT
    record_id,
    org,
    tenant,
    blueprint,
    resource_id,
    metric,
    quantity,
    unit,
    multiIf(source = 'otel' OR has(CAST({{zero_price_tenants}}, 'Array(String)'), tenant), '', source = 'charge', 'charge', price_level = 0, '', hit.3) AS price_list_id,
    price_list_id != ''                                                                             AS rated,
    if(rated = 1, if(source = 'charge', 1, hit.4), 0) AS unit_price,
    if(rated = 1, quantity * unit_price, if(source = 'otel' OR has(CAST({{zero_price_tenants}}, 'Array(String)'), tenant), 0, NULL))                                AS cost,
    if(rated = 1, if(source = 'charge', unit, hit.5), '')  AS currency,
    multiIf(source = 'otel' OR has(CAST({{zero_price_tenants}}, 'Array(String)'), tenant), 'showback_only', rated = 1, 'rated', 'unpriced')                         AS rating_status,
    window_start,
    window_end,
    tags,
    now64(3) AS rated_at,
    composition_id,
    blueprint_version,
    class,
    piece_start,
    piece_end,
    piece_epoch,
    piece_lease,
    piece_lease_at
FROM {{database}}.usage_records
LEFT JOIN (SELECT blueprint AS k1b, metric AS k1m, class AS k1c, groupArray((valid_from, valid_to_incl, price_list_id, toFloat64(unit_price), currency)) AS ps1
           FROM {{database}}.price_periods GROUP BY k1b, k1m, k1c) AS l1 ON blueprint = l1.k1b AND metric = l1.k1m AND class = l1.k1c
LEFT JOIN (SELECT blueprint AS k2b, metric AS k2m, groupArray((valid_from, valid_to_incl, price_list_id, toFloat64(unit_price), currency)) AS ps2
           FROM {{database}}.price_periods WHERE class = '' GROUP BY k2b, k2m) AS l2 ON blueprint = l2.k2b AND metric = l2.k2m
LEFT JOIN (SELECT metric AS k3m, class AS k3c, groupArray((valid_from, valid_to_incl, price_list_id, toFloat64(unit_price), currency)) AS ps3
           FROM {{database}}.price_periods WHERE blueprint = '*' GROUP BY k3m, k3c) AS l3 ON metric = l3.k3m AND class = l3.k3c
LEFT JOIN (SELECT metric AS k4m, groupArray((valid_from, valid_to_incl, price_list_id, toFloat64(unit_price), currency)) AS ps4
           FROM {{database}}.price_periods WHERE blueprint = '*' AND class = '' GROUP BY k4m) AS l4 ON metric = l4.k4m
