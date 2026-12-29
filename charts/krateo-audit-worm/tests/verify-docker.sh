#!/usr/bin/env bash
# krateo-audit-worm's real seal.sh and verify.sh against a real ClickHouse in one container, with
# no cluster, so it also runs in CI. tests/e2e-kind.sh covers the Jobs; this covers the chain.
#
#   usage: [SERVER_TZ=Europe/Rome] [SEAL_COLUMNS=8] tests/verify-docker.sh [chart-dir]
#   SEAL_COLUMNS=8: the seal table as releases before 0.2.11 made it, without the four more columns; every check below but one then runs over that table
#   ("all three dropped": the sealer makes new, empty tables there, which have all twelve).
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
# A command's whole output is read into a variable first and judged then: a reader at the end of a pipe that stops at its first match (grep -q) can end the
# command before it, and with pipefail the pipe's result is then the command's, not the reader's.
# seek TEXT ERE: 0 = it is there, 1 = it is not, 2 = there is nothing to judge (an empty output) or grep refused the expression.
seek() { [ -n "$1" ] || return 2; grep -qE -e "$2" <<<"$1"; }
# absent TEXT ERE GOOD BAD: passes only for an output that was read and does not hold the text. planted TEXT ERE WHAT: its control, the same search finds the text where it is.
absent() { seek "$1" "$2"; case $? in 1) pass "$3" ;; 0) fail "$4" ;; *) fail "$3: NOT JUDGED, the output is empty or the expression is wrong" ;; esac; }
planted() { if seek "$1" "$2"; then pass "CONTROL the same search finds $3"; else fail "CONTROL the same search does not find $3"; fi; }
expect() { if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (got '$1', want '$2')"; fi; }
# the images: the refusal words and the pins are what they should be, and a wrong digest is refused by the second source (tests/images.py; SKIP when the mirror cannot be reached)
while IFS= read -r _l; do case "$_l" in PASS*) pass "${_l#PASS  }" ;; FAIL*) fail "${_l#FAIL  }" ;; *) echo "$_l" ;; esac; done < <(python3 "$HERE/images.py" selftest; python3 "$HERE/images.py" control)

mkdir -p "$W/scripts"
helm template t "$CHART" --set seal.lagSeconds=0 --show-only templates/configmap-scripts.yaml > "$W/cm.yaml"
python3 - "$W" <<'PY'
import sys, yaml
w = sys.argv[1]
for name, body in yaml.safe_load(open(f"{w}/cm.yaml"))["data"].items():
    open(f"{w}/scripts/{name}", "w").write(body)
PY
python3 "$HERE/images.py" pull "$IMAGE" || { echo "FAIL  the image $IMAGE could not be pulled"; exit 1; }   # one place for the second source (tests/images.py)
docker run -d --name "$NAME" -e TZ="${SERVER_TZ:-UTC}" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 -v "$W/scripts:/scripts:ro" "$IMAGE" >/dev/null
# Every docker exec of this test goes through dx: a time limit, and when it is hit a line that says WHAT hung (the last argument: the query or the script) and what the container
# was running, instead of a job that stays silent until somebody cancels it. No stdin is attached (no -i): nothing here feeds a command through stdin.
dx() { # [docker exec options] CONTAINER COMMAND...
  local rc t="${DX_TIMEOUT:-240}" last="${*: -1}"
  timeout --foreground "$t" docker exec "$@"; rc=$?
  if [ "$rc" = 124 ]; then
    echo "HANG  a docker exec ran longer than ${t}s and was stopped: ...${last: -200}" >&2
    docker top "$NAME" -eo pid,etime,args 2>&1 | cut -c1-200 >&2
  fi
  return "$rc"
}
CH() { dx "$NAME" clickhouse-client --user e2e --password e2e "$@"; }
dx -u 0 "$NAME" sh -c 'mkdir -p /work && chmod 777 /work'   # the verifier leaves a failed query's error text here (CHERR)
for _ in $(seq 1 60); do CH -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
WANT_VERSION="${IMAGE##*:}"; WANT_VERSION="${WANT_VERSION%-alpine}"
GOT_VERSION="$(CH -q "SELECT version()" 2>/dev/null | tr -d '\r')"
if [ "$GOT_VERSION" != "$WANT_VERSION" ]; then echo "FAIL  the server says '$GOT_VERSION', the image says '$WANT_VERSION'"; exit 1; fi
echo "server version: $GOT_VERSION"
script() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS="${LAG:-0}" "$NAME" sh "/scripts/$1.sh" 2>&1; }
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
  local out rc; out=$(dx -e AUDIT_VERIFY_RESTORED=true -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh /scripts/verify.sh 2>&1); rc=$?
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
SEAL_COLUMNS="${SEAL_COLUMNS:-12}"
case "$SEAL_COLUMNS" in 8) RANGE_SQL=verify-chain-range.sql ;; 12) RANGE_SQL=verify-chain-range-2.sql ;; *) echo "FAIL  SEAL_COLUMNS is 8 or 12"; exit 1 ;; esac
if [ "$SEAL_COLUMNS" = 8 ]; then
  dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e "$NAME" sh -c 'set -eu; . /scripts/lib.sh; ensure_schema' || fail "the tables could not be made"
  CH -q "ALTER TABLE krateo_audit_seal DROP COLUMN earlier, DROP COLUMN period_days, DROP COLUMN newest_ns, DROP COLUMN seal_form"
fi
columns_are() { expect "$(CH -q "SELECT count() FROM system.columns WHERE database = currentDatabase() AND table = 'krateo_audit_seal'")" "$SEAL_COLUMNS" "the seal table has $SEAL_COLUMNS columns $1"; }
seal() { script seal >"$W/seal.out" || { fail "seal.sh failed"; cat "$W/seal.out"; }; sleep 1.1; }
seal; insert 3; seal; seal; insert 2; seal
expect "$(CH -q "SELECT arrayStringConcat(groupArray(toString(row_count)), ',') FROM (SELECT row_count FROM krateo_audit_seal ORDER BY seal_seq)")" "0,3,0,2" "seals cover 0,3,0,2 rows"
expect "$(verify)" "0 ok " "verify: ok"
expect "$(attr checked_seals)" "4" "4 seals checked"
expect "$(attr head_seal_seq)" "4" "chain head is seal 4"
columns_are "after the first seals"
CH -q "CREATE TABLE good_seal AS krateo_audit_seal"; CH -q "INSERT INTO good_seal SELECT * FROM krateo_audit_seal"
# A section that swaps a table or a view for something else must put the original back. Every such section ends with `original_back`, and the test STOPS if it is not:
# what comes after would otherwise be built on a stub (a view that mirrors nothing made every later chain empty and every row check vacuous).
MVDEF0=$(CH -q "SHOW CREATE TABLE krateo_audit_worm_mv FORMAT TSVRaw")
# the server writes the source table qualified (FROM default.krateo_audit), so match the table name after FROM, not the bare text
case "$MVDEF0" in *"FROM "*"krateo_audit"*) ;; *) echo "FAIL  could not read the real mirroring view's definition; SHOW CREATE answered: $MVDEF0"; exit 1 ;; esac
original_back() { # SECTION
  local mv eng cnt
  mv=$(CH -q "SHOW CREATE TABLE krateo_audit_worm_mv FORMAT TSVRaw" 2>&1)
  eng=$(CH -q "SELECT engine FROM system.tables WHERE database = currentDatabase() AND name = 'krateo_audit_seal'" 2>&1)
  if [ "$mv" != "$MVDEF0" ]; then echo "FAIL  after '$1' the mirroring view is not the original: the test stops"; exit 1; fi
  case "$eng" in *View*) echo "FAIL  after '$1' the seal table is still a view: the test stops"; exit 1 ;; esac
  # and it mirrors: a marked row written to the source arrives in the worm table, and is removed again
  # one marker per call, removed from BOTH tables afterwards (a probe left in the source would be copied into the worm table by the long chain's rebuild)
  local probe="guard-probe-$RANDOM$RANDOM"
  ins=$(CH -q "INSERT INTO krateo_audit SELECT now64(9), 'guard', 'guard', 'INFO', 'audit', '$probe', map(), map()" 2>&1)
  cnt=$(CH -q "SELECT count() FROM krateo_audit_worm WHERE Body = '$probe'" 2>&1)
  [ "$cnt" = "1" ] || { echo "FAIL  after '$1' a row written to the source does not arrive in the worm table: the test stops (insert said: '$ins'; worm rows with the probe: '$cnt'; source rows with the probe: '$(CH -q "SELECT count() FROM krateo_audit WHERE Body = '$probe'" 2>&1)'; worm rows: '$(CH -q "SELECT count() FROM krateo_audit_worm" 2>&1)'; views: '$(CH -q "SELECT name, engine FROM system.tables WHERE name LIKE 'krateo_audit%' FORMAT CSV" 2>&1 | tr '\n' ' ')')"; exit 1; }
  CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE Body = '$probe' SETTINGS mutations_sync = 2"
  CH -q "ALTER TABLE krateo_audit DELETE WHERE Body = '$probe' SETTINGS mutations_sync = 2"
  pass "after '$1' the original view and table are back and mirroring"
}

echo "== a restored copy (AUDIT_VERIFY_RESTORED=true) =="
expect "$(rverify)" "0 ok krateo-audit-restore-check -" "restored mode on a clean chain: ok, and the line is not the verifier's"
CH -q "RENAME TABLE krateo_audit_worm_mv TO mv_aside"
expect "$(rverify)" "0 ok krateo-audit-restore-check -" "a restored copy without the mirroring view: ok"
expect "$(verify | cut -d' ' -f1,2)" "1 unprotected" "the default mode on the same data: unchanged, still unprotected"
CH -q "RENAME TABLE mv_aside TO krateo_audit_worm_mv"
expect "$(verify)" "0 ok " "the default mode with the view back: unchanged, ok"
original_back "a restored copy"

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
expect "${R#* }" "unreadable " "the chain query errors: the line says unreadable, never ok"
[ "${R%% *}" != "0" ] && pass "the chain query errors: the Job fails" || fail "the chain query errored and the Job passed"
CH -q "DROP VIEW krateo_audit_seal"; CH -q "RENAME TABLE seal_aside TO krateo_audit_seal"
original_back "a query that fails"

echo "== an unreachable or failing ClickHouse is an error, never 'does not exist yet' =="
# A query inside a test ([ "$(has T)" != "1" ]) hides its failure from set -e: it reads as an empty
# answer. The scripts must assign every answer first.
CODE=$(grep -hv '^ *#' "$W/scripts/"*.sh) || CODE=""   # the scripts without their comment lines
absent "$CODE" '\[ +"?\$\((has|CHQ)' "no query runs inside a test" "a query runs inside a test, so its failure reads as an answer"
planted "$CODE"$'\n''if [ "$(has T)" != "1" ]; then' '\[ +"?\$\((has|CHQ)' "a query inside a test"
noport() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9999 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
OUT=$(noport seal); RC=$?
[ "$RC" != "0" ] && pass "seal, ClickHouse unreachable: the Job fails" || fail "seal, ClickHouse unreachable: the Job passed"
seek "$OUT" 'NETWORK_ERROR|Connection refused' && pass "seal, ClickHouse unreachable: the log names the connection error" || fail "seal, ClickHouse unreachable: no connection error in the log ($OUT)"
absent "$OUT" 'does not exist yet' "seal, ClickHouse unreachable: not reported as a missing table" "seal, ClickHouse unreachable: reported as a missing table"   # its control is the absent source table below
seek "$OUT" '"krateo.audit.status":"store_unreachable"' && seek "$OUT" '"service.name":"krateo-audit-sealer"' && pass "seal, ClickHouse unreachable: its own status, store_unreachable, on the sealer's line" || fail "seal, ClickHouse unreachable: no store_unreachable line ($OUT)"
OUT=$(noport verify); RC=$?
[ "$RC" != "0" ] && pass "verify, ClickHouse unreachable: the Job fails" || fail "verify, ClickHouse unreachable: the Job passed"
LINE=$(echo "$OUT" | grep '"krateo.audit.status"' | tail -1)
seek "$LINE" '"krateo.audit.status":"store_unreachable"' && pass "verify, ClickHouse unreachable: its own status, store_unreachable (written without the database), never ok and never a tamper-class status" || fail "verify, ClickHouse unreachable: no store_unreachable line ($OUT)"
seek "$LINE" '"service.name":"krateo-audit-verifier"' && pass "verify, ClickHouse unreachable: the line is the verifier's" || fail "verify, ClickHouse unreachable: not the verifier's line"
CH -q "CREATE DATABASE IF NOT EXISTS empty_db"
OUT=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=empty_db -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh /scripts/seal.sh 2>&1); RC=$?
[ "$RC" != "0" ] && seek "$OUT" 'does not exist yet' && pass "seal, source table really absent: 'does not exist yet' (control)" || fail "seal, source table really absent: rc=$RC ($OUT)"
CH -q "DROP DATABASE empty_db"

echo "== a long chain inside the deadline =="
# the real view (MVDEF0) is replaced by an empty one below and put back before the sections that need rows
CH -q "TRUNCATE TABLE krateo_audit_seal"; CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "DROP TABLE krateo_audit_worm_mv"
CH -q "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', toString(number), map('a','1'), map('b','2') FROM numbers($LONG_CHAIN)"
python3 "$HERE/gen-chain.py" "$LONG_CHAIN" "$NAME"
CH -q "CREATE MATERIALIZED VIEW krateo_audit_worm_mv TO krateo_audit_worm AS SELECT now64(9) AS ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, '' AS row_hash FROM krateo_audit WHERE 0"
S=$(date +%s); R=$(verify); E=$(( $(date +%s) - S ))
expect "$R" "0 ok " "$LONG_CHAIN seals: ok"
expect "$(attr checked_seals)" "$LONG_CHAIN" "all $LONG_CHAIN seals checked"
[ "$E" -le "$LIMIT" ] && pass "$LONG_CHAIN seals in ${E}s (limit ${LIMIT}s)" || fail "$LONG_CHAIN seals took ${E}s (limit ${LIMIT}s)"

echo "== a database password that starts with a dash, and never an argument of the client =="
CODE=$(grep -hv '^ *#' "$W"/scripts/*.sh "$W"/scripts/*.sql) || CODE=""   # a file that cannot be read leaves nothing to judge
absent "$CODE" '--password|--user' "no script gives clickhouse-client --user or --password (it reads CLICKHOUSE_USER and CLICKHOUSE_PASSWORD)" "a script puts the login on the client's command line"
planted "$CODE"$'\n''clickhouse-client --user u --password p' '--password|--user' "a login on the client's command line"
DASH_PW="-dash$(od -An -tx1 -N 6 /dev/urandom | tr -d ' \n')"
CH -q "CREATE USER IF NOT EXISTS dashu IDENTIFIED WITH sha256_password BY '$DASH_PW'" && CH -q "GRANT CURRENT GRANTS ON *.* TO dashu" && pass "a user whose password starts with a dash" || fail "could not create the dash user"
dash_script() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=dashu -e "CLICKHOUSE_PASSWORD=$DASH_PW" -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
insert 2; sleep 1.1
dash_script seal >"$W/dash-seal.out"; expect "$?" "0" "seal.sh logs in with a password that starts with a dash"
OUT=$(dash_script verify | grep '"krateo.audit.status"' | tail -1)
case "$OUT" in *'"krateo.audit.status":"ok"'*) pass "verify.sh does too, and says ok" ;; *) fail "verify.sh with a dash password: $(echo "$OUT" | cut -c1-200)" ;; esac
# while a client runs, its command line holds no password: a slow statement is started and the process list read
( dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=dashu -e "CLICKHOUSE_PASSWORD=$DASH_PW" "$NAME" sh -c '. /scripts/lib.sh; CHQ -q "SELECT sleep(3)"' >/dev/null 2>&1 & )
sleep 1
PS=$(dx "$NAME" sh -c 'for p in /proc/[0-9]*; do tr "\0" " " < "$p/cmdline" 2>/dev/null; echo; done' | grep clickhouse-client | grep -v "docker exec")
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

echo "== the two speeds: batches, a window, and the boundaries between batches =="
# the sections from here on build chains from rows: the mirroring view the long chain replaced by an empty one is the real one again (without it `mini` had no rows at all)
CH -q "DROP TABLE krateo_audit_worm_mv" && CH -q "$MVDEF0" || { echo "FAIL  could not put the mirroring view back: the test stops"; exit 1; }
original_back "the long chain"
# A chain of three seals made by hand, with a row sitting EXACTLY on each window's end and another right after it, so that a boundary between two batches is a boundary of rows too:
#   rows at t1..t6 (one second apart); seals (t0,t2], (t2,t4], (t4,t6]
mini() {
  CH -q "DROP TABLE IF EXISTS six"; CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit_seal"
  insert 6
  CH -q "CREATE TABLE six AS krateo_audit_worm"; CH -q "INSERT INTO six SELECT * FROM krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit_worm"
  # row i sits at 2026-01-01 00:00:0i exactly; 
  CH -q "INSERT INTO krateo_audit_worm SELECT toDateTime64('2026-01-01 00:00:00', 9) + toIntervalSecond(rn), Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, row_hash FROM (SELECT *, row_number() OVER (ORDER BY row_hash) AS rn FROM six)"
  CH -q "DROP TABLE six"
  # three seals by hand: (epoch, t2], (t2, t4], (t4, t6]: the rows t2, t4, t6 sit exactly on a window's end and t3, t5 right after one
  local prev k ws we seg seal
  prev=$(CH -q "SELECT lower(hex(SHA256('krateo-audit-genesis')))")
  for k in 1 2 3; do
    if [ "$k" = 1 ]; then ws="toDateTime64('1970-01-01 00:00:00', 9)"; else ws="toDateTime64('2026-01-01 00:00:0$((2 * k - 2))', 9)"; fi
    we="toDateTime64('2026-01-01 00:00:0$((2 * k))', 9)"
    seg=$(CH -q "SELECT lower(hex(SHA256(arrayStringConcat(arraySort(groupArray(row_hash)), '')))) FROM krateo_audit_worm WHERE ingested_at > $ws AND ingested_at <= $we")
    seal=$(CH -q "SELECT lower(hex(SHA256(concat('$seg', '$prev'))))")
    CH -q "INSERT INTO krateo_audit_seal (seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, seal_hash, sealed_at) VALUES ($k, $ws, $we, 2, '$seg', '$prev', '$seal', now64(9))"
    prev=$seal
  done
}
mini
expect "$(CH -q "SELECT count() FROM krateo_audit_worm")" "6" "the three-seal chain has its six rows (the view is the real one)"
vrun() { # ENV=VALUE... : the verifier with extra settings, the status line's attributes as "<exit> <status> <mode> <checked> <batches> <problems>"
  local out rc; out=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$@" "$NAME" sh /scripts/verify.sh 2>&1); rc=$?
  echo "$rc $(echo "$out" | grep '"krateo.audit.status"' | tail -1 | python3 -c 'import json,sys
t=sys.stdin.read().strip()
a=json.loads(t)["attributes"] if t else {}
print(a.get("krateo.audit.status","none"), a.get("krateo.audit.verify.mode",""), a.get("krateo.audit.checked_seals",""), a.get("krateo.audit.verify.batches",""), a.get("krateo.audit.problem_seals","") or "-")' 2>/dev/null)"
}
mini || fail "could not build the three-seal chain"
expect "$(vrun)" "0 ok full 3 1 -" "full, one batch: ok, 3 seals"
expect "$(vrun -e VERIFY_BATCH_SEALS=1)" "0 ok full 3 3 -" "full in batches of 1: ok, the same 3 seals in 3 batches"
expect "$(vrun -e VERIFY_BATCH_SEALS=2)" "0 ok full 3 2 -" "full in batches of 2: 2 batches"
# the fast window: with a window of 0 hours only the newest seal is read, from the stored hash of the one before it
expect "$(vrun -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=0)" "0 ok fast 1 1 -" "fast with an empty window: the newest seal, from the stored hash before it"
expect "$(vrun -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=1000000)" "0 ok fast 3 1 -" "fast with a window that holds everything: all 3 seals"
# the chain-shorter Alert compares head_seal_seq across lines of BOTH modes: it must mean the newest seal in each, whatever the window or the batches
hseq() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$@" "$NAME" sh /scripts/verify.sh 2>&1 | grep '"krateo.audit.status"' | tail -1 | python3 -c 'import json,sys
print(json.loads(sys.stdin.read())["attributes"].get("krateo.audit.head_seal_seq","none"))' 2>/dev/null; }
expect "$(hseq)" "3" "the full run's head_seal_seq is the newest seal (3)"
expect "$(hseq -e VERIFY_BATCH_SEALS=1)" "3" "...also in batches of 1"
expect "$(hseq -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=0)" "3" "the fast run's head_seal_seq with an empty window is the same newest seal (3)"
expect "$(hseq -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=1000000)" "3" "...and with a window that holds everything"
# a changed OLD row (seal 1's): the hourly (fast) run does not read it, the full run does: this is the claim the README makes
CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE ingested_at = toDateTime64('2026-01-01 00:00:01', 9) SETTINGS mutations_sync = 2"
expect "$(CH -q "SELECT count() FROM krateo_audit_worm WHERE Body = 'edited'")" "1" "the row of seal 1 now reads 'edited' (read back before any check)"
expect "$(vrun -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=0 | cut -d' ' -f1-3)" "0 ok fast" "a changed old row is NOT seen by the fast run (stated in the README)"
expect "$(vrun | cut -d' ' -f1-2)" "1 tampered" "and is seen by the full run"
for B in 1 2; do expect "$(vrun -e VERIFY_BATCH_SEALS=$B | cut -d' ' -f1-2)" "1 tampered" "and by the full run in batches of $B"; done
mini
# a row EXACTLY on the end of a batch's last window (t2, t4), and the one right after it, which belongs to the next batch (t3, t5): each is read by exactly one batch
for T in 2 3 4 5; do
  CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE ingested_at = toDateTime64('2026-01-01 00:00:0$T', 9) SETTINGS mutations_sync = 2"
  expect "$(CH -q "SELECT count() FROM krateo_audit_worm WHERE Body = 'edited'")" "1" "row $T reads 'edited' before the check"
  expect "$(vrun -e VERIFY_BATCH_SEALS=1 | cut -d' ' -f1-2)" "1 tampered" "a changed row at a batch boundary (row $T) is found, batches of 1"
  mini
done
# a seal rewritten consistently at the START of a batch: it recomputes, and links to the stored seal before it, but not to the one the previous batch computed
NEWPREV=$(CH -q "SELECT lower(hex(SHA256('another history')))")
CH -q "ALTER TABLE krateo_audit_seal UPDATE prev_seal_hash = '$NEWPREV', seal_hash = lower(hex(SHA256(concat(segment_hash, '$NEWPREV')))) WHERE seal_seq = 3 SETTINGS mutations_sync = 2"
for B in 1 2 3; do expect "$(vrun -e VERIFY_BATCH_SEALS=$B | cut -d' ' -f1-2)" "1 tampered" "seal 3 rewritten to link elsewhere (consistent in itself): found with batches of $B, whichever batch it opens"; done
# the mutations of this section: each must let the damage through, or the test does not cover the property
# /scripts in the container is the bind mount of $W/scripts, so a change on the host is the change in the container
mutated() { # NAME FILE SED-EXPRESSION...: the script with one property broken (restore_script puts it back). Every expression must change the script by itself.
  local name="$1" f="$2" e; shift 2
  cp "$W/scripts/$f" "$W/orig-$f"
  for e in "$@"; do
    cp "$W/scripts/$f" "$W/before-$f"; sed -i.bak "$e" "$W/scripts/$f"; rm -f "$W/scripts/$f.bak"
    if cmp -s "$W/before-$f" "$W/scripts/$f"; then fail "mutation $name: the sed changed nothing in $f: $e"; restore_script "$f"; return 1; fi
  done
}
restore_script() { cp "$W/orig-$1" "$W/scripts/$1"; }
# the verifier picks its file by the seal table's columns: the fault goes into the one it reads here
columns_are "here"
if mutated carried "$RANGE_SQL" 's/lagInFrame(seal_hash, 1, {prev_hash:String})/lagInFrame(seal_hash, 1, prev_seal_hash)/'; then
  expect "$(vrun -e VERIFY_BATCH_SEALS=1 | cut -d' ' -f1-2)" "0 ok" "MUTATION every batch starts from the stored hash instead of the carried one: the rewritten seal passes (so the test above covers it)"
  restore_script "$RANGE_SQL"
fi
mini
CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE ingested_at = toDateTime64('2026-01-01 00:00:02', 9) SETTINGS mutations_sync = 2"
if mutated inclusive verify.sh "s/AND ingested_at <= toDateTime64('\$R_END', 9)/AND ingested_at < toDateTime64('\$R_END', 9)/"; then
  expect "$(vrun -e VERIFY_BATCH_SEALS=1 | cut -d' ' -f1-2)" "0 ok" "MUTATION the row hash check stops short of a window's last instant: the changed row ON the boundary passes (so the test above covers it)"
  restore_script verify.sh
fi
mini
# the front: with no expiry configured (the default) the oldest seal and its rows deleted is TAMPERED, before a run and between two batches; with a retention it is an expiry only
# when every missing window ended longer ago than that, by the database's clock and by the time of the newest signed head
vstart() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e VERIFY_BATCH_SEALS=1 -e VERIFY_BATCH_SLEEP_SECONDS=6 "$@" "$NAME" sh /scripts/verify.sh >"$W/exp.out" 2>&1 & echo $! >"$W/exp.pid"; }
lastline() { grep '"krateo.audit.status"' "$1" | tail -1 | python3 -c 'import json,sys
a=json.loads(sys.stdin.read())["attributes"]
print(a["krateo.audit.status"], a["krateo.audit.verify.expired_from_seq"], a["krateo.audit.verify.front_missing_seq"], a["krateo.audit.problem_seals"] or "-")'; }
drop_front() { # delete seals 1 and 2 and the rows of their windows (t1..t4)
  CH -q "ALTER TABLE krateo_audit_seal DELETE WHERE seal_seq <= 2 SETTINGS mutations_sync = 2"
  CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE ingested_at <= toDateTime64('2026-01-01 00:00:04', 9) SETTINGS mutations_sync = 2"
}
run_expiry() { # EXTRA-ENV...: the front is removed while the verifier waits between batch 1 and batch 2
  mini; vstart "$@"
  for _ in $(seq 1 40); do grep -q "^batch 1:" "$W/exp.out" 2>/dev/null && break; sleep 0.5; done
  drop_front
  wait "$(cat "$W/exp.pid")" 2>/dev/null
  lastline "$W/exp.out"
}
run_before() { mini; drop_front; dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$@" "$NAME" sh /scripts/verify.sh >"$W/b.out" 2>&1; lastline "$W/b.out"; }
# (a) the default: tampered, naming the seal the chain begins at
expect "$(run_before)" "tampered 0 3 front_missing:3" "(a) the oldest seals and their rows deleted before the run, no expiry configured: tampered, front_missing:3"
expect "$(run_before -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=1000000)" "tampered 0 3 front_missing:3" "(a) the same in the fast run"
# (b) between two batches
expect "$(run_expiry)" "tampered 0 3 front_missing:3" "(b) the same between two batches: tampered"
# (c) a retention, and the windows (January 2026) are older than it: an expiry
expect "$(run_before -e VERIFY_EXPIRY_RETENTION_DAYS=30)" "ok 3 0 -" "(c) retention 30 days and windows older than that: ok, expired_from_seq 3"
expect "$(run_expiry -e VERIFY_EXPIRY_RETENTION_DAYS=30)" "ok 3 0 -" "(c) the same between two batches: ok, expired_from_seq 3"
# (d) a retention longer than the age of the missing windows: tampered
DAYS_OLD=$(CH -q "SELECT dateDiff('day', toDateTime64('2026-01-01 00:00:04', 9), now64(9))")
expect "$(run_before -e VERIFY_EXPIRY_RETENTION_DAYS=$((DAYS_OLD + 10)))" "tampered 0 3 front_missing:3" "(d) retention longer than the age of the missing windows: tampered"
# (e) a clock set forward: the newest signed head was made shortly after the windows, so by ITS time they are not old enough
dx -u 0 "$NAME" sh -c "mkdir -p /work/svc && printf 'signed_at_ns=1767312000000000000\n' > /work/svc/head.msg"
expect "$(run_before -e VERIFY_EXPIRY_RETENTION_DAYS=30)" "tampered 0 3 front_missing:3" "(e) the database's clock says old enough, the newest signed head says it is not: tampered"
dx -u 0 "$NAME" rm -f /work/svc/head.msg
# checkpoints ON (CP_ENABLED=1) and no verified head: the clock alone never accepts the front: unknown, head_unavailable (not ok)
cpl() { run_before -e CP_ENABLED=1 "$@"; }
# the signature step ran (an empty list of signatures), the key service answered, and there is no head record
dx -u 0 "$NAME" sh -c "mkdir -p /work/svc && : > /work/sig.tsv && printf 'ok\n' > /work/crosscheck.status && printf 'HEAD_STATE=none\n' > /work/svc/head.env"
expect "$(cpl -e VERIFY_EXPIRY_RETENTION_DAYS=30)" "unknown 0 3 -" "(f) checkpoints on, expiry configured, no head file at all: unknown, not ok and not expired"
grep -q '"krateo.audit.verify.unknown_reason":"head_unavailable"' "$W/b.out" && pass "(f) the reason on the line is head_unavailable" || fail "(f) no head_unavailable reason on the line"
# a head file that is there, with a signature that does not verify
dx -u 0 "$NAME" sh -c "mkdir -p /work/svc && printf 'signed_at_ns=1893456000000000000\nseq=6\nseal_hash=aa\n' > /work/svc/head.msg && printf 'HEAD_STATE=exists\n' > /work/svc/head.env && printf 'ok\n' > /work/crosscheck.status && printf 'head\tinvalid\t0\n' > /work/sig.tsv"
R=$(cpl -e VERIFY_EXPIRY_RETENTION_DAYS=30); case "$R" in ok*|*expired*) fail "(f) a head whose signature does not verify: '$R'" ;; *) pass "(f) a head with an invalid signature: not ok ('${R%% *}')" ;; esac
dx -u 0 "$NAME" rm -rf /work/svc /work/crosscheck.status /work/sig.tsv
# MUTATION: the rule removed (every missing front is accepted): (a) turns green
if mutated nofront verify.sh 's/^    FRONT_MISSING=\$_fo$/    EXPIRED_FROM=$_fo; return 0/'; then
  expect "$(run_before | cut -d' ' -f1)" "ok" "MUTATION the front rule removed: (a) goes green (so (a) covers it)"
  restore_script verify.sh
fi
# a seal missing from the MIDDLE is not an expiry
mini
CH -q "ALTER TABLE krateo_audit_seal DELETE WHERE seal_seq = 2 SETTINGS mutations_sync = 2"
for B in 1 3; do expect "$(vrun -e VERIFY_BATCH_SEALS=$B | cut -d' ' -f1-2)" "1 tampered" "a seal removed from the middle is tampered, batches of $B (it is not an expiry)"; done

# a query that FAILS must end the run: never ok, never an expiry. A user whose settings profile makes the big queries throw (more rows than it may read), for each speed and for the front case
CH -q "CREATE USER IF NOT EXISTS limu IDENTIFIED WITH sha256_password BY 'limpw' SETTINGS max_rows_to_read = 4, read_overflow_mode = 'throw'" && CH -q "GRANT CURRENT GRANTS ON *.* TO limu" || fail "could not create the limited user"
# a second one for the front case: after drop_front one seal and two rows are left, so only a limit of 1 row makes a query throw there
CH -q "CREATE USER IF NOT EXISTS limu1 IDENTIFIED WITH sha256_password BY 'limpw' SETTINGS max_rows_to_read = 1, read_overflow_mode = 'throw'" && CH -q "GRANT CURRENT GRANTS ON *.* TO limu1" || fail "could not create the second limited user"
limrun() { # ENV...: the verifier as the limited user, output in $W/lim.out; prints "<exit> <lines with a status>"
  dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=${LIMU:-limu} -e CLICKHOUSE_PASSWORD=limpw -e LAG_SECONDS=0 -e VERIFY_BATCH_SEALS=2 "$@" "$NAME" sh /scripts/verify.sh >"$W/lim.out" 2>&1
  echo "$? $(grep -c '"krateo.audit.status"' "$W/lim.out")"
}
mini
last_status() { grep '"krateo.audit.status"' "$W/lim.out" | tail -1 | python3 -c 'import json,sys
a=json.loads(sys.stdin.read())["attributes"]
print(a["krateo.audit.status"], a.get("krateo.audit.verify.mode",""), a.get("krateo.audit.store.error",""))' 2>/dev/null; }
expect "$(limrun -e VERIFY_MODE=full)" "1 1" "a failing query in the full run: the Job fails with ONE status line, and it is not ok"
expect "$(last_status | cut -d' ' -f1-2)" "unreadable full" "...the line says unreadable, in the run's mode"
case "$(last_status)" in *"code=158 name=TOO_MANY_ROWS"*) pass "...and names ClickHouse's error code and name, not the data" ;; *) fail "the unreadable line: '$(last_status)'" ;; esac
expect "$(limrun -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=1000000)" "1 1" "a failing query in the fast run: the Job fails with one status line"
expect "$(last_status | cut -d' ' -f1-2)" "unreadable fast" "...unreadable, in the fast mode"
mini; drop_front
expect "$(LIMU=limu1 limrun -e VERIFY_EXPIRY_RETENTION_DAYS=30)" "1 1" "a failing query where the front is missing and an expiry is configured: one line, never expired"
case "$(last_status)" in unreadable*) pass "...and it is unreadable" ;; *) fail "front case: '$(last_status)' (output: $(cut -c1-300 "$W/lim.out" | head -5 | tr '\n' ' '))" ;; esac
# an answer that is EMPTY (the query ran, said nothing): simulated by emptying the value the verifier reads at the start; need_num must stop the run, and without it the run reads ok
mini
if mutated empty verify.sh 's/^    OLDEST=\$(CHQ.*; need_num OLDEST "\$OLDEST"$/    OLDEST=""; need_num OLDEST "$OLDEST"/'; then
  R=$(vrun); expect "${R%% *}" "2" "an empty answer for the oldest seal: the run stops with exit 2"
  case "$R" in *" ok "*) fail "an empty answer read as ok: '$R'" ;; *) pass "an empty answer is never ok" ;; esac
  restore_script verify.sh
fi
if mutated emptynonum verify.sh 's/^    OLDEST=\$(CHQ.*; need_num OLDEST "\$OLDEST"$/    OLDEST=""; need_num OLDEST "$OLDEST"/' 's/^need_num() {.*$/need_num() { :; }/'; then
  R=$(vrun); case "$R" in "0 ok "*) pass "MUTATION need_num a no-op: the empty answer reads ok (so the test above covers it)" ;; *) fail "MUTATION need_num a no-op: '$R'" ;; esac
  restore_script verify.sh
fi

echo "== a table that cannot be read, and a part that is gone =="
# A damaged byte in the worm table's data: reading it fails with a checksum error. The verifier says unreadable (table, error code, no data), exit 1, never ok and never tampered.
mini
CH -q "OPTIMIZE TABLE krateo_audit_worm FINAL" >/dev/null 2>&1
expect "$(vrun | cut -d' ' -f1-2)" "0 ok" "before the damage: ok"
PARTDIR=$(CH -q "SELECT path FROM system.parts WHERE database = 'default' AND table = 'krateo_audit_worm' AND active LIMIT 1" | tr -d '\r')
if [ -n "$PARTDIR" ]; then
  dx -u 0 "$NAME" sh -c 'for f in "$1"*.bin; do [ "$(wc -c < "$f")" -gt 40 ] && printf "\377" | dd of="$f" bs=1 seek=30 conv=notrunc 2>/dev/null; done; true' sh "$PARTDIR"
  CH -q "SYSTEM DROP MARK CACHE" >/dev/null; CH -q "SYSTEM DROP UNCOMPRESSED CACHE" >/dev/null
  DOUT=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e VERIFY_MODE=full "$NAME" sh /scripts/verify.sh 2>&1); DRC=$?
  DLINE=$(echo "$DOUT" | grep '"krateo.audit.status"' | tail -1)
  DSTATUS=$(echo "$DLINE" | python3 -c 'import json,sys
t=sys.stdin.read().strip()
a=json.loads(t)["attributes"] if t else {}
print(a.get("krateo.audit.status","none"), a.get("krateo.audit.store.error",""))' 2>/dev/null)
  echo "damaged-byte line: $DSTATUS"
  expect "$DRC" "1" "a damaged byte in the worm table: the Job fails"
  case "$DSTATUS" in "unreadable table=krateo_audit_worm code=40 "*) pass "...with the status unreadable, naming the table and ClickHouse's checksum error (40)" ;; *) fail "damaged byte: '$DSTATUS'" ;; esac
  case "$DLINE" in *"Checksum"*|*"corrupted"*) fail "the unreadable line carries ClickHouse's error text" ;; *) pass "...and no error text, no data" ;; esac
else
  fail "could not find the worm table's part directory"
fi

# A whole part detached: the rows are missing, which is what a deletion looks like. It is tampered by the rule (the segment hash no longer matches); the README says it can be damage, not forgery.
mini
PART=$(CH -q "SELECT name FROM system.parts WHERE database = 'default' AND table = 'krateo_audit_worm' AND active ORDER BY name LIMIT 1" | tr -d '\r')
CH -q "ALTER TABLE krateo_audit_worm DETACH PART '$PART'" && pass "a part of the worm table detached" || fail "could not detach a part"
expect "$(vrun | cut -d' ' -f1-2)" "1 tampered" "rows missing because a part was detached: tampered (the seals no longer match the rows)"
CH -q "ALTER TABLE krateo_audit_worm ATTACH PART '$PART'" && pass "the part attached again" || fail "could not attach the part"
expect "$(vrun | cut -d' ' -f1-2)" "0 ok" "the part back: ok again"

# The first seal run creates the log table, the view and the seal table one after the other, and a verifier that looks in between sees one missing. That alone is not
# tamper evidence ("not initialized yet", with its own field), but ONLY when no seal exists and every table that is there is young (VERIFY_INIT_SECONDS, default 600).
# Every other missing table is tampered at once.
echo "== a table missing: not initialized yet, or tampered =="
WDEF=$(CH -q "SHOW CREATE TABLE krateo_audit_worm FORMAT TSVRaw"); SDEF=$(CH -q "SHOW CREATE TABLE krateo_audit_seal FORMAT TSVRaw")
case "$WDEF$SDEF" in *"CREATE TABLE"*) ;; *) echo "FAIL  could not read the table definitions: the test stops"; exit 1 ;; esac
rebuild() { CH -q "DROP TABLE IF EXISTS krateo_audit_worm_mv"; CH -q "DROP TABLE IF EXISTS krateo_audit_worm"; CH -q "DROP TABLE IF EXISTS krateo_audit_seal"; CH -q "$WDEF"; CH -q "$SDEF"; CH -q "$MVDEF0"; }
vline() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$@" "$NAME" sh /scripts/verify.sh 2>&1 | grep '"krateo.audit.status"' | tail -1; }
vfield() { python3 -c 'import json,sys
t=sys.stdin.read().strip()
a=json.loads(t)["attributes"] if t else {}
print(a.get("krateo.audit.status","none"), a.get("krateo.audit.verify.initializing",""), a.get("krateo.audit.problem_seals","") or "-", a.get("krateo.audit.checked_seals",""))' 2>/dev/null; }
# 1. the first run is in the middle of creating: the log table and the view are there, the seal table is not, no seal exists, everything is seconds old
rebuild; CH -q "DROP TABLE krateo_audit_seal"
expect "$(vline | vfield)" "ok 1 - 0" "the seal table not created yet, the others a moment old: ok, initializing=1 (not tampered)"
# the same with only the log table created
CH -q "DROP TABLE krateo_audit_worm_mv"
expect "$(vline | vfield)" "ok 1 - 0" "only the log table created so far: ok, initializing=1"
# 2. an OLD log table and no seal table: what somebody who deleted the seals leaves behind. (The age limit is set to one second here, because a test's tables are minutes old at most.)
rebuild; mini; CH -q "DROP TABLE krateo_audit_seal"; sleep 3
expect "$(vline -e VERIFY_INIT_SECONDS=1 | vfield | cut -d' ' -f1)" "tampered" "an old log table, the seal table dropped: tampered at once"
case "$(vline -e VERIFY_INIT_SECONDS=1 | vfield)" in *seal_table:missing*) pass "...naming seal_table:missing" ;; *) fail "...naming seal_table:missing" ;; esac
# 3. the seal table is there WITH seals, the log table (and its view) dropped: tampered, however young the tables are
rebuild; mini; CH -q "DROP TABLE krateo_audit_worm_mv"; CH -q "DROP TABLE krateo_audit_worm"
R=$(vline | vfield); expect "${R%% *}" "tampered" "seals exist, the log table dropped: tampered with the default age limit too"
case "$R" in *worm_table:missing*) pass "...naming worm_table:missing" ;; *) fail "...naming worm_table:missing ($R)" ;; esac
# 4. everything dropped after seals existed: the three tables come back new and EMPTY, which looks like a new installation. Recorded here as it is: what the verifier says, what the sealer says
# on its next run (a chain reset needs rows in the log table and no seal, and there are none), and what the verifier says after that. The chain-shorter Alert is the one trace.
rebuild; mini; CH -q "DROP TABLE krateo_audit_worm_mv"; CH -q "DROP TABLE krateo_audit_worm"; CH -q "DROP TABLE krateo_audit_seal"
R=$(vline | vfield); echo "INFO  all three dropped after seals existed, verifier: '$R'"
expect "${R%% *}" "ok" "all three dropped: the verifier says ok (not initialized yet)"
script seal >"$W/seal-dropped.out" || true; echo "INFO  ...then the sealer says: $(grep -o '"krateo.audit.status":"[^"]*"' "$W/seal-dropped.out" | sort | uniq -c | tr '\n' ' ')"
expect "$(grep -c 'chain_reset' "$W/seal-dropped.out")" "0" "...and the sealer reports no chain_reset (new empty tables look like a new installation)"
R=$(vline | vfield); echo "INFO  ...and the verifier after that: '$R'"
expect "${R%% *}" "ok" "...and the verifier after the sealer's run says ok"
rebuild; mini
original_back "the missing-table cases"

# A row that is not in the seal, inside a window that IS sealed, is the forgery this chain exists to find. Three windows sealed by the chart's own sealer on the real view; then
# (b) one more row with a CORRECT row_hash (computed as the view does) placed in the middle of window 2: the segment of that window no longer matches, so tampered, exit 1, "2:segment";
# (d) removed again: ok; (c) the same content arriving the way a genuine late record does, through krateo_audit with an old Timestamp: the view stamps ingested_at with the time of
# arrival, so it lies after the last seal, outside every sealed window, and the chain stays ok (the next seal then covers it). That is why a late record never turns the chain red.
echo "== a row added inside a sealed window =="
rebuild
seal # the first window, empty, as on a new installation: rows in the log table with no seal at all would rightly be reported as a chain that was removed (chain_reset)
insert 2; seal; insert 2; seal; insert 2; seal
expect "$(CH -q "SELECT count() FROM krateo_audit_seal")" "4" "four seals by the sealer on the real view: an empty first window, then three windows with rows (read back)"
expect "$(verify | cut -d' ' -f1,2)" "0 ok" "(a) CONTROL: three sealed windows, untouched: ok, exit 0"
ROWHASH="lower(hex(SHA256(concat(toString(Timestamp), '|', TraceId, '|', SpanId, '|', toString(SeverityText), '|', toString(ServiceName), '|', Body, '|', toString(mapSort(ResourceAttributes)), '|', toString(mapSort(LogAttributes))))))"
MID2=$(CH -q "SELECT toString(fromUnixTimestamp64Nano(intDiv(toUnixTimestamp64Nano(window_start) + toUnixTimestamp64Nano(window_end), 2))) FROM krateo_audit_seal WHERE seal_seq = 2")
CH -q "INSERT INTO krateo_audit_worm SELECT toDateTime64('$MID2', 9), Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, $ROWHASH FROM (SELECT now64(9) AS Timestamp, 'forged' AS TraceId, 'forged' AS SpanId, 'INFO' AS SeverityText, 'audit' AS ServiceName, 'forged row' AS Body, map('a','1') AS ResourceAttributes, map('b','2') AS LogAttributes)"
expect "$(CH -q "SELECT count() FROM krateo_audit_worm WHERE TraceId = 'forged' AND ingested_at = toDateTime64('$MID2', 9)")" "1" "the added row is in the worm table, in the middle of window 2 (read back)"
R=$(verify); echo "INFO  (b) a valid row added inside sealed window 2: '$R'"
expect "${R%% *}" "1" "(b) exit 1"
case "$R" in "1 tampered "*2:segment*) pass "(b) tampered, naming 2:segment" ;; *) fail "(b) tampered with 2:segment: '$R'" ;; esac
CH -q "ALTER TABLE krateo_audit_worm DELETE WHERE TraceId = 'forged' SETTINGS mutations_sync = 2"
expect "$(verify | cut -d' ' -f1,2)" "0 ok" "(d) the row removed again: ok, exit 0"
CH -q "INSERT INTO krateo_audit SELECT toDateTime64('2026-01-01 00:00:00', 9), 'late', 'late', 'INFO', 'audit', 'late record', map('a','1'), map('b','2')"
R=$(verify); echo "INFO  (c) a genuine late record (old Timestamp) through the source and the view: '$R'"
expect "$(echo "$R" | cut -d' ' -f1,2)" "0 ok" "(c) a late record arrives after the last seal: ok, exit 0 (it is not a forged row)"
seal
expect "$(verify | cut -d' ' -f1,2)" "0 ok" "(c) and after the next seal has covered it: still ok"
original_back "the sealed-window case"

# A full run can take hours. The newest seal and the database's clock are read together at its START, and every "how old is this" question of the run is asked against that
# instant: rows that were sealed by seals written WHILE it ran (above the newest seal it read, so not loaded) must not read as "old and outside every seal". staleAfterSeconds is
# turned down to 8 s here (the number is rendered into the script) and the run is slowed to about 12 s by a sleep between batches.
echo "== a full run that outlasts staleAfterSeconds, with seals written while it runs =="
cp "$W/scripts/verify.sh" "$W/verify.sh.keep"
if mutated stale8 verify.sh 's/INTERVAL 5400 SECOND/INTERVAL 8 SECOND/'; then
  longrun() { # SEAL_DURING (1|0) SLEEP_BEFORE_SECONDS: three fresh rows, then the full run in batches of 1 with 6 s between them; the first status word
    mini; insert 3; [ "${2:-0}" = 0 ] || sleep "$2"
    vstart -e VERIFY_MODE=full
    if [ "$1" = 1 ]; then
      for _ in $(seq 1 40); do grep -q "^batch 1:" "$W/exp.out" 2>/dev/null && break; sleep 0.5; done
      seal; insert 2; seal
    fi
    wait "$(cat "$W/exp.pid")" 2>/dev/null
    lastline "$W/exp.out" | cut -d' ' -f1
  }
  expect "$(longrun 1)" "ok" "a run longer than staleAfterSeconds, two seals written during it: ok (the rows they seal were younger than that when the run began)"
  expect "$([ "$(CH -q "SELECT max(seal_seq) FROM krateo_audit_seal")" -ge 5 ] && echo yes || echo no)" "yes" "...and the sealer did write seals 4 and 5 while it ran (the test is not vacuous)"
  if mutated now64 verify.sh 's/ingested_at < \$RUN_T - INTERVAL 8 SECOND/ingested_at < now64(9) - INTERVAL 8 SECOND/'; then
    expect "$(longrun 1)" "unsealed" "CONTROL: the same run with the clock read at the END (the old script) says unsealed for rows that were sealed properly"
    restore_script verify.sh
  fi
  expect "$(longrun 0 10)" "unsealed" "and rows that were already older than staleAfterSeconds when the run began, with nothing sealing them, are still unsealed"
fi
cp "$W/verify.sh.keep" "$W/scripts/verify.sh"

columns_are "after the long runs"
echo "== time limits, and a pass that runs past its budget (0.2.3) =="
# vout ENV...: the verifier's whole output; the exit code is the caller's $?
vout() { dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$@" "$NAME" sh /scripts/verify.sh 2>&1; }
vsay() { # TEXT NAME VALUE: the line says "krateo.audit...":"value"
  seek "$(printf '%s\n' "$1" | grep '"krateo.audit.status"' | tail -1)" "\"$2\":\"$3\""
}
mini
expect "$(vrun -e CH_QUERY_TIMEOUT=5 | cut -d' ' -f1-2)" "0 ok" "CONTROL a query limit of 5 s on a healthy chain: ok (the limits do no harm by themselves)"
# 1. the server answers, but ONE query runs past its limit: a query that would take hours, stopped by the server at 1 s
if mutated slowquery verify.sh "/^ *AGE=\$(CHQ /i CHQ -q \"SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1\" >/dev/null"; then
  TA=$(date +%s); OUT=$(vout -e CH_QUERY_TIMEOUT=1); RC=$?; TB=$(date +%s)
  expect "$RC" "1" "a query past its limit ends the run with exit 1"
  vsay "$OUT" krateo.audit.status store_unreachable && pass "...and the status is store_unreachable (not unreadable, not ok)" || fail "...the status is not store_unreachable: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-300)"
  vsay "$OUT" krateo.audit.timeout true && pass "...and the line says timeout true" || fail "...no timeout true on the line"
  vsay "$OUT" krateo.audit.timeout.code 159 && vsay "$OUT" krateo.audit.timeout.name TIMEOUT_EXCEEDED && pass "...with the server's code 159 and name" || fail "...no code 159 / TIMEOUT_EXCEEDED on the line"
  [ $((TB - TA)) -lt 40 ] && pass "...in $((TB - TA)) s, not at a Job deadline" || fail "...it took $((TB - TA)) s"
  printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | python3 -c 'import json,sys; json.loads(sys.stdin.read())' 2>/dev/null && pass "...and the line is one parseable JSON line" || fail "...the line does not parse"
  restore_script verify.sh
fi
# 2. a server that accepts the connection and never answers (a listener that reads and says nothing): the client's own limit (the query limit and ten seconds)
# one listener per run, on its own port: each accepts ONE connection and then says nothing, and keeps its end open (its input is a pipe that stays open for two minutes; with
# the input at end of file nc closes the connection at once, and the client then sees a reset, which is not silence)
dx -d "$NAME" sh -c 'sleep 120 | nc -l -p 9997 >/dev/null 2>&1' || fail "could not start the listener for the verifier"
sleep 1
TA=$(date +%s); OUT=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9997 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 "$NAME" sh /scripts/verify.sh 2>&1); RC=$?; TB=$(date +%s)
expect "$RC" "1" "a server that never answers: the verifier ends with exit 1"
vsay "$OUT" krateo.audit.status store_unreachable && vsay "$OUT" krateo.audit.timeout true && pass "...status store_unreachable and timeout true" || fail "...no store_unreachable with timeout true: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-300)"
[ $((TB - TA)) -lt 40 ] && pass "...in $((TB - TA)) s" || fail "...it took $((TB - TA)) s"
dx -d "$NAME" sh -c 'sleep 120 | nc -l -p 9998 >/dev/null 2>&1' || fail "could not start the listener for the sealer"
sleep 1
TA=$(date +%s); OUT=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9998 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 "$NAME" sh /scripts/seal.sh 2>&1); RC=$?; TB=$(date +%s)
expect "$RC" "1" "the same for the seal job: exit 1"
vsay "$OUT" krateo.audit.status store_unreachable && vsay "$OUT" krateo.audit.timeout true && vsay "$OUT" service.name krateo-audit-sealer && pass "...the sealer's line is store_unreachable with timeout true" || fail "...the sealer's line: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-300)"
[ $((TB - TA)) -lt 40 ] && pass "...in $((TB - TA)) s" || fail "...it took $((TB - TA)) s"
dx "$NAME" pkill -f "sleep 120" >/dev/null 2>&1 || true
# 2b. a server that greeted and then goes silent (a paused container) in the middle of a query: the client's receive limit, and the wall-clock cap around the client, end it.
# The measured gap behind this (0.2.3): without --handshake_timeout_ms the client waited for a server that never greeted until the other end closed.
PN="$NAME-paused"
docker run -d --name "$PN" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e "$IMAGE" >/dev/null 2>&1 || fail "could not start the second server"
PIP=""
for _ in $(seq 1 60); do
  PIP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$PN" 2>/dev/null)
  [ -n "$PIP" ] && dx "$NAME" clickhouse-client --host "$PIP" --user e2e --password e2e -q "SELECT 1" >/dev/null 2>&1 && break
  sleep 1
done
(sleep 3; docker pause "$PN" >/dev/null 2>&1) &
PAUSER=$!
TA=$(date +%s); OUT=$(dx -e CH_HOST="$PIP" -e CH_PORT=9000 -e CH_DB=default -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e "$NAME" sh -c '. /scripts/lib.sh; CHQ -q "SELECT sleepEachRow(1) FROM numbers(40) SETTINGS max_block_size=1 FORMAT Null"; echo "client_rc=$?"' 2>&1); TB=$(date +%s)
wait "$PAUSER" 2>/dev/null
seek "$OUT" 'client_rc=[1-9]' && pass "a paused server: the client did not return success" || fail "a paused server: the client returned success, or no exit code: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-200)"
[ $((TB - TA)) -lt 40 ] && pass "...in $((TB - TA)) s (the server was paused after 3 s; without the cap it waited for the unpause)" || fail "...it took $((TB - TA)) s: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-200)"
# the same through a whole job: the verifier ends with store_unreachable and timeout true
TA=$(date +%s); OUT=$(dx -e CH_HOST="$PIP" -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 "$NAME" sh /scripts/verify.sh 2>&1); RC=$?; TB=$(date +%s)
expect "$RC" "1" "a paused server: the verifier ends with exit 1"
vsay "$OUT" krateo.audit.status store_unreachable && vsay "$OUT" krateo.audit.timeout true && pass "...status store_unreachable and timeout true" || fail "...no store_unreachable with timeout true: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-300)"
[ $((TB - TA)) -lt 40 ] && pass "...in $((TB - TA)) s" || fail "...it took $((TB - TA)) s"
TIMED_OUT=$(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1)   # a line that does carry the timeout attribute, for the control below
docker unpause "$PN" >/dev/null 2>&1; docker rm -f "$PN" >/dev/null 2>&1
# CONTROL: a port nobody listens on is refused at once and is not called a timeout
OUT=$(noport verify); RC=$?
LINE=$(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1)
absent "$LINE" '"krateo.audit.timeout"' "CONTROL a refused connection is store_unreachable without the timeout attribute" "CONTROL a refused connection is called a timeout"
planted "$TIMED_OUT" '"krateo.audit.timeout"' "the timeout attribute on the paused server's line"
# 3. a pass that runs past its budget has checked only the first seals, and says so: unknown, never ok, and nothing it did not read is called unsealed
mini
OUT=$(vout -e VERIFY_BATCH_SEALS=1 -e VERIFY_BATCH_SLEEP_SECONDS=2 -e VERIFY_BUDGET_SECONDS=1); RC=$?
expect "$RC" "1" "a full pass past its budget exits 1"
vsay "$OUT" krateo.audit.status unknown && vsay "$OUT" krateo.audit.verify.unknown_reason budget && pass "...status unknown, reason budget (not ok, not unsealed)" || fail "...the line: $(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | cut -c1-200)"
vsay "$OUT" krateo.audit.verify.complete 0 && vsay "$OUT" krateo.audit.checked_seals 1 && pass "...complete 0, one seal checked" || fail "...complete/checked_seals wrong"
OUT=$(vout -e VERIFY_BATCH_SEALS=1 -e VERIFY_BATCH_SLEEP_SECONDS=0 -e VERIFY_BUDGET_SECONDS=1000); RC=$?
expect "$RC" "0" "CONTROL the same pass with a budget it does not reach: exit 0"
vsay "$OUT" krateo.audit.status ok && vsay "$OUT" krateo.audit.verify.complete 1 && vsay "$OUT" krateo.audit.checked_seals 3 && pass "...ok, complete 1, all three seals" || fail "...the control line is not ok/complete/3"
# damage found in the part that WAS read still wins over the budget
CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE ingested_at = toDateTime64('2026-01-01 00:00:01', 9) SETTINGS mutations_sync = 2"
OUT=$(vout -e VERIFY_BATCH_SEALS=1 -e VERIFY_BATCH_SLEEP_SECONDS=2 -e VERIFY_BUDGET_SECONDS=1); RC=$?
vsay "$OUT" krateo.audit.status tampered && vsay "$OUT" krateo.audit.verify.complete 0 && pass "a changed row in the part that was read: tampered, even though the pass was cut short (complete 0)" || fail "tampered did not win over the budget: $(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | cut -c1-200)"
mini
# the fast run has a budget too
OUT=$(vout -e VERIFY_MODE=fast -e VERIFY_FAST_WINDOW_HOURS=1000000 -e VERIFY_BATCH_SEALS=1 -e VERIFY_BATCH_SLEEP_SECONDS=2 -e VERIFY_BUDGET_SECONDS=1); RC=$?
vsay "$OUT" krateo.audit.status unknown && vsay "$OUT" krateo.audit.verify.mode fast && pass "the fast run past its budget is unknown too" || fail "the fast run past its budget: $(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | cut -c1-200)"
# 3b. a batch that BEGINS just before the budget ends and runs on past it still gives a line (the budget leaves room for one query; the pass starts no second batch)
mini
if mutated slowbatch verify.sh "/^ *RANGE=\$(chain_range /i CHQ -q \"SELECT sleep(3) FORMAT Null\" >/dev/null"; then
  OUT=$(vout -e VERIFY_BATCH_SEALS=1 -e VERIFY_BUDGET_SECONDS=2); RC=$?
  expect "$RC" "1" "a slow batch begun before the budget ended: the run still ends with exit 1"
  vsay "$OUT" krateo.audit.status unknown && vsay "$OUT" krateo.audit.verify.unknown_reason budget && vsay "$OUT" krateo.audit.checked_seals 1 && pass "...and gives its line: unknown, budget, one seal checked" || fail "...no budget line after a slow batch: $(printf '%s\n' "$OUT" | tail -2 | cut -c1-300)"
  restore_script verify.sh
fi
# 3c. nothing is written after a verdict: an earlier query that ran past its limit and was put up with leaves its text in CHERR, and the run then ends with tampered: the LAST line must be tampered
mini
CH -q "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE ingested_at = toDateTime64('2026-01-01 00:00:01', 9) SETTINGS mutations_sync = 2"
if mutated tolerated verify.sh "/^ *AGE=\$(CHQ /i CHQ -q \"SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1\" >/dev/null 2>&1 || true"; then
  OUT=$(vout -e CH_QUERY_TIMEOUT=1); RC=$?
  expect "$RC" "1" "a tolerated timeout and then a tampered chain: exit 1"
  expect "$(printf '%s\n' "$OUT" | grep -c '"krateo.audit.status"')" "1" "...and exactly one status line (none added after the verdict)"
  vsay "$OUT" krateo.audit.status tampered && pass "...and it is tampered" || fail "...the last line is not tampered: $(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | cut -c1-200)"
  restore_script verify.sh
fi
mini
# the same for the seal job: a verdict line (an ERROR line of its own) and then the end of the run: the tolerated timeout adds no second line
if mutated sealverdict seal.sh '/^require_store krateo-audit-sealer/a CHQ -q "SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1" >/dev/null 2>&1 || true; emit krateo-audit-sealer seal_not_written ERROR 17 "t" ""; exit 1'; then
  OUT=$(dx -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 -e CH_QUERY_TIMEOUT=1 "$NAME" sh /scripts/seal.sh 2>&1); RC=$?
  expect "$RC" "1" "the seal job: a verdict line, then the end of the run: exit 1"
  expect "$(printf '%s\n' "$OUT" | grep -c '"krateo.audit.status"')" "1" "...and exactly one status line"
  vsay "$OUT" krateo.audit.status seal_not_written && pass "...and it is the sealer's own" || fail "...the last line is not seal_not_written: $(printf '%s\n' "$OUT" | grep '"krateo.audit.status"' | tail -1 | cut -c1-200)"
  restore_script seal.sh
fi
# 4. set_status never changes an exit code: a status that cannot be written is lost, and the script goes on
OUT=$(dx "$NAME" sh -c 'set -eu; . /scripts/lib.sh; set_status ../nonexistent/x fail why "some text"; echo "went on"' 2>&1); RC=$?
expect "$RC:$(printf '%s' "$OUT" | tail -1)" "0:went on" "set_status with nowhere to write: the script goes on, exit 0"
planted "$OUT" 'went on' "the words of a script that goes on"
if mutated plainstatus lib.sh 's/^\( *\)( printf /\1printf /' 's/ ) 2>\/dev\/null || true$//'; then
  OUT=$(dx "$NAME" sh -c 'set -eu; . /scripts/lib.sh; set_status ../nonexistent/x fail why "some text"; echo "went on"' 2>&1); RC=$?
  [ "$RC" != "0" ] || fail "MUTATION set_status plain: the script ended with 0"
  seek "$OUT" 'nonexistent/x' || fail "MUTATION set_status plain: the script did not stop at the file it cannot write (output: $OUT)"
  absent "$OUT" 'went on' "MUTATION set_status writes with a plain redirect: the script stops (so the test above covers it)" "MUTATION set_status plain: rc=$RC out=$OUT"
  restore_script lib.sh
fi
cp "$W/verify.sh.keep" "$W/scripts/verify.sh"

columns_are "at the end"

echo
[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all verify checks passed"
