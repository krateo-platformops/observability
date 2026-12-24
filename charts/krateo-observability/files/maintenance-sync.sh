#!/bin/sh
# Full-state sync of the declared MaintenanceWindow objects into ClickHouse (templates/maintenance-sync.yaml).
#
# Every pass reads the WHOLE list of the kind from the Kubernetes API (every page, following metadata.continue) and makes the table
# krateo_maintenance_windows say the same:
#   - a window that is present and not stored, or stored differently, gets a new row (the latest row of a uid is its state);
#   - a window that is stored (its latest row not deleted) and no longer present gets a new row with deleted = 1: it stops excluding;
#   - nothing else is written. A pass that finds nothing changed writes nothing, and no pass ever sends DDL (chart_ddl made the table).
# THE LIST MUST HAVE BEEN READ COMPLETELY before anything is marked deleted: an empty list that the API answered is "no window exists";
# a list that failed (a network error, a refusal, a 5xx, a timeout, an answer that is not a MaintenanceWindowList, a failure on any
# page) changes nothing and fails the pass.
# THE KIND NOT SERVED: on a 404 the job asks the API's own discovery (/apis, then /apis/<group>/<version>). If discovery answers and says
# the group, the version or the resource is not served, the kind is absent, which means no window is declared (removing a CRD deletes its
# objects): every stored live window is marked deleted, with one INFO line, and a cluster that never had the kind has nothing stored, so
# nothing happens there (and if the table cannot be read at that moment, the pass exits 0 with one WARN: nothing to do). If discovery itself fails, or contradicts the 404, the pass fails and changes nothing.
# An object that cannot be read exactly (no uid, name or start, an end or a settle that does not parse, a settle over 24 h) is SKIPPED:
# its previously stored row is left as it is (not updated, not marked deleted), every other object is synced, the object is named in a
# WARN line, and the pass exits non-zero at the end so the Job shows the problem. A start or end outside 1970..2200 is CLAMPED to the
# nearest of the two (visibly: a WARN line names the object and the field); a window "until the year 9999" thus ends in 2200.
#
# RETRIES, WITHIN THE SAME PASS: a read of the table, the insert and a page of the list are tried again, with a doubling backoff (2 s, 4 s, ... 16 s),
# when they fail the way a restarting server fails: a ClickHouse connection error (code 209 SOCKET_TIMEOUT, 210 NETWORK_ERROR, connection refused or
# reset, no route, a host that does not resolve), the table not there yet (60 UNKNOWN_TABLE: the schema Job has not made it), or, for the Kubernetes
# list, a connection that could not be made or timed out (no HTTP status came back). Anything else fails at once: an HTTP status from the API (500,
# 401, 403), an answer that is not a list, a certificate from another CA, a refused access, an unreadable object. The retries are bounded by the
# Job's own deadline (MW_DEADLINE_SECONDS, the chart sets it to maintenanceSync.activeDeadlineSeconds, default 120): they stop when the time left,
# less a margin of a sixth of it, cannot hold the next wait, and every attempt is itself cut off before the deadline minus half the margin, so the
# pass ends by itself (exit 1, as before) rather than being killed. A failure that persists is exit 1; a pass that succeeds after a retry is exit 0.
#
# Environment: CH_HOST, CH_PORT (9000), CH_USER, CLICKHOUSE_PASSWORD (read by clickhouse-client), KUBE_API, KUBE_TOKEN_FILE,
# KUBE_CA_FILE (the pod's own, TLS verified strictly against it), KUBE_TIMEOUT (seconds, 20), MW_TABLE (default.krateo_maintenance_windows),
# WORK (a writable dir), MW_DEADLINE_SECONDS (120: the Job's activeDeadlineSeconds), MW_RETRY_BACKOFF (2) and MW_RETRY_BACKOFF_MAX (16): seconds.
set -u
KUBE_API=${KUBE_API:-https://kubernetes.default.svc}
KUBE_TOKEN_FILE=${KUBE_TOKEN_FILE:-/var/run/secrets/kubernetes.io/serviceaccount/token}
KUBE_CA_FILE=${KUBE_CA_FILE:-/var/run/secrets/kubernetes.io/serviceaccount/ca.crt}
KUBE_TIMEOUT=${KUBE_TIMEOUT:-20}
MW_TABLE=${MW_TABLE:-default.krateo_maintenance_windows}
WORK=${WORK:-/work}
GROUP=observability.krateo.io
VERSION=v1alpha1
RESOURCE=maintenancewindows
LIST_PATH=/apis/$GROUP/$VERSION/$RESOURCE
export TMPDIR=$WORK HOME=$WORK TZ=UTC
cd "$WORK" || exit 1
START=$(date +%s)
DEADLINE=${MW_DEADLINE_SECONDS:-120}
MARGIN=$((DEADLINE / 6)); [ "$MARGIN" -lt 3 ] && MARGIN=3
BACKOFF=${MW_RETRY_BACKOFF:-2}
BACKOFF_MAX=${MW_RETRY_BACKOFF_MAX:-16}

log() { printf '{"level":"%s","msg":"%s"%s}\n' "$1" "$2" "${3:+,$3}"; }
# soft_left: seconds until the retries must stop; hard_left: seconds an attempt may still run (never below 1).
soft_left() { echo $((START + DEADLINE - MARGIN - $(date +%s))); }
hard_left() { _h=$((START + DEADLINE - MARGIN / 2 - $(date +%s))); [ "$_h" -lt 1 ] && _h=1; echo "$_h"; }
# ATT: the longest one clickhouse-client call may run: 30 s, and never past the deadline.
ATT() { _a=$(hard_left); [ "$_a" -gt 30 ] && _a=30; echo "$_a"; }
ch() { _a=$(ATT); timeout "$_a" clickhouse-client --connect_timeout=5 --handshake_timeout_ms=5000 --max_execution_time="$_a" --host "$CH_HOST" --port "${CH_PORT:-9000}" --user "$CH_USER" "$@"; }
# errnames ERRFILE: the ClickHouse error codes and names in a client's stderr (it can open with a line that has none).
errnames() { grep -o 'Code: [0-9]*\|([A-Z_0-9]*)' "$1" 2>/dev/null | head -4 | tr '\n' ' '; }
# retryable ERRFILE STATUS: 0 when the failure is a connection error or a table that is not there yet (see the header). A timeout kill (124) is one.
retryable() {
  [ "$2" = "124" ] && return 0
  # A certificate that is not trusted is not a restart: never tried again, whatever else the message says.
  grep -qiE 'SSL Exception|certificate' "$1" 2>/dev/null && return 1
  grep -qE 'Code: (209|210|60|198)[^0-9]|NETWORK_ERROR|SOCKET_TIMEOUT|UNKNOWN_TABLE|DNS_ERROR|Connection refused|Connection reset|Connection timed out|No route to host|Network is unreachable|Temporary failure in name resolution|Name or service not known|Cannot assign requested address|Broken pipe|Host not found' "$1" 2>/dev/null
}
# retry ERRFILE CMD...: run CMD (a function that writes its own stderr to ERRFILE); while it fails retryably and time is left, wait and run it again.
# Returns the status of the last attempt; sets TRIES to the number of attempts.
retry() {
  _err=$1; shift; TRIES=1; _wait=$BACKOFF
  while :; do
    "$@"; _rc=$?
    [ "$_rc" -eq 0 ] && return 0
    retryable "$_err" "$_rc" || return "$_rc"
    _left=$(soft_left)
    if [ "$_left" -le "$_wait" ]; then return "$_rc"; fi
    log warn "the store is not ready, trying again in this pass" "\"attempt\":$TRIES,\"wait_seconds\":$_wait,\"error\":\"$(errnames "$_err")\""
    sleep "$_wait"
    TRIES=$((TRIES + 1)); _wait=$((_wait * 2)); [ "$_wait" -gt "$BACKOFF_MAX" ] && _wait=$BACKOFF_MAX
  done
}
names() { tr -cd '[:alnum:]._,:+\n-' | tr '\n' ',' | sed 's/,$//'; }

TOKEN=$(cat "$KUBE_TOKEN_FILE" 2>/dev/null | tr -d ' \r\n\t')
if [ -z "$TOKEN" ]; then log error "no Kubernetes token"; exit 1; fi
printf '<clickhouse><openSSL><client><caConfig>%s</caConfig><verificationMode>strict</verificationMode><loadDefaultCAFile>false</loadDefaultCAFile></client></openSSL></clickhouse>\n' "$KUBE_CA_FILE" > kube-ch.xml

# kget PATH CONTINUE OUTFILE: one GET of the API (limit 500 and the continue token for a list page; none for discovery). The server
# certificate is verified against the pod's ca.crt, nothing else is trusted. Sets CODE to the HTTP status (0 when none). Nothing ClickHouse
# prints is logged as it is (a mistyped parameter would echo its value): only its HTTP status.
kget() {
  # `timeout` is the hard bound: the client's own receive timeout does not cover an answer that is slow to start on a TLS connection.
  _kt=$KUBE_TIMEOUT; _kh=$(hard_left); [ $((_kt * 2)) -gt "$_kh" ] && _kt=$((_kh / 2)); [ "$_kt" -lt 1 ] && _kt=1
  timeout "$((_kt * 2))" clickhouse local --config-file kube-ch.xml --http_max_tries=1 --http_connection_timeout="$_kt" --http_receive_timeout="$_kt" \
    --param_tok="$TOKEN" --param_api="${KUBE_API%/}" --param_path="$1" --param_cont="$2" --format TSVRaw -q "
    SELECT line FROM url(concat({api:String}, {path:String}, if({path:String} LIKE '%/$RESOURCE', '?limit=500', ''),
                                if({cont:String} = '', '', concat('&continue=', encodeURLComponent({cont:String})))),
                         JSONAsString, 'line String', headers('Authorization' = concat('Bearer ', {tok:String})))" > "$3" 2> kget.err < /dev/null
  _rc=$?
  CODE=$(sed -n 's/.*HTTP status code: \([0-9][0-9]*\).*/\1/p' kget.err | head -1)
  CODE=${CODE:-0}
  return $_rc
}
# retry_kget PATH CONTINUE OUTFILE: kget, retried while the failure is a connection that could not be made or timed out (CODE 0: the API answered nothing).
retry_kget() {
  TRIES=1; _wait=$BACKOFF
  while :; do
    kget "$@"; _rc=$?
    [ "$_rc" -eq 0 ] && return 0
    # An HTTP status means the API answered: not a transport failure, fail at once.
    [ "$CODE" != "0" ] && return "$_rc"
    retryable kget.err "$_rc" || return "$_rc"
    if [ "$(soft_left)" -le "$_wait" ]; then return "$_rc"; fi
    log warn "the Kubernetes API is not reachable, trying again in this pass" "\"attempt\":$TRIES,\"wait_seconds\":$_wait"
    sleep "$_wait"
    TRIES=$((TRIES + 1)); _wait=$((_wait * 2)); [ "$_wait" -gt "$BACKOFF_MAX" ] && _wait=$BACKOFF_MAX
  done
}
jq1() { clickhouse local --structure 'line String' --input-format JSONAsString -q "$1" < "$2" 2>/dev/null; }
fail_get() { log error "$1: nothing was changed" "\"http_status\":$CODE,\"error\":\"$(head -1 kget.err | grep -o 'Code: [0-9]*\|([A-Z_0-9]*)' | tr '\n' ' ')\""; exit 1; }

# kind_absent: 0 = discovery answered and the kind is not served; 1 = discovery says it IS served (a 404 that contradicts it); 2 = discovery failed.
kind_absent() {
  kget /apis "" apis.json || return 2
  [ "$(jq1 "SELECT JSONExtractString(line, 'kind') = 'APIGroupList' AND JSONHas(line, 'groups') FROM table" apis.json)" = "1" ] || return 2
  n=$(jq1 "SELECT count() FROM (SELECT arrayJoin(JSONExtractArrayRaw(line, 'groups')) AS g FROM table)
           WHERE JSONExtractString(g, 'name') = '$GROUP'
             AND has(arrayMap(v -> JSONExtractString(v, 'version'), JSONExtractArrayRaw(g, 'versions')), '$VERSION')" apis.json)
  [ "$n" = "0" ] && return 0
  [ "$n" = "1" ] || return 2
  kget /apis/$GROUP/$VERSION "" res.json || return 2
  [ "$(jq1 "SELECT JSONExtractString(line, 'kind') = 'APIResourceList' AND JSONHas(line, 'resources') FROM table" res.json)" = "1" ] || return 2
  n=$(jq1 "SELECT count() FROM (SELECT arrayJoin(JSONExtractArrayRaw(line, 'resources')) AS r FROM table) WHERE JSONExtractString(r, 'name') = '$RESOURCE'" res.json)
  [ "$n" = "0" ] && return 0
  return 1
}

# A time: the text, clamped to 1970..2200 by its year; NULL when it is not a time.
T() { printf "multiIf(NOT match(%s, '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'), parseDateTime64BestEffortOrNull(%s, 3, 'UTC'), toUInt16OrZero(substring(%s, 1, 4)) >= 2200, CAST(toDateTime64('2200-01-01 00:00:00', 3, 'UTC') AS Nullable(DateTime64(3, 'UTC'))), toUInt16OrZero(substring(%s, 1, 4)) < 1970, CAST(toDateTime64('1970-01-01 00:00:00', 3, 'UTC') AS Nullable(DateTime64(3, 'UTC'))), parseDateTime64BestEffortOrNull(%s, 3, 'UTC'))" "$1" "$1" "$1" "$1" "$1"; }
CLAMPED() { printf "(match(%s, '^[0-9]{4}-[0-9]{2}-[0-9]{2}T') AND (toUInt16OrZero(substring(%s, 1, 4)) >= 2200 OR toUInt16OrZero(substring(%s, 1, 4)) < 1970))" "$1" "$1" "$1"; }

# 1. The list, page by page.
: > present.jsonl
cont=""; page=0; absent=0
while :; do
  page=$((page + 1))
  if [ $page -gt 200 ]; then log error "more than 200 pages: nothing was changed"; exit 1; fi
  if ! retry_kget "$LIST_PATH" "$cont" list.json; then
    if [ "$CODE" = "404" ] && [ $page -eq 1 ]; then
      kind_absent; k=$?
      if [ $k -eq 0 ]; then absent=1; : > present.jsonl; break; fi
      if [ $k -eq 1 ]; then log error "the list answered 404 but discovery says the kind is served: nothing was changed" '"http_status":404'; exit 1; fi
      log error "the list answered 404 and discovery failed: nothing was changed" "\"discovery_status\":$CODE"; exit 1
    fi
    fail_get "the list failed"
  fi
  if [ "$(jq1 "SELECT JSONExtractString(line, 'kind') = 'MaintenanceWindowList' AND JSONHas(line, 'items') FROM table" list.json)" != "1" ]; then
    log error "the answer is not a MaintenanceWindowList: nothing was changed"; exit 1
  fi
  # 2. The objects of this page as rows. `bad` is set on anything that cannot be read exactly. The settle is a Go duration (h, m, s, ms),
  #    default 10m, at most 24 h, stored in whole seconds; `clamped` names the times that were out of range.
  clickhouse local --structure 'line String' --input-format JSONAsString --format JSONEachRow -q "
    SELECT name, uid, start, end, settle_seconds, reason, declared_at, declared_late, toUInt8(bad) AS bad, clamped
    FROM (
      SELECT JSONExtractString(i, 'metadata', 'name') AS name,
             JSONExtractString(i, 'metadata', 'uid') AS uid,
             JSONExtractString(i, 'spec', 'start') AS start_text,
             JSONExtractString(i, 'spec', 'end') AS end_text,
             ifNull($(T start_text), toDateTime64(0, 3, 'UTC')) AS start,
             if(end_text = '', CAST(NULL AS Nullable(DateTime64(3, 'UTC'))), $(T end_text)) AS end,
             JSONExtractString(i, 'spec', 'settle') AS settle_text,
             JSONExtractString(i, 'spec', 'reason') AS reason,
             parseDateTime64BestEffortOrZero(JSONExtractString(i, 'metadata', 'creationTimestamp'), 3, 'UTC') AS declared_at,
             if(JSONHas(i, 'status', 'declaredLate'), JSONExtractBool(i, 'status', 'declaredLate'), declared_at > start) AS declared_late,
             replaceRegexpAll(settle_text, '([0-9]+(\\\\.[0-9]+)?)(ms|h|m|s)', '') AS settle_rest,
             arraySum(x -> toFloat64(x[1]) * multiIf(x[2] = 'h', 3600, x[2] = 'm', 60, x[2] = 's', 1, 0.001),
                      extractAllGroups(settle_text, '([0-9]+(?:\\\\.[0-9]+)?)(ms|h|m|s)')) AS settle_f,
             if(settle_text = '' , 600, if(settle_f > 86400, 0, toUInt32(round(settle_f)))) AS settle_seconds,
             (name = '' OR uid = '' OR start_text = '' OR isNull($(T start_text))
              OR (end_text != '' AND isNull($(T end_text)))
              OR (settle_text != '' AND settle_text != '0' AND settle_rest != '') OR settle_f > 86400) AS bad,
             arrayStringConcat(arrayFilter(x -> x != '', [if($(CLAMPED start_text), 'start', ''), if($(CLAMPED end_text), 'end', '')]), '+') AS clamped
      FROM (SELECT arrayJoin(JSONExtractArrayRaw(line, 'items')) AS i FROM table)
    )" < list.json >> present.jsonl 2> present.err
  if [ $? -ne 0 ]; then log error "the list could not be read: nothing was changed"; exit 1; fi
  # An unreadable continue token must not read as "no more pages": the pass fails and nothing is marked deleted.
  if ! cont=$(jq1 "SELECT JSONExtractString(line, 'metadata', 'continue') FROM table" list.json); then
    log error "the continue token of the list could not be read: nothing was changed"; exit 1
  fi
  [ -z "$cont" ] && break
done
present=$(grep -c '"bad":0' present.jsonl)
bad_names=$(grep '"bad":1' present.jsonl | sed -n 's/.*"name":"\([^"]*\)".*/\1/p' | names)
clamp_names=$(grep -v '"clamped":""' present.jsonl | sed -n 's/.*"name":"\([^"]*\)".*"clamped":"\([^"]*\)".*/\1:\2/p' | names)
[ -n "$clamp_names" ] && log warn "a start or end outside 1970..2200 was clamped" "\"objects\":\"$clamp_names\""
[ $absent -eq 1 ] && log info "the MaintenanceWindow kind is not served on this cluster (discovery says so): no window is declared"

# 3. The stored state: the latest row of every uid.
read_stored() { ch --query "SELECT * FROM $MW_TABLE ORDER BY uid, synced_at DESC LIMIT 1 BY uid FORMAT JSONEachRow" > stored.jsonl 2> stored.err; }
if ! retry stored.err read_stored; then
  why=$(errnames stored.err)
  # The kind is confirmed not served: there is nothing to write and nothing this pass could do, so a store that is not ready yet (an upgrade
  # before the user or the table exists, ClickHouse down) is not a failure; the next pass reconciles. Where the kind IS served it is one.
  if [ $absent -eq 1 ]; then
    log warn "the table could not be read and the kind is not served, so there is nothing to do: nothing was changed, the next pass reconciles" "\"error\":\"$why\""
    exit 0
  fi
  log error "the table could not be read (it is made by the schema applier): retrying next run" "\"attempts\":$TRIES,\"error\":\"$why\""
  exit 1
fi

# 4. The difference: new rows for what is new or changed (readable objects only), deleted rows for what is gone from the list (an object
#    that is in the list but unreadable keeps its stored row). A new row's synced_at is after every stored one.
clickhouse local --format JSONEachRow -q "
  WITH a AS (SELECT * FROM file('present.jsonl', JSONEachRow,
               'name String, uid String, start DateTime64(3), end Nullable(DateTime64(3)), settle_seconds UInt32, reason String, declared_at DateTime64(3), declared_late Bool, bad UInt8, clamped String')),
       p AS (SELECT * FROM a WHERE NOT bad),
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
  FROM s WHERE NOT deleted AND uid NOT IN (SELECT uid FROM a)" > diff.jsonl 2> diff.err
if [ $? -ne 0 ]; then log error "the difference could not be computed: nothing was changed"; exit 1; fi
rows=$(wc -l < diff.jsonl | tr -d ' ')
if [ "$rows" -gt 0 ]; then
  # 5. One INSERT of every new row (one part: the rows of a pass land together).
  insert_rows() { ch --query "INSERT INTO $MW_TABLE FORMAT JSONEachRow" < diff.jsonl 2> insert.err; }
  if ! retry insert.err insert_rows; then
    log error "the insert failed" "\"attempts\":$TRIES,\"error\":\"$(errnames insert.err)\""
    exit 1
  fi
  deleted=$(grep -c '"deleted":1' diff.jsonl)
  log info "synced" "\"windows\":$present,\"rows_written\":$rows,\"marked_deleted\":$deleted"
else
  log info "in sync: nothing to write" "\"windows\":$present"
fi
if [ -n "$bad_names" ]; then
  log error "objects that cannot be read exactly were skipped, their stored state is unchanged" "\"objects\":\"$bad_names\""
  exit 1
fi
exit 0
