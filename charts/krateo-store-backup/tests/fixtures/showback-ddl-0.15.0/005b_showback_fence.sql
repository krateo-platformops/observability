-- Lease-epoch fencing of billing, the factors (migration 023; the rule is in README "Lease epoch").
--
-- Two processes sample a tenant's child one after the other (a rollout hands the sampling over); each posts the span of the window it covered
-- and carries its tenure of the sampling Lease: the Lease's name and creation time, and the epoch (the Lease's leaseTransitions when it took
-- it). The Lease keeps the tenures disjoint under its own timing, but a holder frozen past the lease duration can finish one more poll after
-- its successor took over: then two pieces of one series overlap, and both would be summed. A piece is rated for the part of its span that
-- no piece of a HIGHER tenure of the SAME series and the SAME Lease covers; the newest tenure is rated whole; a piece fully covered is
-- rated 0. Rows without an epoch neither trim nor are trimmed.
--
--   order  = piece_lease_at * 2^32 + piece_epoch      (a recreated Lease restarts its count at 0 but is newer: it orders after the old one)
--   series = org, tenant, source, blueprint, resource_id, metric, composition_id, class   (the parts of the record id: what one meter reads)
--   factor = (the length of the span not covered by a higher order's span) / (the length of the span)     in [0, 1]
--
-- Epochs of different Leases are never compared (the child reader and the sandbox meter hold different Leases and post the same source), and
-- a piece of one series never trims another series. The trim assumes the level was uniform over the piece (a piece is one integral). It is a
-- function of usage_records alone, computed when it is read: never at insert, so the order in which two pieces arrive, a re-post and a re-rate
-- all end in the same value, and nothing is stored that could lag behind. A piece with an empty span (equal after rounding to the
-- millisecond) is never trimmed. usage_records is read only for the (source, Lease, window) keys fence_candidates names as having two orders (the handover windows). The same-order overlap
-- of one series (which must not happen) is not trimmed. Read the fenced rated rows through showback_rated (ddl/005c).
CREATE VIEW IF NOT EXISTS {{database}}.showback_fence
AS
WITH
    r.2 AS ord,
    r.3 AS rs,
    r.4 AS re,
    arrayFilter(x -> x.2 > ord, spans) AS higher,
    arraySort(arrayDistinct(arrayConcat([rs, re], arrayMap(x -> greatest(least(x.3, re), rs), higher), arrayMap(x -> least(greatest(x.4, rs), re), higher)))) AS pts,
    arraySum(arrayMap(i -> if(arrayExists(h -> h.3 <= pts[i] AND h.4 >= pts[i + 1], higher), pts[i + 1] - pts[i], 0), range(1, length(pts)))) AS covered
SELECT tenant, source, window_start, r.1 AS record_id, ord AS epoch_order,
       if(re <= rs, toFloat64(1), if(covered >= re - rs, toFloat64(0), toFloat64(re - rs - covered) / toFloat64(re - rs))) AS factor
FROM
(
    SELECT org, tenant, source, piece_lease, blueprint, resource_id, metric, composition_id, class, window_start, groupArray((record_id, ord, s_ms, e_ms)) AS spans
    FROM
    (
        SELECT org, tenant, source, piece_lease, blueprint, resource_id, metric, composition_id, class, window_start, record_id,
               toUInt64(piece_lease_at) * 4294967296 + assumeNotNull(piece_epoch) AS ord,
               if(toUnixTimestamp64Milli(piece_start) > 0, toUnixTimestamp64Milli(piece_start), toUnixTimestamp64Milli(window_start)) AS s_ms,
               if(toUnixTimestamp64Milli(piece_end) > 0, toUnixTimestamp64Milli(piece_end), toUnixTimestamp64Milli(window_end)) AS e_ms
        FROM {{database}}.usage_records FINAL
        WHERE piece_epoch IS NOT NULL AND piece_lease != ''
          AND (source, piece_lease, window_start) IN
              (SELECT source, piece_lease, window_start
                 FROM {{database}}.fence_candidates
                GROUP BY source, piece_lease, window_start
               HAVING min(lo) < max(hi))
    )
    GROUP BY org, tenant, source, piece_lease, blueprint, resource_id, metric, composition_id, class, window_start
    HAVING uniqExact(ord) > 1
)
ARRAY JOIN spans AS r
