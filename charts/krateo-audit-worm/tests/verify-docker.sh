#!/usr/bin/env bash
# krateo-audit-worm's real seal.sh and verify.sh against a real ClickHouse in one container, with
# no cluster, so it also runs in CI. tests/e2e-kind.sh covers the Jobs; this covers the chain.
#
#   usage: [SERVER_TZ=Europe/Rome] tests/verify-docker.sh [chart-dir]
#
# Proves verify.sh reports each kind of chain damage, names the seal, and keeps a long chain
# inside activeDeadlineSeconds. It timed out at 264 seals on a production cluster for 5 days.
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
HERE="$(cd "$(dirname "$0")" && pwd)"
# The server the platform runs by default; IMAGE=...:24.8.14.39-alpine runs the chart's client version. The scripts run in the server's own container.
IMAGE="${IMAGE:-clickhouse/clickhouse-server:26.10.3.7-alpine}"
NAME="audit-verify-$$"
LONG_CHAIN="${LONG_CHAIN:-5000}"
LIMIT=60
W="$(mktemp -d)"
trap 'docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$W"' EXIT
FAILS=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS+1)); }
expect() { if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (got '$1', want '$2')"; fi; }

mkdir -p "$W/scripts"
helm template t "$CHART" --set seal.lagSeconds=0 --show-only templates/configmap-scripts.yaml > "$W/cm.yaml"
python3 - "$W" <<'PY'
import sys, yaml
w = sys.argv[1]
for name, body in yaml.safe_load(open(f"{w}/cm.yaml"))["data"].items():
    open(f"{w}/scripts/{name}", "w").write(body)
PY
docker run -d --name "$NAME" -e TZ="${SERVER_TZ:-UTC}" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 -v "$W/scripts:/scripts:ro" "$IMAGE" >/dev/null
CH() { docker exec -i "$NAME" clickhouse-client --user e2e --password e2e "$@"; }
for _ in $(seq 1 60); do CH -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
WANT_VERSION="${IMAGE##*:}"; WANT_VERSION="${WANT_VERSION%-alpine}"
GOT_VERSION="$(CH -q "SELECT version()" 2>/dev/null | tr -d '\r')"
if [ "$GOT_VERSION" != "$WANT_VERSION" ]; then echo "FAIL  the server says '$GOT_VERSION', the image says '$WANT_VERSION'"; exit 1; fi
echo "server version: $GOT_VERSION"
script() { docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS="${LAG:-0}" "$NAME" sh "/scripts/$1.sh" 2>&1; }
# verify -> "<exit> <status> <problem_seals>"
verify() {
  local out rc; out=$(script verify); rc=$?
  local line; line=$(echo "$out" | grep '"krateo.audit.status"' | tail -1)
  echo "$rc $(echo "$line" | python3 -c 'import json,sys
t=sys.stdin.read().strip()
a=json.loads(t)["attributes"] if t else {}
print(a.get("krateo.audit.status","none"), a.get("krateo.audit.problem_seals",""))' 2>/dev/null)"
}
# the restored-copy mode: verify.sh with AUDIT_VERIFY_RESTORED=true -> "<exit> <status> <service> <problem_seals>"
rverify() {
  local out rc; out=$(docker exec -e AUDIT_VERIFY_RESTORED=true -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh /scripts/verify.sh 2>&1); rc=$?
  local line; line=$(echo "$out" | grep '"krateo.audit.status"' | tail -1)
  echo "$rc $(echo "$line" | python3 -c 'import json,sys
t=sys.stdin.read().strip()
a=json.loads(t)["attributes"] if t else {}
print(a.get("krateo.audit.status","none"), a.get("service.name",""), a.get("krateo.audit.problem_seals","") or "-")' 2>/dev/null)"
}
attr() { script verify | grep -o "\"krateo.audit.$1\":\"[^\"]*\"" | tail -1 | cut -d'"' -f4; }
insert() { CH -q "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number), ' ', toString(rand())), map('a','1'), map('b','2') FROM numbers($1)"; }
restore() { CH -q "TRUNCATE TABLE krateo_audit_seal"; CH -q "INSERT INTO krateo_audit_seal SELECT * FROM good_seal"; }
mutate() { CH -q "ALTER TABLE krateo_audit_seal UPDATE $1 WHERE $2 SETTINGS mutations_sync = 2"; }

CH -q "CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp"

echo "== a clean chain, with an empty window in it =="
expect "$(CH -q "SELECT timezone()")" "${SERVER_TZ:-UTC}" "server time zone"
expect "$(verify)" "0 ok " "before the first seal: ok"
seal() { script seal >"$W/seal.out" || { fail "seal.sh failed"; cat "$W/seal.out"; }; sleep 1.1; }
seal; insert 3; seal; seal; insert 2; seal
expect "$(CH -q "SELECT arrayStringConcat(groupArray(toString(row_count)), ',') FROM (SELECT row_count FROM krateo_audit_seal ORDER BY seal_seq)")" "0,3,0,2" "seals cover 0,3,0,2 rows"
expect "$(verify)" "0 ok " "verify: ok"
expect "$(attr checked_seals)" "4" "4 seals checked"
expect "$(attr head_seal_seq)" "4" "chain head is seal 4"
CH -q "CREATE TABLE good_seal AS krateo_audit_seal"; CH -q "INSERT INTO good_seal SELECT * FROM krateo_audit_seal"

echo "== a restored copy (AUDIT_VERIFY_RESTORED=true) =="
expect "$(rverify)" "0 ok krateo-audit-restore-check -" "restored mode on a clean chain: ok, and the line is not the verifier's"
CH -q "RENAME TABLE krateo_audit_worm_mv TO mv_aside"
expect "$(rverify)" "0 ok krateo-audit-restore-check -" "a restored copy without the mirroring view: ok"
expect "$(verify | cut -d' ' -f1,2)" "1 unprotected" "the default mode on the same data: unchanged, still unprotected"
CH -q "RENAME TABLE mv_aside TO krateo_audit_worm_mv"
expect "$(verify)" "0 ok " "the default mode with the view back: unchanged, ok"

echo "== damage to a seal =="
BAD="repeat('0', 64)"
mutate "segment_hash = $BAD" "seal_seq = 2"
expect "$(verify)" "1 tampered 2:segment" "segment_hash edited"
restore
mutate "seal_hash = $BAD" "seal_seq = 2"
expect "$(verify)" "1 tampered 2:seal 3:linkage" "seal_hash edited: its seal and the next link"
restore
mutate "prev_seal_hash = $BAD" "seal_seq = 3"
expect "$(verify)" "1 tampered 3:seal 3:linkage" "prev_seal_hash edited"
restore
CH -q "ALTER TABLE krateo_audit_seal DELETE WHERE seal_seq = 2 SETTINGS mutations_sync = 2"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "a middle seal deleted"
expect "$(rverify | cut -d' ' -f1,2)" "1 tampered" "restored mode: a middle seal deleted: tampered"
restore
mutate "window_end = window_start" "seal_seq = 2"
expect "$(verify)" "1 tampered 2:segment 2:seal 3:window" "a window narrowed so its rows fall outside it"
restore
END3="(SELECT window_end FROM good_seal WHERE seal_seq = 3)"
END4="(SELECT window_end FROM good_seal WHERE seal_seq = 4)"
mutate "window_end = $END3" "seal_seq = 2"
expect "$(verify)" "1 tampered 3:window" "a window widened over the next, empty one"
restore
mutate "window_end = $END4" "seal_seq = 3"
expect "$(verify)" "1 tampered 4:window" "an empty window widened over rows"
restore
mutate "window_start = toDateTime64(1, 9)" "seal_seq = 3"
expect "$(verify)" "1 tampered 3:window" "an empty window's start moved back over rows"
restore
mutate "window_end = window_start" "seal_seq = 3"
CH -q "INSERT INTO krateo_audit_worm SELECT $END3 - toIntervalMillisecond(1), Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, row_hash FROM krateo_audit_worm LIMIT 1"
expect "$(verify)" "1 tampered 4:window" "a valid row forged into a narrowed window's gap"
CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE ingested_at = $END3 - toIntervalMillisecond(1) SETTINGS mutations_sync = 2"
restore
mutate "seal_hash = 'a|b'" "seal_seq = 4"
expect "$(verify)" "1 tampered 4:hash 4:seal" "a head seal_hash holding the separator"
restore
mutate "seal_hash = concat('a', char(39), 'b')" "seal_seq = 4"
expect "$(verify)" "1 tampered 4:hash 4:seal" "a head seal_hash holding a quote"
restore
LAG=100000 script seal >/dev/null
expect "$(CH -q "SELECT count() FROM krateo_audit_seal")" "4" "seal.lagSeconds raised: no inverted window written"
expect "$(verify)" "0 ok " "seal.lagSeconds raised: still ok"
CH -q "INSERT INTO krateo_audit_seal SELECT * FROM good_seal WHERE seal_seq = 2"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "a seal duplicated"
restore
expect "$(verify)" "0 ok " "restored: ok again"

echo "== damage to a row =="
for WHEN in "toDateTime64('1969-12-31 00:00:00', 9)" "toDateTime64('2200-01-01 00:00:00', 9)"; do
  CH -q "INSERT INTO krateo_audit_worm SELECT $WHEN, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, row_hash FROM krateo_audit_worm LIMIT 1"
  expect "$(verify)" "1 tampered rows_outside_time:1" "a valid row copied outside all time: $WHEN"
  CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE ingested_at = $WHEN SETTINGS mutations_sync = 2"
done
expect "$(verify)" "0 ok " "those rows removed: ok again"
CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE row_hash = (SELECT min(row_hash) FROM krateo_audit_worm) SETTINGS mutations_sync = 2"
expect "$(rverify | cut -d' ' -f1,2)" "1 tampered" "restored mode: one row's content changed (its row_hash left alone): tampered"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "and the default mode agrees"
CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE row_hash = (SELECT min(row_hash) FROM krateo_audit_worm) SETTINGS mutations_sync = 2"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "a sealed row deleted"
expect "$(rverify | cut -d' ' -f1,2)" "1 tampered" "restored mode: a sealed row deleted: tampered"
CH -q "TRUNCATE TABLE krateo_audit_worm"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "every sealed row deleted"
expect "$(rverify | cut -d' ' -f1,2)" "1 tampered" "restored mode: every sealed row deleted: tampered"
CH -q "TRUNCATE TABLE krateo_audit_seal"
expect "$(rverify)" "1 tampered krateo-audit-restore-check no_seals" "restored mode: no seal at all: tampered, no_seals (a restore without seals proves nothing)"
restore

echo "== a query that fails must fail the run =="
CH -q "RENAME TABLE krateo_audit_seal TO seal_aside"
CH -q "CREATE VIEW krateo_audit_seal AS SELECT throwIf(1) AS seal_seq, now64(9) AS window_start, now64(9) AS window_end, '' AS segment_hash, '' AS prev_seal_hash, '' AS seal_hash, now64(9) AS sealed_at"
R=$(verify)
expect "${R#* }" "none " "the chain query errors: no status line, so no false ok"
[ "${R%% *}" != "0" ] && pass "the chain query errors: the Job fails" || fail "the chain query errored and the Job passed"
CH -q "DROP VIEW krateo_audit_seal"; CH -q "RENAME TABLE seal_aside TO krateo_audit_seal"

echo "== an unreachable or failing ClickHouse is an error, never 'does not exist yet' =="
# A query inside a test ([ "$(has T)" != "1" ]) hides its failure from set -e: it reads as an empty
# answer. The scripts must assign every answer first.
grep -nE '\[ +"?\$\((has|CHQ)' "$W/scripts/"*.sh | grep -vE '^[^:]+:[0-9]+: *#' && fail "a query runs inside a test, so its failure reads as an answer" || pass "no query runs inside a test"
noport() { docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9999 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
OUT=$(noport seal); RC=$?
[ "$RC" != "0" ] && pass "seal, ClickHouse unreachable: the Job fails" || fail "seal, ClickHouse unreachable: the Job passed"
echo "$OUT" | grep -q 'NETWORK_ERROR\|Connection refused' && pass "seal, ClickHouse unreachable: the log names the connection error" || fail "seal, ClickHouse unreachable: no connection error in the log ($OUT)"
echo "$OUT" | grep -q 'does not exist yet' && fail "seal, ClickHouse unreachable: reported as a missing table" || pass "seal, ClickHouse unreachable: not reported as a missing table"
echo "$OUT" | grep -q '"krateo.audit.status":"store_unreachable"' && echo "$OUT" | grep -q '"service.name":"krateo-audit-sealer"' && pass "seal, ClickHouse unreachable: its own status, store_unreachable, on the sealer's line" || fail "seal, ClickHouse unreachable: no store_unreachable line ($OUT)"
OUT=$(noport verify); RC=$?
[ "$RC" != "0" ] && pass "verify, ClickHouse unreachable: the Job fails" || fail "verify, ClickHouse unreachable: the Job passed"
LINE=$(echo "$OUT" | grep '"krateo.audit.status"' | tail -1)
echo "$LINE" | grep -q '"krateo.audit.status":"store_unreachable"' && pass "verify, ClickHouse unreachable: its own status, store_unreachable (written without the database), never ok and never a tamper-class status" || fail "verify, ClickHouse unreachable: no store_unreachable line ($OUT)"
echo "$LINE" | grep -q '"service.name":"krateo-audit-verifier"' && pass "verify, ClickHouse unreachable: the line is the verifier's" || fail "verify, ClickHouse unreachable: not the verifier's line"
CH -q "CREATE DATABASE IF NOT EXISTS empty_db"
OUT=$(docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=empty_db -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh /scripts/seal.sh 2>&1); RC=$?
[ "$RC" != "0" ] && echo "$OUT" | grep -q 'does not exist yet' && pass "seal, source table really absent: 'does not exist yet' (control)" || fail "seal, source table really absent: rc=$RC ($OUT)"
CH -q "DROP DATABASE empty_db"

echo "== a long chain inside the deadline =="
CH -q "TRUNCATE TABLE krateo_audit_seal"; CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "DROP TABLE krateo_audit_worm_mv"
CH -q "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', toString(number), map('a','1'), map('b','2') FROM numbers($LONG_CHAIN)"
python3 "$HERE/gen-chain.py" "$LONG_CHAIN" "$NAME"
CH -q "CREATE MATERIALIZED VIEW krateo_audit_worm_mv TO krateo_audit_worm AS SELECT now64(9) AS ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, '' AS row_hash FROM krateo_audit WHERE 0"
S=$(date +%s); R=$(verify); E=$(( $(date +%s) - S ))
expect "$R" "0 ok " "$LONG_CHAIN seals: ok"
expect "$(attr checked_seals)" "$LONG_CHAIN" "all $LONG_CHAIN seals checked"
[ "$E" -le "$LIMIT" ] && pass "$LONG_CHAIN seals in ${E}s (limit ${LIMIT}s)" || fail "$LONG_CHAIN seals took ${E}s (limit ${LIMIT}s)"

echo "== a database password that starts with a dash, and never an argument of the client =="
if grep -n -e '--password' -e '--user' "$W"/scripts/*.sh "$W"/scripts/*.sql 2>/dev/null | grep -v '^[^:]*:[0-9]*: *#' | grep -q .; then fail "a script puts the login on the client's command line"; else pass "no script gives clickhouse-client --user or --password (it reads CLICKHOUSE_USER and CLICKHOUSE_PASSWORD)"; fi
DASH_PW="-dash$(od -An -tx1 -N 6 /dev/urandom | tr -d ' \n')"
CH -q "CREATE USER IF NOT EXISTS dashu IDENTIFIED WITH sha256_password BY '$DASH_PW'" && CH -q "GRANT CURRENT GRANTS ON *.* TO dashu" && pass "a user whose password starts with a dash" || fail "could not create the dash user"
dash_script() { docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=dashu -e "CLICKHOUSE_PASSWORD=$DASH_PW" -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
insert 2; sleep 1.1
dash_script seal >"$W/dash-seal.out"; expect "$?" "0" "seal.sh logs in with a password that starts with a dash"
OUT=$(dash_script verify | grep '"krateo.audit.status"' | tail -1)
case "$OUT" in *'"krateo.audit.status":"ok"'*) pass "verify.sh does too, and says ok" ;; *) fail "verify.sh with a dash password: $(echo "$OUT" | cut -c1-200)" ;; esac
# while a client runs, its command line holds no password: a slow statement is started and the process list read
( docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=dashu -e "CLICKHOUSE_PASSWORD=$DASH_PW" "$NAME" sh -c '. /scripts/lib.sh; CHQ -q "SELECT sleep(3)"' >/dev/null 2>&1 & )
sleep 1
PS=$(docker exec "$NAME" sh -c 'for p in /proc/[0-9]*; do tr "\0" " " < "$p/cmdline" 2>/dev/null; echo; done' | grep clickhouse-client | grep -v "docker exec")
if [ -n "$PS" ] && ! grep -qF -e "$DASH_PW" <<<"$PS"; then pass "the running client's command line does not hold the password"; else fail "process list: $(echo "$PS" | cut -c1-200)"; fi
sleep 3
CH -q "DROP USER IF EXISTS dashu"

echo "== every seal damaged: the line must stay one parseable line =="
CH -q "ALTER TABLE krateo_audit_seal UPDATE seal_hash = '' WHERE 1 SETTINGS mutations_sync = 2"
expect "$(verify | cut -d' ' -f1,2)" "1 tampered" "the status survives"
OUT=$(script verify | grep '"krateo.audit.status"' | tail -1)
[ "${#OUT}" -le 102400 ] && pass "line is ${#OUT} bytes, under the collector's max_log_size" || fail "line is ${#OUT} bytes"
SEALS_NOW=$(CH -q "SELECT count() FROM krateo_audit_seal")
expect "$(attr problem_seal_count)" "$((SEALS_NOW * 3 - 1))" "the count isn't capped (every one of the $SEALS_NOW seals damaged)"

echo
[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all verify checks passed"
