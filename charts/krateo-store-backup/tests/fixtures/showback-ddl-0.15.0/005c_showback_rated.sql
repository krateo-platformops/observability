-- The rated rows as every reader must see them: showback_records (deduplicated) with the lease-epoch fence applied (ddl/005b), so the
-- quantity and cost of a piece that a newer epoch overlaps are already trimmed. The rollups (ddl/009, 011) and the composition page read
-- this, never showback_records directly; a row of a window with one epoch (every window in steady state) is the stored row, factor 1.
-- cost = quantity x unit_price for a rated row (as the rating view computes it), and the stored cost otherwise (showback-only 0, a tariff
-- gap NULL).
CREATE VIEW IF NOT EXISTS {{database}}.showback_rated
AS
SELECT
    r.record_id AS record_id, r.org AS org, r.tenant AS tenant, r.blueprint AS blueprint, r.resource_id AS resource_id, r.metric AS metric,
    r.quantity * fence_factor AS quantity, r.unit AS unit, r.unit_price AS unit_price,
    if(r.rated = 1, r.quantity * fence_factor * r.unit_price, r.cost) AS cost,
    r.currency AS currency, r.price_list_id AS price_list_id, r.rated AS rated, r.rating_status AS rating_status,
    r.window_start AS window_start, r.window_end AS window_end, r.tags AS tags, r.rated_at AS rated_at,
    r.composition_id AS composition_id, r.blueprint_version AS blueprint_version, r.class AS class,
    r.piece_start AS piece_start, r.piece_end AS piece_end, r.piece_epoch AS piece_epoch, r.piece_lease AS piece_lease, r.piece_lease_at AS piece_lease_at
FROM
(
    SELECT *, if(ifNull(f_id, '') = '', toFloat64(1), ifNull(f_factor, toFloat64(1))) AS fence_factor
    FROM {{database}}.showback_records AS r FINAL
    LEFT JOIN (SELECT record_id AS f_id, factor AS f_factor FROM {{database}}.showback_fence) AS f ON r.record_id = f.f_id
) AS r
