#!/usr/bin/env bash
# Two sealers at once against one seal table: the real seal.sh from the rendered chart, a real ClickHouse in one container, no cluster.
# Each sealer (and each verifier) runs in a container of its OWN, like the Job's pod: its own in-memory /work, a read-only root, the user, the dropped capabilities and
# the memory limit read from the rendered chart (tests/seal-race-podargs.py), talking to the server over a network. Two sealers in one container would share /work
# (ch.err and ch.err.now), which two pods never do, and a test that does so reports faults no pod has.
# Every non-zero exit of a sealer must be explained by an ERROR line with a status in its OWN output (tests/seal-race-rules.py --reason), in every part.
#
#   usage: [IMAGE=clickhouse/clickhouse-server:<tag>] [ROUNDS=20] tests/seal-race-docker.sh [chart-dir]
#
# A seal's number is read, then incremented, then inserted; a second sealer (a Job started by hand, or a second release on the same
# tables) between the read and the insert writes a second seal with the same number, and the chain can never recompute again.
# Each round starts from empty tables, writes seal 1 alone, then starts two sealers at the same moment for seal 2.
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${IMAGE:-clickhouse/clickhouse-server:26.10.3.7-alpine}"
ROUNDS="${ROUNDS:-20}"
NAME="audit-race-$$"
NET="audit-race-net-$$"
W="$(mktemp -d)"
RES="${RESULTS:-$W/red}"   # the output of a sealer whose exit nobody explained is kept here
mkdir -p "$RES"
trap 'docker rm -f "$NAME" "$NAME-a" "$NAME-b" "$NAME-one" >/dev/null 2>&1; docker network rm "$NET" >/dev/null 2>&1; if [ -z "${RESULTS:-}" ]; then rm -rf "$W"; else cp -R "$W/red/." "$RES/" 2>/dev/null; rm -rf "$W"; fi' EXIT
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

python3 "$HERE/seal-race-rules.py" --self-test && pass "the rule itself: allowed and forbidden cases" || fail "the rule itself is wrong"
mkdir -p "$W/scripts" "$W/scripts-mut" "$W/go"
helm template t "$CHART" --set seal.lagSeconds=0 --show-only templates/configmap-scripts.yaml > "$W/cm.yaml"
python3 - "$W" <<'PY'
import sys, yaml
w = sys.argv[1]
for name, body in yaml.safe_load(open(f"{w}/cm.yaml"))["data"].items():
    open(f"{w}/scripts/{name}", "w").write(body)
PY
python3 "$HERE/images.py" pull "$IMAGE" || { echo "FAIL  the image $IMAGE could not be pulled"; exit 1; }   # one place for the second source (tests/images.py)
docker network create "$NET" >/dev/null || { echo "FAIL  no docker network"; exit 1; }
docker run -d --name "$NAME" --network "$NET" -e TZ="${SERVER_TZ:-UTC}" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 "$IMAGE" >/dev/null
CH() { docker exec "$NAME" clickhouse-client --user e2e --password e2e "$@"; }
for _ in $(seq 1 60); do CH -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
GOT_VERSION="$(CH -q 'SELECT version()' 2>/dev/null | tr -d '\r')"
WANT_VERSION="${IMAGE##*:}"; WANT_VERSION="${WANT_VERSION%-alpine}"
echo "server: $GOT_VERSION"
if [ "$GOT_VERSION" != "$WANT_VERSION" ]; then echo "FAIL  the server says '$GOT_VERSION', the image says '$WANT_VERSION'"; exit 1; fi
PODARGS_seal="$(python3 "$HERE/seal-race-podargs.py" "$CHART" seal 2>/dev/null)" && PODARGS_verify="$(python3 "$HERE/seal-race-podargs.py" "$CHART" verify 2>/dev/null)" || { echo "FAIL  the pod arguments could not be read from the rendered chart"; exit 1; }
echo "a sealer runs as: docker run $PODARGS_seal"
# A job in a container of its own, the way the chart's pod runs it. jobrun KIND SCRIPT-PATH [CONTAINER-NAME]: KIND (seal or verify) names the CronJob whose user, root and
# limits are used. With BARRIER=1 the container waits until $W/go/go exists, so that two of them start their script at the same moment (the containers take a while to start).
jobrun() {
  local kind="$1" path="$2" cname="${3:-$NAME-one}" wait=""
  [ "${BARRIER:-0}" = "1" ] && wait='while [ ! -e /go/go ]; do :; done; '
  # shellcheck disable=SC2046
  docker run --rm --name "$cname" --network "$NET" $(python3 "$HERE/seal-race-podargs.py" "$CHART" "$kind" 2>/dev/null) \
    -v "$W/scripts:/scripts:ro" -v "$W/scripts-mut:/scripts-mut:ro" -v "$W/go:/go:ro" \
    -e CH_HOST="$NAME" -e CH_PORT=9000 -e CH_DB=default -e CLICKHOUSE_USER="${JU:-e2e}" -e CLICKHOUSE_PASSWORD="${JP:-e2e}" -e LAG_SECONDS=0 \
    --entrypoint sh "$IMAGE" -c "${wait}exec sh $path" 2>&1
}
# two of them at once, released together: output in $W/a.out and $W/b.out, exits in RA and RB
two() { # KIND SCRIPT-PATH
  rm -f "$W/go/go"
  BARRIER=1 jobrun "$1" "$2" "$NAME-a" >"$W/a.out" & local PA=$!
  BARRIER=1 jobrun "$1" "$2" "$NAME-b" >"$W/b.out" & local PB=$!
  local i
  for i in $(seq 1 200); do
    [ "$(docker inspect -f '{{.State.Running}}' "$NAME-a" 2>/dev/null)$(docker inspect -f '{{.State.Running}}' "$NAME-b" 2>/dev/null)" = "truetrue" ] && break
    sleep 0.2
  done
  A_HOST=$(docker inspect -f '{{.Config.Hostname}}' "$NAME-a" 2>/dev/null); B_HOST=$(docker inspect -f '{{.Config.Hostname}}' "$NAME-b" 2>/dev/null)
  touch "$W/go/go"
  wait $PA; RA=$?; wait $PB; RB=$?
}
script() { jobrun "$1" "/scripts/$1.sh"; }
# dump_round LABEL: a red round prints the whole output of both sealers (made-up test data) and keeps both files in $RES. Used by every part, so a
# red round can always be read afterwards and not only counted.
dump_round() {
  echo "  ---- RED ROUND $1: sealer a exited $RA, sealer b exited $RB; full output follows ----"
  local side
  for side in a b; do
    echo "  ---- sealer $side ----"; sed 's/^/    | /' "$W/$side.out"
    cp "$W/$side.out" "$RES/$(echo "$1" | tr ' /' '__')-$side.out" 2>/dev/null || true
  done
  echo "  ---- end of round $1 ----"
}
# the rule of this file: a sealer that exits non-zero says why in its own output. Counts the unexplained ones in UNEXPLAINED and keeps their output.
UNEXPLAINED=0
explain() { # LABEL RA RB  (output in $W/a.out and $W/b.out)
  local side rc
  for side in a b; do
    rc=$RA; [ "$side" = "b" ] && rc=$RB
    if [ "$rc" != "0" ] && ! python3 "$HERE/seal-race-rules.py" --reason "$W/$side.out"; then
      UNEXPLAINED=$((UNEXPLAINED+1)); echo "  UNEXPLAINED exit $rc of sealer $side in $1:"; dump_round "$1"
    fi
  done
}
insert() { CH -q "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number), ' ', toString(rand())), map('a','1'), map('b','2') FROM numbers($1)"; }
CH -q "CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp"
status() { script verify | grep -o '"krateo.audit.status":"[^"]*"' | tail -1 | cut -d'"' -f4; }

if [ -z "${ONLY_RESET:-}${ONLY_FORCED:-}" ]; then   # ONLY_RESET=1 runs the reset rounds alone (repeated rounds), ONLY_FORCED=1 the same-clock rounds alone
dup_rounds=0; bad_status=0; both_ok=0; one_lost=0
for r in $(seq 1 "$ROUNDS"); do
  CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_seal"; CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
  script seal >"$W/s1.out" || { fail "round $r: the lone sealer failed"; cat "$W/s1.out"; }   # seal 1 covers an empty table, as on a fresh install
  [ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "1" ] || fail "round $r: the lone seal is not there (a deduplicated first insert after TRUNCATE?)"
  insert 3; sleep 1.1
  two seal /scripts/seal.sh; explain "round $r" 
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 2")
  S=$(status)
  echo "round $r: seals numbered 2: $N; sealer exits $RA $RB; verify: $S"
  { [ "$N" != "1" ] || [ "$S" != "ok" ]; } && dump_round "round $r"
  [ "$N" -gt 1 ] && dup_rounds=$((dup_rounds+1))
  [ "$N" -eq 0 ] && one_lost=$((one_lost+1))
  [ "$S" != "ok" ] && bad_status=$((bad_status+1))
done
echo "rounds with two seals of the same number: $dup_rounds of $ROUNDS; verify not ok: $bad_status; no seal 2 at all: $one_lost"
[ "$dup_rounds" -eq 0 ] && pass "two sealers at once never wrote two seals with one number" || fail "two sealers at once wrote two seals with one number in $dup_rounds of $ROUNDS rounds"
[ "$bad_status" -eq 0 ] && pass "verify stayed ok after every race" || fail "verify said something other than ok after $bad_status of $ROUNDS races"
[ "$one_lost" -eq 0 ] && pass "a seal 2 exists after every race" || fail "no seal 2 after $one_lost races"
[ "$UNEXPLAINED" -eq 0 ] && pass "every non-zero exit of a sealer was explained by an ERROR line of its own" || fail "$UNEXPLAINED non-zero exits of a sealer had no ERROR line with a status in their own output"

# One quiet round: no rows between the sealers, so two sealers that overlap build the same segment and the same hash. $1 is the seal script to run (the chart's
# own, or a mutant of it), $2 "race" (both start at once) or "late" (the second starts after the first has ended). Prints the rule's verdict
# (tests/seal-race-rules.py): the table and the sealers' own lines agree, every seal has exactly one event, the window_end each printed is the table's.
quiet_round() {
  local script="$1" mode="$2"
  CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_seal"; CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
  jobrun seal /scripts/seal.sh >"$W/s1.out"; sleep 1.1
  if [ "$mode" = "late" ]; then
    jobrun seal "$script" >"$W/a.out"; sleep 1.1
    jobrun seal "$script" >"$W/b.out"
  else
    two seal "$script"
  fi
  CH -q "SELECT seal_seq, seal_hash, toString(window_end) FROM krateo_audit_seal ORDER BY seal_seq FORMAT TSV" >"$W/seals.tsv"
  python3 "$HERE/seal-race-rules.py" "$W/seals.tsv" "$W/s1.out" "$W/a.out" "$W/b.out"
}
# Load beside the rounds, so that the two starts drift apart the way they do on a busy runner.
start_load() { docker exec "$NAME" rm -f /tmp/stop-load; for _ in 1 2 3 4; do docker exec -d "$NAME" nice -n 19 sh -c 'while [ ! -f /tmp/stop-load ]; do :; done'; done; }
stop_load() { docker exec "$NAME" touch /tmp/stop-load >/dev/null 2>&1; sleep 1; }

echo "== two sealers at once over the SAME rows (an empty window): the table and the sealers' own lines must agree =="
Q="${QUIET_ROUNDS:-30}"; q_bad=0; q_race=0; q_late=0
start_load
for r in $(seq 1 "$Q"); do
  v=$(quiet_round /scripts/seal.sh race)
  echo "quiet round $r: $v"
  case "$v" in "ok race") q_race=$((q_race+1));; "ok late") q_late=$((q_late+1));; *) q_bad=$((q_bad+1)); dump_round "quiet round $r";; esac
done
stop_load
echo "quiet rounds: $q_race real races, $q_late where the second started after the first had ended, $q_bad bad"
[ "$q_bad" -eq 0 ] && pass "over the same rows: every seal has exactly one event, no number twice, the printed window_end is the table's, in every round" || fail "over the same rows: $q_bad of $Q rounds break the rule"
[ $((q_race * 2)) -ge "$Q" ] && pass "at least half the rounds were real races ($q_race of $Q)" || fail "not enough races: $q_race of $Q rounds had two sealers overlap (the rest started one after the other)"

echo "== the second sealer starts after the first has ended: that is not a race, it is the next seal =="
l_bad=0
for r in 1 2 3 4 5; do
  v=$(quiet_round /scripts/seal.sh late); n=$(CH -q "SELECT count() FROM krateo_audit_seal"); s=$(CH -q "SELECT arrayStringConcat(groupArray(toString(seal_seq)), ',') FROM (SELECT seal_seq FROM krateo_audit_seal ORDER BY seal_seq)")
  echo "late round $r: $v; seals $s"
  [ "$v" = "ok late" ] && [ "$s" = "1,2,3" ] || { l_bad=$((l_bad+1)); RA="-"; RB="-"; dump_round "late round $r"; }
done
[ "$l_bad" -eq 0 ] && pass "a later sealer writes seal 3: 3 seals, 3 events, no seal_race" || fail "a later sealer did not simply write the next seal in $l_bad of 5 rounds"

echo "== counter-check: the read-back by hash alone (before it compared the window end) must break the rule =="
sed -e "s/ AND window_end = toDateTime64('\$WM', 9)//" -e "s/ AND sealed_at = toDateTime64('\$SAT', 9)//" "$W/scripts/seal.sh" > "$W/scripts-mut/seal.sh" && chmod +x "$W/scripts-mut/seal.sh"
if grep -q "window_end = toDateTime64\|sealed_at = toDateTime64" "$W/scripts-mut/seal.sh"; then fail "the mutant still compares the window end or the run's own time: the counter-check proves nothing"; else pass "the mutant seal.sh compares the hash only"; fi
m_bad=0; M="${MUTANT_ROUNDS:-30}"
start_load
for r in $(seq 1 "$M"); do
  v=$(quiet_round /scripts-mut/seal.sh race)
  case "$v" in BAD*) m_bad=$((m_bad+1));; esac
done
stop_load
echo "mutant rounds that broke the rule: $m_bad of $M"
[ "$m_bad" -gt 0 ] && pass "with the hash alone the rule goes red ($m_bad of $M rounds): the test sees the fault" || fail "the hash-only mutant never broke the rule in $M rounds: the test cannot tell the two apart"

echo "== a seal table made by an earlier release (no deduplication window), and the user the chart gives the sealer =="
CH -q "DROP TABLE IF EXISTS krateo_audit_seal"; CH -q "TRUNCATE TABLE IF EXISTS krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
legacy_seal() { CH -q "DROP TABLE IF EXISTS krateo_audit_seal"; CH -q "CREATE TABLE krateo_audit_seal (seal_seq UInt64, window_start DateTime64(9), window_end DateTime64(9), row_count UInt64, segment_hash String, prev_seal_hash String, seal_hash String, sealed_at DateTime64(9)) ENGINE = MergeTree ORDER BY seal_seq"; }
legacy_seal
CH -q "CREATE USER IF NOT EXISTS sealer IDENTIFIED BY 'sealer'"
CH -q "GRANT SELECT ON default.krateo_audit, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_worm, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_seal, CREATE VIEW ON default.krateo_audit_worm_mv, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_checkpoint, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_signer_state TO sealer"
lscript() { JU=sealer JP=sealer jobrun seal "/scripts/$1.sh"; }   # a container of its own, with its own /work, like every other job here
window() { CH -q "SELECT toUInt64OrZero(extract(engine_full, 'non_replicated_deduplication_window = ([0-9]+)')) FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_seal'"; }
OUT=$(lscript seal); RC=$?
[ "$RC" -eq 0 ] && pass "no window and no right to set one: the sealer still seals (it does not stop the evidence)" || { fail "the sealer failed without a deduplication window (exit $RC)"; echo "$OUT" | tail -5; }
[ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "1" ] && pass "...and seal 1 is there" || fail "no seal 1 without a deduplication window"
[ "$(window)" = "0" ] && pass "...and the table still has no window" || fail "the window appeared without the right to set it: $(window)"
[ "$(echo "$OUT" | grep -c '"krateo.audit.status":"seal_unguarded"')" = "1" ] && pass "...and said seal_unguarded, once, in a line of its own (WARN)" || { fail "not exactly one seal_unguarded line"; echo "$OUT" | tail -5; }
UNGUARDED="$OUT"   # an output that does hold a seal_unguarded line, for the controls below
seek "$(printf '%s\n' "$OUT" | grep '"krateo.audit.status":"seal_unguarded"')" '"severity_text":"WARN"' && pass "...at WARN" || fail "seal_unguarded is not WARN"

echo "== without the guard, a doubled number is reported by the run that sees it, at once =="
G="${GAP_ROUNDS:-30}"; g_dup=0; g_unseen=0
for r in $(seq 1 "$G"); do
  legacy_seal; CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
  lscript seal >/dev/null; insert 3; sleep 1.1
  JU=sealer JP=sealer two seal /scripts/seal.sh; explain "unguarded round $r"
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 2")
  echo "unguarded round $r: seals numbered 2: $N; sealer exits $RA $RB"
  [ "$N" != "1" ] && [ "$g_dup" -lt 3 ] && dump_round "unguarded round $r"
  if [ "$N" -gt 1 ]; then
    g_dup=$((g_dup+1))
    { [ "$RA$RB" != "00" ] && seek "$(cat "$W/a.out" "$W/b.out")" '"krateo.audit.status":"seal_not_unique"'; } || g_unseen=$((g_unseen+1))
  fi
done
echo "unguarded rounds with a doubled number: $g_dup of $G (informational: without the guard it depends on timing)"
[ "$UNEXPLAINED" -eq 0 ] && pass "...and every non-zero exit so far was explained by an ERROR line of its own" || fail "$UNEXPLAINED non-zero exits had no ERROR line with a status in their own output"
[ "$g_unseen" -eq 0 ] && pass "every doubled number was reported by a sealer: seal_not_unique, ERROR, exit 1" || fail "$g_unseen doubled numbers were not reported by any sealer"

echo "== the right to set the window =="
legacy_seal; CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit"
CH -q "GRANT ALTER MODIFY SETTING ON default.krateo_audit_seal TO sealer"
OUT=$(lscript seal); RC=$?
[ "$RC" -eq 0 ] && pass "with the right to alter the seal table's settings: the sealer sets the window and seals" || { fail "the sealer failed after the grant"; echo "$OUT" | tail -5; }
[ "$(window)" != "0" ] && [ -n "$(window)" ] && pass "the window is on the table now" || fail "no window on the table after the run"
absent "$OUT" 'seal_unguarded' "...and no seal_unguarded line" "seal_unguarded after the window was set"
planted "$UNGUARDED" 'seal_unguarded' "the seal_unguarded line of the run without a window"
CH -q "REVOKE ALTER MODIFY SETTING ON default.krateo_audit_seal FROM sealer"
insert 3; sleep 1.1
OUT=$(lscript seal); RC=$?
[ "$RC" -eq 0 ] && [ "$(CH -q 'SELECT count() FROM krateo_audit_seal')" = "2" ] && pass "with the window set, the sealer needs no right to alter anything" || fail "the next run failed without the alter right (exit $RC)"
absent "$OUT" 'seal_unguarded' "...and no seal_unguarded line" "seal_unguarded with the window set"
[ "$(status)" = "ok" ] && pass "verify: ok" || fail "verify: $(status)"

echo "== a restore brings numbers back that the fresh tables already used =="
# the fresh platform wrote seals 1 and 2 (the chain above); a restore truncates the table and brings the OLD seals back, which are not the
# same rows; the next seal is number 3 on top of the old seal 2, and must not be taken for a repeat of anything.
CH -q "CREATE TABLE IF NOT EXISTS old_seals AS krateo_audit_seal"; CH -q "TRUNCATE TABLE old_seals"
CH -q "INSERT INTO old_seals (seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, seal_hash, sealed_at) SELECT seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, lower(hex(SHA256(concat(seal_hash, 'old')))), sealed_at FROM krateo_audit_seal"
CH -q "TRUNCATE TABLE krateo_audit_seal"; CH -q "INSERT INTO krateo_audit_seal SELECT * FROM old_seals"
insert 3; sleep 1.1
OUT=$(script seal); RC=$?
[ "$(CH -q 'SELECT count() FROM krateo_audit_seal WHERE seal_seq = 3')" = "1" ] && pass "after the restore seal 3 is written, not dropped" || { fail "seal 3 after a restore is missing (exit $RC)"; echo "$OUT" | tail -3; }

echo "== the first run, with two sealers at once on tables that do not exist yet =="
FR="${FIRST_ROUNDS:-30}"; f_dup=0; f_bad=0; f_exit=0
for r in $(seq 1 "$FR"); do
  for t in krateo_audit_seal krateo_audit_worm_mv krateo_audit_worm krateo_audit_checkpoint krateo_audit_signer_state; do CH -q "DROP TABLE IF EXISTS $t"; done
  CH -q "TRUNCATE TABLE krateo_audit"
  two seal /scripts/seal.sh; explain "first-run round $r"
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 1" 2>/dev/null); S=$(status)
  echo "first-run round $r: seals numbered 1: $N; sealer exits $RA $RB; verify: $S"
  { [ "$N" != "1" ] || [ "$S" != "ok" ]; } && dump_round "first-run round $r"
  [ "$N" != "1" ] && f_dup=$((f_dup+1))
  [ "$S" != "ok" ] && f_bad=$((f_bad+1))
  [ "$RA" -ne 0 ] || [ "$RB" -ne 0 ] && f_exit=$((f_exit+1))
done
[ "$f_dup" -eq 0 ] && pass "first run, two at once: exactly one seal 1 in every round" || fail "first run, two at once: $f_dup of $FR rounds without exactly one seal 1"
[ "$f_bad" -eq 0 ] && pass "first run, two at once: verify ok after every round" || fail "first run, two at once: verify not ok after $f_bad of $FR rounds"
echo "first-run rounds in which a sealer exited non-zero: $f_exit of $FR"
[ "$UNEXPLAINED" -eq 0 ] && pass "first run, two at once: every non-zero exit says why in the sealer's own line" || fail "first run, two at once: $UNEXPLAINED non-zero exits so far had no ERROR line with a status in their own output"

fi   # ONLY_RESET
# load beside the reset rounds (RESET_LOAD=1): busy loops in the server's container, nice 19, as on a busy runner
start_load_reset() { docker exec "$NAME" rm -f /tmp/stop-load; for _ in 1 2 3 4; do docker exec -d "$NAME" nice -n 19 sh -c 'while [ ! -f /tmp/stop-load ]; do :; done'; done; }

if [ -z "${ONLY_FORCED:-}" ]; then
echo "== the chain restarted by reset, with two sealers at once (the seal table is gone, the WORM table holds rows) =="
RR="${RESET_ROUNDS:-30}"; r_dup=0; r_resets=0; r_exit=0; r_hits=0; STOP_AFTER="${STOP_AFTER:-0}"   # STOP_AFTER=N: stop at the Nth red round (0: run all rounds)
[ -n "${RESET_LOAD:-}" ] && start_load_reset
# keep_hit N LABEL RS: everything the server and the two sealers said about a red round, in $RES/hit-N: both outputs in full, the server's query log of the two sealers
# (by their container host names, from the start of the round) and the part log of the seal table, the tables' state, and the clock's resolution.
keep_hit() {
  local d="$RES/hit-$1"; mkdir -p "$d"
  cp "$W/a.out" "$d/a.out"; cp "$W/b.out" "$d/b.out"
  echo "a=$A_HOST exit $RA; b=$B_HOST exit $RB; round start $3" > "$d/who.txt"
  CH -q "SYSTEM FLUSH LOGS" >/dev/null 2>&1
  CH -q "SELECT event_time_microseconds, if(client_hostname = '$A_HOST', 'a', if(client_hostname = '$B_HOST', 'b', '?')) AS sealer, type, exception_code, query_duration_ms, written_rows, substring(replaceRegexpAll(query, '[\\n ]+', ' '), 1, 260) AS q FROM system.query_log WHERE event_time_microseconds >= toDateTime64('$3', 6) - 1 AND client_hostname IN ('$A_HOST', '$B_HOST') AND type != 'QueryStart' ORDER BY event_time_microseconds FORMAT TSVWithNames" > "$d/query_log.tsv" 2>&1
  CH -q "SELECT event_time_microseconds, event_type, table, part_name, rows, error FROM system.part_log WHERE table = 'krateo_audit_seal' AND event_time_microseconds >= toDateTime64('$3', 6) - 1 ORDER BY event_time_microseconds FORMAT TSVWithNames" > "$d/part_log.tsv" 2>&1
  CH -q "SELECT * FROM krateo_audit_seal FORMAT Vertical" > "$d/seal_table.txt" 2>&1
  CH -q "SELECT now64(9) AS a, now64(9) AS b, now64(9) AS c, now64(9) AS d FROM numbers(5) FORMAT TSV" > "$d/clock.txt" 2>&1
  echo "  ---- hit $1 kept in $d (who.txt, a.out, b.out, query_log.tsv, part_log.tsv, seal_table.txt, clock.txt)"
}
for r in $(seq 1 "$RR"); do
  for t in krateo_audit_seal krateo_audit_worm_mv krateo_audit_worm krateo_audit_checkpoint krateo_audit_signer_state; do CH -q "DROP TABLE IF EXISTS $t"; done
  CH -q "TRUNCATE TABLE krateo_audit"
  script seal >/dev/null; insert 3; sleep 1.1
  CH -q "TRUNCATE TABLE krateo_audit_seal"
  RS=$(CH -q "SELECT toString(now64(6))")
  two seal /scripts/seal.sh; explain "reset round $r"
  N=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = 1"); T=$(CH -q "SELECT count() FROM krateo_audit_seal")
  C=$(cat "$W/a.out" "$W/b.out" | grep -c '"krateo.audit.status":"chain_reset"')
  echo "reset round $r: seals: $T, numbered 1: $N; chain_reset lines: $C; sealer exits $RA $RB"
  if [ "$N" != "1" ] || [ "$T" != "1" ] || [ "$C" != "1" ]; then
    dump_round "reset round $r"
    r_hits=$((r_hits+1)); keep_hit "$r_hits" "reset round $r" "$RS"
    [ "$STOP_AFTER" -gt 0 ] && [ "$r_hits" -ge "$STOP_AFTER" ] && { echo "stopping after $r_hits red rounds (STOP_AFTER)"; break; }
  fi
  [ "$N" != "1" ] || [ "$T" != "1" ] && r_dup=$((r_dup+1))
  [ "$C" != "1" ] && r_resets=$((r_resets+1))
done
[ -n "${RESET_LOAD:-}" ] && { docker exec "$NAME" touch /tmp/stop-load >/dev/null 2>&1; sleep 1; }
[ "$r_dup" -eq 0 ] && pass "reset, two at once: exactly one seal in every round" || fail "reset, two at once: $r_dup of $RR rounds without exactly one seal"
[ "$r_resets" -eq 0 ] && pass "reset, two at once: chain_reset is said once, by the sealer that wrote the seal" || fail "reset, two at once: chain_reset lines other than one in $r_resets of $RR rounds"

[ "$UNEXPLAINED" -eq 0 ] && pass "reset, two at once: every non-zero exit says why in the sealer's own line" || fail "reset, two at once: $UNEXPLAINED non-zero exits in all parts had no ERROR line with a status in their own output"

fi   # ONLY_FORCED

# ---- two sealing runs with ONE clock, forced: every clock read of the script (now64(9)) is replaced by one value handed in by the test, so that both runs start from the
# same clock reading; exactly one run
# says "sealed", the other says seal_race, and the table has one row with the number. This part is in the normal run and has its control (the mutant without the check, above).
echo "== two sealing runs started with the same clock (forced): one says sealed, the other seal_race =="
fixed_script() { # FIXED-TIME [SOURCE-SCRIPT] -> $W/scripts-mut/seal-fixed.sh
  sed "s/now64(9)/toDateTime64('$1', 9)/g" "${2:-$W/scripts/seal.sh}" > "$W/scripts-mut/seal-fixed.sh" && chmod +x "$W/scripts-mut/seal-fixed.sh"
  grep -q "now64(9)" "$W/scripts-mut/seal-fixed.sh" && { fail "the same-clock script still reads the clock"; return 1; }
  return 0
}
FC="${FORCED_ROUNDS:-5}"; fc_bad=0
for kind in reset normal; do
  for r in $(seq 1 "$FC"); do
    for t in krateo_audit_seal krateo_audit_worm_mv krateo_audit_worm krateo_audit_checkpoint krateo_audit_signer_state; do CH -q "DROP TABLE IF EXISTS $t"; done
    CH -q "TRUNCATE TABLE krateo_audit"
    script seal >/dev/null; insert 3; sleep 1.1
    [ "$kind" = "reset" ] && CH -q "TRUNCATE TABLE krateo_audit_seal"
    FIXED=$(CH -q "SELECT toString(now64(9))")
    fixed_script "$FIXED" || break 2
    two seal /scripts-mut/seal-fixed.sh; explain "same-clock $kind round $r"
    T=$(CH -q "SELECT count() FROM krateo_audit_seal"); SEQ=$([ "$kind" = "reset" ] && echo 1 || echo 2)
    NS=$(CH -q "SELECT count() FROM krateo_audit_seal WHERE seal_seq = $SEQ")
    CR=$(cat "$W/a.out" "$W/b.out" | grep -c '"krateo.audit.status":"chain_reset"')
    SD=$(cat "$W/a.out" "$W/b.out" | grep -c "^sealed seq=")
    RACE=$(cat "$W/a.out" "$W/b.out" | grep -c '"krateo.audit.status":"seal_race"')
    echo "same-clock $kind round $r: seal rows with the number: $NS; 'sealed' lines: $SD; seal_race lines: $RACE; chain_reset lines: $CR; exits $RA $RB"
    want_cr=0; [ "$kind" = "reset" ] && want_cr=1
    if [ "$NS" != "1" ] || [ "$SD" != "1" ] || [ "$RACE" != "1" ] || [ "$CR" != "$want_cr" ]; then fc_bad=$((fc_bad+1)); dump_round "same-clock $kind round $r"; fi
  done
done
# control: the same rounds with the check that compares the run's own time removed (the hash-only script above) must go red, or this part could not tell the two apart
fcc_red=0; FCC="${FORCED_CONTROL_ROUNDS:-3}"
sed -e "s/ AND window_end = toDateTime64('\$WM', 9)//" -e "s/ AND sealed_at = toDateTime64('\$SAT', 9)//" "$W/scripts/seal.sh" > "$W/scripts-mut/seal-hashonly.sh"
if grep -q "window_end = toDateTime64\|sealed_at = toDateTime64" "$W/scripts-mut/seal-hashonly.sh"; then fail "the control script still compares the window end or the run's own time"; FCC=0; fi
for r in $(seq 1 "$FCC"); do
  for t in krateo_audit_seal krateo_audit_worm_mv krateo_audit_worm krateo_audit_checkpoint krateo_audit_signer_state; do CH -q "DROP TABLE IF EXISTS $t"; done
  CH -q "TRUNCATE TABLE krateo_audit"
  script seal >/dev/null; insert 3; sleep 1.1
  FIXED=$(CH -q "SELECT toString(now64(9))")
  fixed_script "$FIXED" "$W/scripts-mut/seal-hashonly.sh" || break
  two seal /scripts-mut/seal-fixed.sh
  SD=$(cat "$W/a.out" "$W/b.out" | grep -c "^sealed seq=")
  echo "same-clock control round $r: 'sealed' lines: $SD"
  [ "$SD" != "1" ] && fcc_red=$((fcc_red+1))
done
[ "$fcc_red" -eq "$FCC" ] && pass "control: without the check on the run's own time, the same-clock rounds go red ($fcc_red of $FCC)" || fail "control: the same-clock rounds without the check were red in only $fcc_red of $FCC rounds: this part cannot tell the two apart"
[ "$fc_bad" -eq 0 ] && pass "same clock, restarted chain and normal seal: in every round one run says sealed, one says seal_race, one row has the number (a restarted chain is reported once)" || fail "same clock: $fc_bad of $((FC*2)) rounds where the outcome was not one sealed, one seal_race and one row"

[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all seal-race checks passed"
