#!/usr/bin/env bash
# Two sealers at once against one seal table: the real seal.sh from the rendered chart, a real ClickHouse in one container, no cluster.
#
#   usage: [IMAGE=clickhouse/clickhouse-server:<tag>] [ROUNDS=20] tests/seal-race-docker.sh [chart-dir]
#
# A seal's number is read, then incremented, then inserted; a second sealer (a Job started by hand, or a second release on the same
# tables) between the read and the insert writes a second seal with the same number, and the chain can never recompute again.
# Each round starts from empty tables, writes seal 1 alone, then starts two sealers at the same moment for seal 2.
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
IMAGE="${IMAGE:-clickhouse/clickhouse-server:24.8.14.39-alpine}"
ROUNDS="${ROUNDS:-20}"
NAME="audit-race-$$"
W="$(mktemp -d)"
trap 'docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$W"' EXIT
FAILS=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS+1)); }

mkdir -p "$W/scripts"
helm template t "$CHART" --set seal.lagSeconds=0 --show-only templates/configmap-scripts.yaml > "$W/cm.yaml"
python3 - "$W" <<'PY'
import sys, yaml
w = sys.argv[1]
for name, body in yaml.safe_load(open(f"{w}/cm.yaml"))["data"].items():
    open(f"{w}/scripts/{name}", "w").write(body)
PY
docker run -d --name "$NAME" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 -v "$W/scripts:/scripts:ro" "$IMAGE" >/dev/null
CH() { docker exec -i "$NAME" clickhouse-client --user e2e --password e2e "$@"; }
for _ in $(seq 1 60); do CH -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
echo "server: $(CH -q 'SELECT version()')"
script() { docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
insert() { CH -q "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number), ' ', toString(rand())), map('a','1'), map('b','2') FROM numbers($1)"; }
CH -q "CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp"
status() { script verify | grep -o '"krateo.audit.status":"[^"]*"' | tail -1 | cut -d'"' -f4; }

dup_rounds=0; bad_status=0; both_ok=0; one_lost=0
for r in $(seq 1 "$ROUNDS"); do
  CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_seal"; CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
  script seal >"$W/s1.out" || { fail "round $r: the lone sealer failed"; cat "$W/s1.out"; }   # seal 1 covers an empty table, as on a fresh install
  [ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "1" ] || fail "round $r: the lone seal is not there (a deduplicated first insert after TRUNCATE?)"
  insert 3; sleep 1.1
  script seal >"$W/a.out" & PA=$!
  script seal >"$W/b.out" & PB=$!
  wait $PA; RA=$?; wait $PB; RB=$?
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 2")
  S=$(status)
  echo "round $r: seals numbered 2: $N; sealer exits $RA $RB; verify: $S"
  [ "$N" -gt 1 ] && dup_rounds=$((dup_rounds+1))
  [ "$N" -eq 0 ] && one_lost=$((one_lost+1))
  [ "$S" != "ok" ] && bad_status=$((bad_status+1))
done
echo "rounds with two seals of the same number: $dup_rounds of $ROUNDS; verify not ok: $bad_status; no seal 2 at all: $one_lost"
[ "$dup_rounds" -eq 0 ] && pass "two sealers at once never wrote two seals with one number" || fail "two sealers at once wrote two seals with one number in $dup_rounds of $ROUNDS rounds"
[ "$bad_status" -eq 0 ] && pass "verify stayed ok after every race" || fail "verify said something other than ok after $bad_status of $ROUNDS races"
[ "$one_lost" -eq 0 ] && pass "a seal 2 exists after every race" || fail "no seal 2 after $one_lost races"

echo "== a seal table made by an earlier release (no deduplication window), and the user the chart gives the sealer =="
CH -q "DROP TABLE IF EXISTS krateo_audit_seal"; CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
CH -q "CREATE TABLE krateo_audit_seal (seal_seq UInt64, window_start DateTime64(9), window_end DateTime64(9), row_count UInt64, segment_hash String, prev_seal_hash String, seal_hash String, sealed_at DateTime64(9)) ENGINE = MergeTree ORDER BY seal_seq"
CH -q "CREATE USER IF NOT EXISTS sealer IDENTIFIED BY 'sealer'"
CH -q "GRANT SELECT ON default.krateo_audit, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_worm, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_seal, CREATE VIEW ON default.krateo_audit_worm_mv, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_checkpoint, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_signer_state TO sealer"
docker exec -u 0 "$NAME" sh -c "mkdir -p /work && chmod 777 /work"   # the seal pod's work volume
lscript() { docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER=sealer -e CLICKHOUSE_PASSWORD=sealer -e LAG_SECONDS=0 "$NAME" sh "/scripts/$1.sh" 2>&1; }
window() { CH -q "SELECT toUInt64OrZero(extract(engine_full, 'non_replicated_deduplication_window = ([0-9]+)')) FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_seal'"; }
OUT=$(lscript seal); RC=$?
[ "$RC" -ne 0 ] && pass "no window and no right to set one: the sealer exits non-zero" || fail "the sealer sealed a table without a deduplication window"
[ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "0" ] && pass "...and wrote no seal" || fail "a seal was written without a deduplication window"
echo "$OUT" | grep -q '"krateo.audit.status":"seal_unsafe"' && pass "...and said seal_unsafe in a line of its own" || { fail "no seal_unsafe line"; echo "$OUT" | tail -5; }
docker exec "$NAME" cat /work/seal.status 2>/dev/null | head -2 | tr '\n' ' ' | grep -q "fail seal_unsafe" && pass "...and left it for the pod's last step, which fails the Job" || fail "no seal.status naming seal_unsafe"
CH -q "GRANT ALTER MODIFY SETTING ON default.krateo_audit_seal TO sealer"
OUT=$(lscript seal); RC=$?
[ "$RC" -eq 0 ] && pass "with the right to alter the seal table's settings: the sealer sets the window and seals" || { fail "the sealer failed after the grant"; echo "$OUT" | tail -5; }
[ "$(window)" != "0" ] && [ -n "$(window)" ] && pass "the window is on the table now" || fail "no window on the table after the run"
[ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "1" ] && pass "...and seal 1 is there" || fail "seal 1 is missing after the grant"
CH -q "REVOKE ALTER MODIFY SETTING ON default.krateo_audit_seal FROM sealer"
insert 3; sleep 1.1
OUT=$(lscript seal); RC=$?
[ "$RC" -eq 0 ] && [ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "2" ] && pass "with the window set, the sealer needs no right to alter anything" || fail "the next run failed without the alter right (exit $RC)"
[ "$(status)" = "ok" ] && pass "verify: ok" || fail "verify: $(status)"

echo "== the first run, with two sealers at once on tables that do not exist yet =="
FR="${FIRST_ROUNDS:-10}"; f_dup=0; f_bad=0; f_exit=0
for r in $(seq 1 "$FR"); do
  for t in krateo_audit_seal krateo_audit_worm_mv krateo_audit_worm krateo_audit_checkpoint krateo_audit_signer_state; do CH -q "DROP TABLE IF EXISTS $t"; done
  CH -q "TRUNCATE TABLE krateo_audit"
  script seal >"$W/a.out" & PA=$!
  script seal >"$W/b.out" & PB=$!
  wait $PA; RA=$?; wait $PB; RB=$?
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 1" 2>/dev/null); S=$(status)
  echo "first-run round $r: seals numbered 1: $N; sealer exits $RA $RB; verify: $S"
  [ "$N" != "1" ] && f_dup=$((f_dup+1))
  [ "$S" != "ok" ] && f_bad=$((f_bad+1))
  [ "$RA" -ne 0 ] || [ "$RB" -ne 0 ] && f_exit=$((f_exit+1))
done
[ "$f_dup" -eq 0 ] && pass "first run, two at once: exactly one seal 1 in every round" || fail "first run, two at once: $f_dup of $FR rounds without exactly one seal 1"
[ "$f_bad" -eq 0 ] && pass "first run, two at once: verify ok after every round" || fail "first run, two at once: verify not ok after $f_bad of $FR rounds"
echo "first-run rounds in which a sealer exited non-zero: $f_exit of $FR (informational)"

[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all seal-race checks passed"
