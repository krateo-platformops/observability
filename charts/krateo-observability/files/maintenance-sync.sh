#!/bin/sh
# Full-state sync of the declared MaintenanceWindow objects into ClickHouse (templates/maintenance-sync.yaml).
#
# Every pass reads the WHOLE list of the kind from the Kubernetes API and makes the table krateo_maintenance_windows say the same:
#   - a window that is present and not stored, or stored differently, gets a new row (the latest row of a uid is its state);
#   - a window that is stored (its latest row not deleted) and no longer present gets a new row with deleted = 1: it stops excluding;
#   - nothing else is written. A pass that finds nothing changed writes nothing, and no pass ever sends DDL (chart_ddl made the table).
# THE LIST MUST HAVE SUCCEEDED before anything is marked deleted: an empty list that the API answered is "no window exists"; a list
# that failed (a network error, a refusal, a 5xx, an answer that is not a MaintenanceWindowList) changes nothing and fails the pass.
# One answer is a healthy no-op: 404, the kind is not served on this cluster (its CRD is not installed). Nothing is written and the
# pass succeeds; windows stored earlier stay as they were until the kind is served again.
# An object that cannot be read exactly (no uid or start, an end or a settle that does not parse) fails the pass before anything is
# written: a window must not become open, or have another length, because of a typo.
#
# Environment: CH_HOST, CH_PORT (9000), CH_USER, CLICKHOUSE_PASSWORD (read by clickhouse-client), KUBE_API, KUBE_TOKEN_FILE,
# KUBE_CA_FILE (the pod's own, TLS verified strictly against it), MW_TABLE (default.krateo_maintenance_windows), WORK (a writable dir).
set -u
KUBE_API=${KUBE_API:-https://kubernetes.default.svc}
KUBE_TOKEN_FILE=${KUBE_TOKEN_FILE:-/var/run/secrets/kubernetes.io/serviceaccount/token}
KUBE_CA_FILE=${KUBE_CA_FILE:-/var/run/secrets/kubernetes.io/serviceaccount/ca.crt}
MW_TABLE=${MW_TABLE:-default.krateo_maintenance_windows}
WORK=${WORK:-/work}
LIST_PATH=/apis/observability.krateo.io/v1alpha1/maintenancewindows
export TMPDIR=$WORK HOME=$WORK TZ=UTC
cd "$WORK" || exit 1

log() { printf '{"level":"%s","msg":"%s"%s}\n' "$1" "$2" "${3:+,$3}"; }
ch() { clickhouse-client --host "$CH_HOST" --port "${CH_PORT:-9000}" --user "$CH_USER" "$@"; }

TOKEN=$(cat "$KUBE_TOKEN_FILE" 2>/dev/null | tr -d ' \r\n\t')
if [ -z "$TOKEN" ]; then log error "no Kubernetes token"; exit 1; fi

# 1. The list. The server certificate is verified against the pod's ca.crt, nothing else is trusted. Nothing ClickHouse prints is
#    logged as it is (a mistyped parameter would echo its value): only its HTTP status.
printf '<clickhouse><openSSL><client><caConfig>%s</caConfig><verificationMode>strict</verificationMode><loadDefaultCAFile>false</loadDefaultCAFile></client></openSSL></clickhouse>\n' "$KUBE_CA_FILE" > kube-ch.xml
clickhouse local --config-file kube-ch.xml --http_max_tries=1 --http_connection_timeout=20 --http_receive_timeout=20 \
  --param_tok="$TOKEN" --param_api="${KUBE_API%/}" --param_path="$LIST_PATH" --format TSVRaw -q "
  SELECT line FROM url(concat({api:String}, {path:String}), JSONAsString, 'line String',
                       headers('Authorization' = concat('Bearer ', {tok:String})))" > list.json 2> list.err < /dev/null
rc=$?
TOKEN=""
if [ $rc -ne 0 ]; then
  code=$(sed -n 's/.*HTTP status code: \([0-9][0-9]*\).*/\1/p' list.err | head -1)
  if [ "${code:-0}" = "404" ]; then
    log info "the MaintenanceWindow kind is not served on this cluster: nothing to sync, nothing changed" '"http_status":404'
    exit 0
  fi
  log error "the list failed: nothing was changed" "\"http_status\":${code:-0},\"error\":\"$(head -1 list.err | grep -o 'Code: [0-9]*\|([A-Z_0-9]*)' | tr '\n' ' ')\""
  exit 1
fi
ok=$(clickhouse local --structure 'line String' --input-format JSONAsString -q "
  SELECT JSONExtractString(line, 'kind') = 'MaintenanceWindowList' AND JSONHas(line, 'items') FROM table" < list.json 2>/dev/null)
if [ "$ok" != "1" ]; then
  log error "the answer is not a MaintenanceWindowList: nothing was changed"
  exit 1
fi

# 2. The objects as rows. `bad` is set on anything that cannot be read exactly. The settle is a Go duration (h, m, s, ms),
#    default 10m, and is stored in whole seconds.
TS="DateTime64(3, 'UTC')"
clickhouse local --structure 'line String' --input-format JSONAsString --format JSONEachRow -q "
  SELECT name, uid, start, end, settle_seconds, reason, declared_at, declared_late, toUInt8(bad) AS bad
  FROM (
    SELECT JSONExtractString(i, 'metadata', 'name') AS name,
           JSONExtractString(i, 'metadata', 'uid') AS uid,
           parseDateTime64BestEffortOrZero(JSONExtractString(i, 'spec', 'start'), 3, 'UTC') AS start,
           JSONExtractString(i, 'spec', 'end') AS end_text,
           if(end_text = '', CAST(NULL AS Nullable($TS)), parseDateTime64BestEffortOrNull(end_text, 3, 'UTC')) AS end,
           JSONExtractString(i, 'spec', 'settle') AS settle_text,
           JSONExtractString(i, 'spec', 'reason') AS reason,
           parseDateTime64BestEffortOrZero(JSONExtractString(i, 'metadata', 'creationTimestamp'), 3, 'UTC') AS declared_at,
           declared_at > start AS declared_late,
           replaceRegexpAll(settle_text, '([0-9]+(\\\\.[0-9]+)?)(ms|h|m|s)', '') AS settle_rest,
           if(settle_text = '', 600, toUInt32(round(arraySum(x -> toFloat64(x[1]) * multiIf(x[2] = 'h', 3600, x[2] = 'm', 60, x[2] = 's', 1, 0.001),
                    extractAllGroups(settle_text, '([0-9]+(?:\\\\.[0-9]+)?)(ms|h|m|s)'))))) AS settle_seconds,
           (name = '' OR uid = '' OR JSONExtractString(i, 'spec', 'start') = '' OR start = toDateTime64(0, 3, 'UTC')
            OR (end_text != '' AND end IS NULL) OR settle_rest != '') AS bad
    FROM (SELECT arrayJoin(JSONExtractArrayRaw(line, 'items')) AS i FROM table)
  )" < list.json > present.jsonl 2> present.err
if [ $? -ne 0 ]; then log error "the list could not be read: nothing was changed"; exit 1; fi
bad=$(grep -c '"bad":1' present.jsonl)
if [ "$bad" -ne 0 ]; then
  log error "an object cannot be read exactly (name, uid, start, end or settle): nothing was changed" "\"objects\":$bad"
  exit 1
fi
present=$(wc -l < present.jsonl | tr -d ' ')

# 3. The stored state: the latest row of every uid.
if ! ch --query "SELECT * FROM $MW_TABLE ORDER BY uid, synced_at DESC LIMIT 1 BY uid FORMAT JSONEachRow" > stored.jsonl 2> stored.err; then
  log error "the table could not be read (it is made by the schema applier): retrying next run" "\"error\":\"$(head -1 stored.err | grep -o 'Code: [0-9]*\|([A-Z_0-9]*)' | tr '\n' ' ')\""
  exit 1
fi

# 4. The difference: new rows for what is new or changed, deleted rows for what is gone. A new row's synced_at is after every stored one.
clickhouse local --format JSONEachRow -q "
  WITH p AS (SELECT * FROM file('present.jsonl', JSONEachRow,
               'name String, uid String, start DateTime64(3), end Nullable(DateTime64(3)), settle_seconds UInt32, reason String, declared_at DateTime64(3), declared_late Bool, bad UInt8')),
       s AS (SELECT * FROM file('stored.jsonl', JSONEachRow,
               'name String, uid String, start DateTime64(3), end Nullable(DateTime64(3)), settle_seconds UInt32, reason String, declared_at DateTime64(3), declared_late Bool, deleted Bool, synced_at DateTime64(3)')),
       greatest(now64(3), (SELECT max(synced_at) FROM s) + toIntervalMillisecond(1)) AS at
  SELECT p.name AS name, p.uid AS uid, p.start AS start, p.end AS end, p.settle_seconds AS settle_seconds, p.reason AS reason,
         p.declared_at AS declared_at, p.declared_late AS declared_late, toUInt8(0) AS deleted, at AS synced_at
  FROM p LEFT JOIN s ON s.uid = p.uid
  WHERE s.uid = '' OR s.deleted
     OR s.name != p.name OR s.start != p.start OR ifNull(toString(s.end), 'open') != ifNull(toString(p.end), 'open')
     OR s.settle_seconds != p.settle_seconds OR s.reason != p.reason OR s.declared_at != p.declared_at OR s.declared_late != p.declared_late
  UNION ALL
  SELECT name, uid, start, end, settle_seconds, reason, declared_at, declared_late, toUInt8(1), at
  FROM s WHERE NOT deleted AND uid NOT IN (SELECT uid FROM p)" > diff.jsonl 2> diff.err
if [ $? -ne 0 ]; then log error "the difference could not be computed: nothing was changed"; exit 1; fi
rows=$(wc -l < diff.jsonl | tr -d ' ')
if [ "$rows" -eq 0 ]; then
  log info "in sync: nothing to write" "\"windows\":$present"
  exit 0
fi

# 5. One INSERT of every new row (one part: the rows of a pass land together).
if ! ch --query "INSERT INTO $MW_TABLE FORMAT JSONEachRow" < diff.jsonl 2> insert.err; then
  log error "the insert failed" "\"error\":\"$(head -1 insert.err | grep -o 'Code: [0-9]*\|([A-Z_0-9]*)' | tr '\n' ' ')\""
  exit 1
fi
deleted=$(grep -c '"deleted":1' diff.jsonl)
log info "synced" "\"windows\":$present,\"rows_written\":$rows,\"marked_deleted\":$deleted"
exit 0
