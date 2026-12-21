-- One seal's rows, sorted as its segment hash needs (bytewise by row_hash), one line each:
--   <0|1: sha256(pre-image) != row_hash> TAB <row_hash> TAB <the JSON line of the export>
-- The pre-image is the exact string krateo_audit_worm's row_hash was made of, built the way the seal and verify scripts build it, so the
-- two agree to the byte on the same server. A pre-image that is not valid UTF-8 travels as base64 (preimage_b64) instead of being altered.
-- Parameters: worm (the table), seq (the seal's number), ws and we (its window in Unix ns, UTC: ingested_at > ws AND ingested_at <= we).
SELECT
    toString(lower(hex(SHA256(pre))) != row_hash) AS bad,
    row_hash,
    concat('{"seal_seq":', toString({seq:UInt64}), ',"row_hash":"', row_hash, '",',
           if(isValidUTF8(pre), concat('"preimage":', toJSONString(pre)), concat('"preimage_b64":"', base64Encode(pre), '"')), '}') AS line
FROM
(
    SELECT
        row_hash,
        concat(toString(Timestamp), '|', TraceId, '|', SpanId, '|', toString(SeverityText), '|', toString(ServiceName), '|', Body, '|',
               toString(mapSort(ResourceAttributes)), '|', toString(mapSort(LogAttributes))) AS pre
    FROM {worm:Identifier}
    WHERE ingested_at > fromUnixTimestamp64Nano({ws:Int64}) AND ingested_at <= fromUnixTimestamp64Nano({we:Int64})
)
ORDER BY row_hash
SETTINGS max_bytes_before_external_sort = 500000000
FORMAT TSVRaw;
