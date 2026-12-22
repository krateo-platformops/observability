-- Dead-letter view: usage that no price period covered (rating_status = 'unpriced').
-- Showback-only usage (source 'otel') is unrated by design, not a tariff gap, so it is not here.
-- Operators watch this to detect tariff gaps; fixing them is
-- "add the missing price period, then POST /v1/admin/rerate for the window".
-- It reads showback_records, not showback_rated (the lease-epoch fence, ddl/005b-c) on purpose: it lists the tariff gaps, a fact about the
-- price list that holds whatever the fence does with a piece, and shows the quantity as the writer posted it. A piece the fence rates 0 is
-- still a gap in the price list and still shows here; no money is read from this view.
CREATE VIEW IF NOT EXISTS {{database}}.showback_unrated
AS
SELECT
    record_id,
    org,
    tenant,
    blueprint,
    resource_id,
    metric,
    quantity,
    unit,
    window_start,
    window_end,
    tags,
    rated_at
FROM {{database}}.showback_records FINAL
WHERE rated = 0 AND rating_status != 'showback_only'
