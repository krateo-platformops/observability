#!/usr/bin/env bash
# update-fixture.sh write | read     Data that an update of krateo-observability must keep, written before it and read back after it.
#
#   write  puts ONE marked row into ClickHouse (table default.update_fixture, made here, none of the chart's) and ONE document into MongoDB
#          (collection update_fixture of database hyperdx), reads both back, notes the number of rows in default.krateo_audit (the table is
#          made from tests/fixtures/krateo_audit.sql with 100 rows if it does not exist: the chart's schema Job does not make it, the audit
#          exporter does), and the uid of every object in tests/fixtures/update-test-uids.txt (and the PersistentVolume of each claim). Everything
#          is noted in a state file (UPDATE_FIXTURE_STATE, default ./update-fixture.state): no login, only what was written.
#   read   asks again and compares with the state file.
#   exit   0  everything is there and unchanged;
#          1  something is missing or different: the row, the document, the table, the row count (fewer; with AUDIT_MAY_GROW=1 only fewer than
#             before counts), an object with another uid or gone, or a login from the cluster's own Secret that the server now refuses;
#          2  not measured: no state file, no cluster, a pod that cannot be asked, a tool missing. A difference found elsewhere in the same run
#             still gives 1: a lost row is a fact, whatever else could not be asked.
#   (only for a test of the test:)  control-delete-row   deletes the ClickHouse row, then `read` must give 1;
#                                   control-restore-row  puts it back from the state file, then `read` must give 0.
#
# Logins: only from the Secrets in the cluster, and never on a command line, in an environment variable of this shell, or in the output.
#   ClickHouse: `default`, from Secret clickhouse-default-password (it is closed to every address but localhost, so the client runs in the server
#   pod, as tests/clickstack-upgrade-kind.py does). The password goes to the client on STDIN, first line, read into the client's own environment.
#   MongoDB: a pod of its own (update-fixture-mongo, image MONGO_IMAGE) with MONGO_URI from Secret mongodb-hyperdx-credentials/uri as an
#   environment variable of THAT pod; mongosh reads it with process.env, so it is on no command line. Never mongosh in the mongod container
#   (its memory limit: an exec there OOM-killed one). The pod is deleted when the script ends.
# Everything printed passes through a filter that hides user:password@ in any URI.
# Needs kubectl on the cluster (KUBECONFIG as usual). NS, CH_POD, CH_CONTAINER, MONGO_IMAGE, UIDS_FILE, AUDIT_DDL, AUDIT_MAY_GROW: see below.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
MODE=${1:-}
NS=${NS:-krateo-system}
CH_POD=${CH_POD:-krateo-clickstack-clickhouse-clickhouse-0-0-0}
CH_CONTAINER=${CH_CONTAINER:-clickhouse-server}
STATE=${UPDATE_FIXTURE_STATE:-$PWD/update-fixture.state}
UIDS_FILE=${UIDS_FILE:-$HERE/fixtures/update-test-uids.txt}
AUDIT_DDL=${AUDIT_DDL:-$HERE/fixtures/krateo_audit.sql}
MONGO_IMAGE=${MONGO_IMAGE:-docker.io/mongo:7.0}
AUDIT_MAY_GROW=${AUDIT_MAY_GROW:-0}   # 1 where a collector writes to krateo_audit meanwhile: the count may only grow
MONGO_POD=update-fixture-mongo

case "$MODE" in write|read|control-delete-row|control-restore-row) ;; *) echo "usage: $0 write|read" >&2; exit 2 ;; esac
command -v kubectl >/dev/null || { echo "not measured: kubectl is not installed"; exit 2; }

TMP=$(mktemp -d); CHERR=$TMP/ch.err; MERR=$TMP/mongo.err
cleanup() { kubectl -n "$NS" delete pod "$MONGO_POD" --ignore-not-found --wait=false >/dev/null 2>&1; rm -rf "$TMP"; }
trap cleanup EXIT

# hides user:password@ in anything printed
scrub() { sed -E 's#://[^/@[:space:]]*@#://***@#g'; }
DIFFS=0; UNK=0
ok()   { echo "ok    $*"; }
diff_() { echo "DIFF  $*" | scrub; DIFFS=$((DIFFS + 1)); }
unk()  { echo "N/A   $*" | scrub; UNK=$((UNK + 1)); }
finish() {
  if [ "$DIFFS" -gt 0 ]; then echo "RESULT: $DIFFS thing(s) missing or different (exit 1)$([ "$UNK" -gt 0 ] && echo "; $UNK not measured")"; exit 1; fi
  if [ "$UNK" -gt 0 ]; then echo "RESULT: $UNK part(s) not measured (exit 2)"; exit 2; fi
  echo "RESULT: all there and unchanged (exit 0)"; exit 0
}

# ---------------------------------------------------------------- logins, from the cluster's Secrets
secret_value() { local o; o=$(kubectl -n "$NS" get secret "$1" -o "jsonpath={.data.$2}" 2>/dev/null) || return 2; [ -n "$o" ] || return 3; printf '%s' "$o" | base64 -d; }
CHPW=""   # a shell variable, not exported; reaches the client only through a pipe
load_chpw() {
  CHPW=$(secret_value clickhouse-default-password password); local rc=$?
  [ $rc -eq 0 ] && [ -n "$CHPW" ] && return 0
  return 1
}

# ---------------------------------------------------------------- ClickHouse
# chq SQL: answer on stdout. 0 ok; 10 the table or database is not there; 12 the server refuses the login of the Secret; 11 could not be asked.
chq() {
  local out rc
  out=$(printf '%s\n%s\n' "$CHPW" "$1" | kubectl -n "$NS" exec -i "$CH_POD" -c "$CH_CONTAINER" -- sh -c \
    'IFS= read -r CLICKHOUSE_PASSWORD; export CLICKHOUSE_PASSWORD; exec clickhouse-client --user default --host 127.0.0.1 --format TSVRaw --multiquery' 2>"$CHERR"); rc=$?
  if [ $rc -eq 0 ]; then printf '%s' "$out"; return 0; fi
  if grep -q -E 'UNKNOWN_TABLE|UNKNOWN_DATABASE|Code: (60|81)\.' "$CHERR"; then return 10; fi
  if grep -q -E 'AUTHENTICATION_FAILED|Authentication failed|Code: (193|194|516)\.' "$CHERR"; then return 12; fi
  return 11
}
ch_err() { head -c 300 "$CHERR" | tr '\n' ' ' | scrub; }

# ---------------------------------------------------------------- MongoDB (a pod of its own)
MONGO_UP=0
mongo_up() {
  [ "$MONGO_UP" = 1 ] && return 0
  kubectl -n "$NS" apply -f - >"$TMP/apply.out" 2>&1 <<EOF || { head -c 300 "$TMP/apply.out" | scrub; return 1; }
apiVersion: v1
kind: Pod
metadata: {name: $MONGO_POD, labels: {app.kubernetes.io/name: update-fixture}}
spec:
  restartPolicy: Never
  terminationGracePeriodSeconds: 0
  activeDeadlineSeconds: 3600
  automountServiceAccountToken: false
  securityContext: {runAsNonRoot: true, runAsUser: 999, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: mongosh
      image: $MONGO_IMAGE
      command: [sleep, "3600"]
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
      resources: {requests: {cpu: 10m, memory: 64Mi}, limits: {memory: 512Mi}}
      env:
        - {name: HOME, value: /tmp}
        - name: MONGO_URI
          valueFrom: {secretKeyRef: {name: mongodb-hyperdx-credentials, key: uri}}
EOF
  kubectl -n "$NS" wait --for=condition=Ready "pod/$MONGO_POD" --timeout=300s >"$TMP/wait.out" 2>&1 || { head -c 300 "$TMP/wait.out" | scrub; return 1; }
  MONGO_UP=1
}
# mongo_js JS: the answer on stdout. 0 ok; 12 the server refuses the login of the Secret; 11 could not be asked.
mongo_js() {
  local out rc
  mongo_up || return 11
  out=$(printf '%s' "$1" | kubectl -n "$NS" exec -i "$MONGO_POD" -c mongosh -- sh -c 'mongosh --nodb --quiet --eval "$(cat)"' 2>"$MERR"); rc=$?
  if [ $rc -eq 0 ]; then printf '%s' "$out"; return 0; fi
  if grep -q -E 'Authentication failed|AuthenticationFailed|code 18|Unauthorized' "$MERR"; then return 12; fi
  return 11
}
mongo_err() { head -c 300 "$MERR" | tr '\n' ' ' | scrub; }
MONGO_OPEN="const c = new Mongo(process.env.MONGO_URI); const col = c.getDB('hyperdx').getCollection('update_fixture');"

# ---------------------------------------------------------------- objects and their uids
# object_uid REF -> uid on stdout; 0 found, 1 not found, 2 could not be asked
object_uid() { local o; o=$(kubectl -n "$NS" get "$1" -o 'jsonpath={.metadata.uid}' --ignore-not-found 2>/dev/null) || return 2; [ -n "$o" ] || return 1; printf '%s' "$o"; }
pv_of_claim() { kubectl -n "$NS" get "$1" -o 'jsonpath={.spec.volumeName}' 2>/dev/null; }
pv_uid() { kubectl get pv "$1" -o 'jsonpath={.metadata.uid}' --ignore-not-found 2>/dev/null; }
list_refs() { grep -v -E '^[[:space:]]*(#|$)' "$UIDS_FILE"; }

mark_check() { [[ "$1" =~ ^[A-Za-z0-9._-]+$ ]]; }

# ================================================================ control modes
if [ "$MODE" = control-delete-row ] || [ "$MODE" = control-restore-row ]; then
  [ -f "$STATE" ] || { echo "not measured: no state file $STATE"; exit 2; }
  load_chpw || { echo "not measured: Secret clickhouse-default-password cannot be read"; exit 2; }
  MARK=$(awk -F'\t' '$1=="MARK"{print $2}' "$STATE"); N=$(awk -F'\t' '$1=="CH_N"{print $2}' "$STATE"); PAYLOAD=$(awk -F'\t' '$1=="CH_PAYLOAD"{print $2}' "$STATE")
  mark_check "$MARK" || { echo "not measured: state file has no usable marker"; exit 2; }
  if [ "$MODE" = control-delete-row ]; then Q="ALTER TABLE default.update_fixture DELETE WHERE id = '$MARK' SETTINGS mutations_sync = 2"
  else Q="INSERT INTO default.update_fixture (id, n, payload) VALUES ('$MARK', $N, '$PAYLOAD')"; fi
  chq "$Q" >/dev/null || { echo "not measured: ClickHouse did not run it: $(ch_err)"; exit 2; }
  echo "done: $MODE"; exit 0
fi

# ================================================================ write
if [ "$MODE" = write ]; then
  [ -f "$UIDS_FILE" ] || { echo "not measured: $UIDS_FILE is missing"; exit 2; }
  load_chpw || { echo "not measured: Secret clickhouse-default-password cannot be read (is krateo-observability installed in $NS?)"; exit 2; }
  MARK="uf-$(date -u +%Y%m%dT%H%M%SZ)-$RANDOM"; N=$((RANDOM * 32768 + RANDOM)); PAYLOAD="update fixture payload $MARK"
  mark_check "$MARK" || exit 2
  # --- ClickHouse: our own table, one row
  chq "CREATE TABLE IF NOT EXISTS default.update_fixture (id String, n UInt64, payload String, written_at DateTime64(3) DEFAULT now64(3)) ENGINE = MergeTree ORDER BY id;
       TRUNCATE TABLE default.update_fixture;
       INSERT INTO default.update_fixture (id, n, payload) VALUES ('$MARK', $N, '$PAYLOAD')" >/dev/null \
    || { echo "not measured: ClickHouse could not write the row: $(ch_err)"; exit 2; }
  ROW=$(chq "SELECT id, n, payload FROM default.update_fixture WHERE id = '$MARK'") || { echo "not measured: ClickHouse could not read the row back"; exit 2; }
  [ "$ROW" = "$(printf '%s\t%s\t%s' "$MARK" "$N" "$PAYLOAD")" ] || { echo "not measured: the row read back is not the row written"; exit 2; }
  ok "ClickHouse: row $MARK written and read back"
  # --- krateo_audit: made from the repo's DDL if missing, then counted
  [ -f "$AUDIT_DDL" ] || { echo "not measured: $AUDIT_DDL is missing"; exit 2; }
  DDL=$(sed -E '1,/CREATE TABLE /s/CREATE TABLE /CREATE TABLE IF NOT EXISTS default./' "$AUDIT_DDL")
  chq "$DDL" >/dev/null || { echo "not measured: krateo_audit could not be made: $(ch_err)"; exit 2; }
  CNT=$(chq "SELECT count() FROM default.krateo_audit") || { echo "not measured: krateo_audit could not be counted"; exit 2; }
  if [ "$CNT" = 0 ]; then
    chq "INSERT INTO default.krateo_audit (Timestamp, ServiceName, Body) SELECT now64(9) - toIntervalSecond(number), 'update-fixture', concat('row ', toString(number)) FROM numbers(100)" >/dev/null \
      || { echo "not measured: krateo_audit could not be filled"; exit 2; }
    CNT=$(chq "SELECT count() FROM default.krateo_audit") || exit 2
  fi
  ok "ClickHouse: default.krateo_audit holds $CNT rows"
  # --- MongoDB: one document
  OUT=$(mongo_js "$MONGO_OPEN col.deleteMany({}); col.insertOne({_id: '$MARK', marker: '$MARK', n: $N, payload: '$PAYLOAD'}, {writeConcern: {w: 'majority', j: true}}); const d = col.findOne({_id: '$MARK'}); print(d ? JSON.stringify(d) : 'NO-DOCUMENT');"); rc=$?
  [ $rc -eq 0 ] || { echo "not measured: MongoDB could not write the document ($rc): $(mongo_err)"; exit 2; }
  DOC=$(printf '%s' "$OUT" | tail -n 1)
  [ "$DOC" != NO-DOCUMENT ] && [ -n "$DOC" ] || { echo "not measured: the MongoDB document is not there after the write"; exit 2; }
  ok "MongoDB: document $MARK written and read back"
  # --- uids
  : >"$TMP/uids"
  while read -r REF; do
    OPT=0; case "$REF" in "~"*) OPT=1; REF=${REF#"~"} ;; esac
    U=$(object_uid "$REF"); rc=$?
    if [ $rc -eq 2 ]; then echo "not measured: the cluster cannot be asked for $REF"; exit 2; fi
    if [ $rc -eq 1 ]; then
      [ $OPT = 1 ] && { echo "note  $REF does not exist, not compared"; continue; }
      echo "not measured: $REF does not exist: the installation is not complete"; exit 2
    fi
    printf 'UID\t%s\t%s\n' "$REF" "$U" >>"$TMP/uids"
    case "$REF" in persistentvolumeclaim/*|pvc/*)
      V=$(pv_of_claim "$REF"); [ -n "$V" ] || { echo "not measured: $REF is bound to no volume"; exit 2; }
      PU=$(pv_uid "$V"); [ -n "$PU" ] || { echo "not measured: volume $V has no uid"; exit 2; }
      printf 'PV\t%s\t%s\t%s\n' "$REF" "$V" "$PU" >>"$TMP/uids" ;;
    esac
  done < <(list_refs)
  ok "$(grep -c '^UID' "$TMP/uids") object uids and $(grep -c '^PV' "$TMP/uids") volume uids noted"
  {
    printf 'MARK\t%s\n' "$MARK"; printf 'CH_N\t%s\n' "$N"; printf 'CH_PAYLOAD\t%s\n' "$PAYLOAD"; printf 'CH_ROW\t%s\n' "$ROW"
    printf 'MONGO_DOC\t%s\n' "$DOC"; printf 'AUDIT_ROWS\t%s\n' "$CNT"; printf 'WROTE_AT\t%s\n' "$(date -u +%FT%TZ)"
    cat "$TMP/uids"
  } >"$STATE.new" && mv "$STATE.new" "$STATE"
  echo "RESULT: written; state in $STATE (exit 0)"; exit 0
fi

# ================================================================ read
[ -f "$STATE" ] || { echo "not measured: no state file $STATE: run write first"; exit 2; }
# the whole rest of the line: a remembered row holds tabs itself
st() { awk -v k="$1" 'index($0, k "\t")==1{print substr($0, length(k)+2)}' "$STATE"; }
MARK=$(st MARK); mark_check "$MARK" || { echo "not measured: the state file has no usable marker"; exit 2; }
echo "state: written $(st WROTE_AT), marker $MARK"

# --- ClickHouse row
if ! load_chpw; then unk "ClickHouse: Secret clickhouse-default-password cannot be read"; else
  ROW=$(chq "SELECT id, n, payload FROM default.update_fixture WHERE id = '$MARK'"); rc=$?
  case $rc in
    0) if [ "$ROW" = "$(st CH_ROW)" ]; then ok "ClickHouse: the row is there and the same"
       elif [ -z "$ROW" ]; then diff_ "ClickHouse: table default.update_fixture exists, the row $MARK is gone"
       else
         WROW=$(st CH_ROW); COLS=""; i=1
         for c in id n payload; do
           [ "$(printf '%s' "$ROW" | cut -f"$i")" = "$(printf '%s' "$WROW" | cut -f"$i")" ] || COLS="$COLS $c"; i=$((i + 1))
         done
         diff_ "ClickHouse: the row differs from what was written, in column(s):${COLS:- (none by name; extra or missing columns)}"
       fi ;;
    10) diff_ "ClickHouse: table default.update_fixture is gone" ;;
    12) diff_ "ClickHouse: the server refuses the login of Secret clickhouse-default-password" ;;
    *) unk "ClickHouse: could not be asked for the row: $(ch_err)" ;;
  esac
  CNT=$(chq "SELECT count() FROM default.krateo_audit"); rc=$?
  WANT=$(st AUDIT_ROWS)
  case $rc in
    0) if [ "$CNT" = "$WANT" ]; then ok "ClickHouse: default.krateo_audit holds $CNT rows, as before"
       elif [ "$AUDIT_MAY_GROW" = 1 ] && [ "$CNT" -gt "$WANT" ]; then ok "ClickHouse: default.krateo_audit holds $CNT rows, $WANT before (it may grow)"
       else diff_ "ClickHouse: default.krateo_audit holds $CNT rows, $WANT before"; fi ;;
    10) diff_ "ClickHouse: table default.krateo_audit is gone" ;;
    12) diff_ "ClickHouse: the server refuses the login of Secret clickhouse-default-password" ;;
    *) unk "ClickHouse: could not be asked for the row count of krateo_audit: $(ch_err)" ;;
  esac
fi

# --- MongoDB document
OUT=$(mongo_js "$MONGO_OPEN const d = col.findOne({_id: '$MARK'}); print(d ? JSON.stringify(d) : 'NO-DOCUMENT');"); rc=$?
case $rc in
  0) DOC=$(printf '%s' "$OUT" | tail -n 1)
     if [ "$DOC" = "$(st MONGO_DOC)" ]; then ok "MongoDB: the document is there and the same"
     elif [ "$DOC" = NO-DOCUMENT ]; then diff_ "MongoDB: the document $MARK is gone"
     else diff_ "MongoDB: the document differs from what was written"; fi ;;
  12) diff_ "MongoDB: the server refuses the login of Secret mongodb-hyperdx-credentials" ;;
  *) unk "MongoDB: could not be asked ($rc): $(mongo_err)" ;;
esac

# --- uids
while IFS=$'\t' read -r K A B C; do
  case "$K" in
    UID) U=$(object_uid "$A"); rc=$?
         if [ $rc -eq 2 ]; then unk "$A: the cluster could not be asked"
         elif [ $rc -eq 1 ]; then diff_ "$A: gone"
         elif [ "$U" = "$B" ]; then ok "$A: same uid"
         else diff_ "$A: another uid (made again): $B -> $U"; fi ;;
    PV)  V=$(pv_of_claim "$A"); PU=$(pv_uid "$V" 2>/dev/null)
         if [ -z "$V" ]; then diff_ "$A: bound to no volume now"
         elif [ "$V" != "$B" ] || [ "$PU" != "$C" ]; then diff_ "$A: bound to another volume now ($B -> $V)"
         else ok "$A: same volume $B, same uid"; fi ;;
  esac
done <"$STATE"
finish
