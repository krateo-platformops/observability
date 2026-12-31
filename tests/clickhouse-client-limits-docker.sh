#!/usr/bin/env bash
# Time limits of the clickhouse-client calls in the Jobs of krateo-slo-rollup, krateo-portal-rollup, krateo-llm-usage-writer
# krateo-store-backup and the schema applier of krateo-observability.
#
# The scripts are rendered by helm; the limit block of each (CH_QUERY_TIMEOUT= .. the closing brace of the function) is cut out of the
# rendered script and run, as the Job runs it, in the ClickHouse image:
#   1. a listener that accepts the connection and stays silent            -> the call ends within its cap, with a Code 209 line
#   2. a real server, a query that outlasts max_execution_time            -> the server stops it (Code 159)
#   3. the same server paused (the client is connected and gets nothing)  -> the wall-clock cap ends it, Code 209 line
#   4. a stub client that prints its arguments                            -> CH_QT, CH_NOSRV and the defaults reach the command line
# Needs docker, helm, python3 with PyYAML. Output: one PASS/FAIL line per check; exit 1 when any FAIL.
# IMAGE=<clickhouse image> overrides the image (default: the digest-pinned one of krateo-slo-rollup's values).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/.." && pwd)"
W=$(mktemp -d /tmp/chlimits.XXXXXX); trap 'docker rm -f chl-listen chl-server chl-client >/dev/null 2>&1 </dev/null; docker network rm chl-net >/dev/null 2>&1 </dev/null; rm -rf "$W"' EXIT
IMAGE=${IMAGE:-$(sed -n 's/^  tag: "\(26[^"]*\)"/\1/p' "$REPO/charts/krateo-slo-rollup/values.yaml" | head -1 | sed 's|^|clickhouse/clickhouse-server:|')}
FAILS=0
ok()   { echo "PASS $*"; }
fail() { echo "FAIL $*"; FAILS=$((FAILS + 1)); }

# --- 1. render the scripts and cut the limit blocks out of them
cat > "$W/extract.py" <<'PY'
import sys, subprocess, yaml, re
chart, out, extra = sys.argv[1], sys.argv[2], sys.argv[3:]
docs = list(yaml.safe_load_all(subprocess.check_output(["helm", "template", "t", chart] + extra, stderr=subprocess.DEVNULL)))
n = 0
for d in docs:
    if d and d.get("kind") == "ConfigMap":
        for k, v in (d.get("data") or {}).items():
            if k.endswith(".sh") and "CH_QUERY_TIMEOUT=" in v:
                m = re.search(r"^CH_QUERY_TIMEOUT=.*?^\}\n", v, re.S | re.M)
                if m:
                    open("%s.%s.block.sh" % (out, k[:-3]), "w").write(m.group(0)); n += 1
                else:
                    print("no function end in", k, file=sys.stderr)
print(n)
PY
declare -a CASES=()   # file:function
add() { # chart outprefix function [helm args]
  local chart=$1 pre=$2 fn=$3; shift 3
  local n; n=$(python3 -I "$W/extract.py" "$REPO/charts/$chart" "$W/$pre" "$@" 2>"$W/$pre.err") || { fail "render $chart: $(head -c 300 "$W/$pre.err")"; return; }
  [ "$n" -ge 1 ] || { fail "render $chart: no script carries the limit block"; return; }
  for f in "$W/$pre".*.block.sh; do CASES+=("$(basename "$f"):$fn"); done
}
add krateo-slo-rollup slo CHQ
add krateo-portal-rollup portal CHQ
add krateo-llm-usage-writer llm CHQ --set enabled=true
add krateo-store-backup backup CHQ --set 's3.endpoint=http://store.example:9000' --set s3.bucket=bk --set credentials.existingSecret.name=s3keys --set clickhouse.credentialsSecret.name=chcreds --set networkPolicy.enabled=false --set 'sets[0].name=audit' --set 'sets[0].databases={db1}' --set 'sets[0].schedule=0 * * * *' --set sets[0].retentionDays=30
# the schema applier's function is `ch`, in the ConfigMap's apply.sh
add krateo-observability schema ch
[ "${#CASES[@]}" -ge 6 ] || fail "only ${#CASES[@]} limit blocks found (expected at least 6: slo, portal, llm ddl+run, backup, schema)"
printf 'cases: %s\nimage: %s\n' "${CASES[*]}" "$IMAGE"

# --- 2. the in-container runner: sources a block, calls the function once, prints rc and elapsed
cat > "$W/call.sh" <<'SH'
#!/bin/sh
# call.sh BLOCKFILE FUNCTION [args]: env CH_* come from the caller
blk=$1; fn=$2; shift 2
export CH_HOST=${CH_HOST:-127.0.0.1}
export CH_PORT=${CH_PORT:-9997}
export CH_USER=default
export CH_PASSWORD=
export CH_DB=default
export HOST=${CH_HOST:-127.0.0.1}
export CLICKHOUSE_PASSWORD=
rm -f "${CH_WORK:-/work}/ch-timeout" 2>/dev/null   # every call of this runner is a run of its own
. "$blk"
a=$(date +%s); "$fn" "$@"; rc=$?; b=$(date +%s)
echo "RC=$rc ELAPSED=$((b - a))"
SH
chmod +x "$W/call.sh"; chmod 755 "$W"

dx() { timeout 120 docker exec "$@" 2>&1 </dev/null; }

# --- 3. the silent listener
docker rm -f chl-listen >/dev/null 2>&1 </dev/null
docker run -d --name chl-listen --entrypoint sleep -v "$W:/w:ro" "$IMAGE" 3000 >/dev/null 2>&1 </dev/null || { fail "cannot start the listener container ($IMAGE)"; exit 1; }
docker exec -d chl-listen sh -c 'sleep 600 | nc -l -p 9997 >/dev/null 2>&1; sleep 600 | nc -l -p 9997 >/dev/null 2>&1' </dev/null
sleep 2
docker exec chl-listen mkdir -p /work </dev/null   # the Jobs' emptyDir
for c in "${CASES[@]}"; do
  f=${c%%:*}; fn=${c##*:}
  # a fresh listener per case: nc takes one connection
  docker exec chl-listen sh -c 'pkill nc; sleep 1; (sleep 600 | nc -l -p 9997 >/dev/null 2>&1 &)' >/dev/null 2>&1 </dev/null; sleep 2
  out=$(dx -e CH_WORK=/tmp -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 chl-listen /w/call.sh "/w/$f" "$fn" -q 'SELECT 1')
  rc=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\) ELAPSED=.*/\1/p'); el=$(printf '%s\n' "$out" | sed -n 's/^RC=.* ELAPSED=\([0-9]*\)/\1/p')
  if [ -n "$rc" ] && [ "$rc" != "0" ] && [ "${el:-99}" -le 25 ] && printf '%s' "$out" | grep -qE 'Code: 209|Code: 210|Timeout|timeout'; then
    ok "silent listener: $f ends after ${el}s (rc $rc) with a timeout line"
  else
    fail "silent listener: $f rc=${rc:-?} elapsed=${el:-?}s: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"
  fi
done

# a marker that cannot be written (no /work, or full) must not end the run: the call still returns its status and the script goes on
docker exec chl-listen sh -c 'pkill nc; sleep 1; (sleep 600 | nc -l -p 9997 >/dev/null 2>&1 &)' >/dev/null 2>&1 </dev/null; sleep 2
c=${CASES[0]}; f=${c%%:*}; fn=${c##*:}
out=$(dx -e CH_WORK=/nonexistent-dir -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 chl-listen /w/call.sh "/w/$f" "$fn" -q 'SELECT 1')
if printf '%s' "$out" | grep -q '^RC=209 ' && ! printf '%s' "$out" | grep -qi 'nonexistent'; then ok "marker not writable: $f still returns 209 and the run goes on"
else fail "marker not writable: $f: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"; fi

# --- 3b. a whole run against the silent listener: the first call that gets no answer ends the run's waiting, the rest return at once
cat > "$W/dump.py" <<'PY'
import sys, subprocess, yaml, os
chart, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
for d in yaml.safe_load_all(subprocess.check_output(["helm", "template", "t", chart], stderr=subprocess.DEVNULL)):
    if d and d.get("kind") == "ConfigMap" and (d["metadata"]["name"].endswith("-scripts") or "apply.sh" in (d.get("data") or {})):
        for k, v in d["data"].items(): open(os.path.join(out, k), "w").write(v)
PY
chmod -R a+rX "$W"
for spec in "krateo-slo-rollup slo" "krateo-portal-rollup portal"; do
  set -- $spec; chart=$1; pre=$2
  python3 -I "$W/dump.py" "$REPO/charts/$chart" "$W/run-$pre" || { fail "render $chart scripts"; continue; }
  chmod -R a+rX "$W"
  docker exec chl-listen sh -c 'rm -f /work/ch-timeout; pkill nc; sleep 1; (sleep 600 | nc -l -p 9997 >/dev/null 2>&1 &)' >/dev/null 2>&1 </dev/null; sleep 2
  out=$(timeout 150 docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9997 -e CH_USER=default -e CH_PASSWORD=x -e CH_DB=default -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 chl-listen sh -c 'a=$(date +%s); sh /w/run-'"$pre"'/apply.sh; echo "RC=$? TOTAL=$(( $(date +%s) - a ))"' 2>&1 </dev/null)
  tot=$(printf '%s\n' "$out" | sed -n 's/.*TOTAL=\([0-9]*\)$/\1/p'); n=$(printf '%s\n' "$out" | grep -c 'the run makes no further ClickHouse call')
  if [ -n "$tot" ] && [ "$tot" -le 30 ] && [ "$n" = "1" ] && ! printf '%s' "$out" | grep -q 'RC=0 '; then ok "whole run: $chart ends after ${tot}s against a silent server, one wait (a call per wait would be 11 or 12 x 18 s)"
  else fail "whole run: $chart total=${tot:-?}s waits=$n: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
done

# --- 3c. the schema applier against the silent listener: a hung call is retried (its own loop), each attempt ends at its cap, the run ends red
python3 -I "$W/dump.py" "$REPO/charts/krateo-observability" "$W/run-schema"
mkdir -p "$W/schema-dir"; echo "SELECT 1" > "$W/schema-dir/1-x.guard.sql"; echo "SELECT 1" > "$W/schema-dir/1-x.sql"; chmod -R a+rX "$W"
docker exec chl-listen sh -c 'rm -f /work/ch-timeout; pkill nc; sleep 1; (sleep 600 | nc -l -p 9997 >/dev/null 2>&1 &)' >/dev/null 2>&1 </dev/null; sleep 2
if [ -f "$W/run-schema/apply.sh" ]; then
  out=$(timeout 150 docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9997 -e CH_USER=default -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-dir -e SCHEMA_ATTEMPTS=2 -e SCHEMA_BACKOFF=1 -e CH_QUERY_TIMEOUT=1 -e CH_CONNECT_TIMEOUT=3 chl-listen sh -c 'a=$(date +%s); sh /w/run-schema/apply.sh; echo "RC=$? TOTAL=$(( $(date +%s) - a ))"' 2>&1 </dev/null)
  tot=$(printf '%s\n' "$out" | sed -n 's/.*TOTAL=\([0-9]*\)$/\1/p'); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\) .*/\1/p')
  if printf '%s' "$out" | grep -q 'attempt 1/2 failed' && printf '%s' "$out" | grep -q 'attempt 2/2 failed' && [ "${rcv:-0}" != "0" ] && [ "${tot:-99}" -le 60 ]; then ok "schema applier: both attempts end at their cap (total ${tot}s), the run ends red"
  else fail "schema applier: total=${tot:-?}s rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
else fail "render the schema applier's script"; fi

# --- 3d. the schema applier and a grant that arrives late (code 497 for a bounded time): users.d is reloaded a little after the Job starts.
# A stub client answers "Code: 497" until GRANT_AFTER seconds after its first call, then answers 1. The applier must repeat on 497 (every
# SCHEMA_ACCESS_STEP seconds, for at most SCHEMA_ACCESS_WAIT seconds after it started), log the refusal once and the end once, and fail with
# the server's own message when the grant never comes. The mutant (the repeat removed) must turn the first case red.
mkdir -p "$W/stub497"
cat > "$W/stub497/clickhouse-client" <<'SH'
#!/bin/sh
t0=/tmp/stub497.t0; [ -f "$t0" ] || date +%s > "$t0"
if [ $(( $(date +%s) - $(cat "$t0") )) -ge "${GRANT_AFTER:-20}" ]; then echo 1; exit 0; fi
echo "Code: 497. DB::Exception: chart_ddl: Not enough privileges. To execute this query, it's necessary to have the grant CREATE TABLE ON default.x. (ACCESS_DENIED)" >&2
exit 1
SH
chmod 755 "$W/stub497/clickhouse-client"
if [ -f "$W/run-schema/apply.sh" ]; then
  mkdir -p "$W/run-schema-mut"
  python3 -I - "$W/run-schema/apply.sh" "$W/run-schema-mut/apply.sh" <<'PY'
import sys
s = open(sys.argv[1]).read()
a = '        sleep "$ACCESS_STEP"\n        continue ;;'
assert s.count(a) == 1, "the repeat on 497 is not where the mutant expects it"
open(sys.argv[2], "w").write(s.replace(a, '        return 1 ;;'))
PY
  chmod -R a+rX "$W"
  run497() { # apply.sh, seconds until the grant, SCHEMA_ACCESS_WAIT
    docker exec chl-listen rm -f /tmp/stub497.t0 >/dev/null 2>&1 </dev/null
    timeout 150 docker exec -e PATH="/w/stub497:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-dir -e SCHEMA_ATTEMPTS=2 -e SCHEMA_BACKOFF=1 \
      -e SCHEMA_ACCESS_WAIT="$3" -e SCHEMA_ACCESS_STEP=5 -e GRANT_AFTER="$2" chl-listen sh -c 'a=$(date +%s); sh '"$1"'; echo "RC=$? TOTAL=$(( $(date +%s) - a ))"' 2>&1 </dev/null; }
  out=$(run497 /w/run-schema/apply.sh 20 120)
  rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\) .*/\1/p'); tot=$(printf '%s\n' "$out" | sed -n 's/.*TOTAL=\([0-9]*\)$/\1/p')
  n1=$(printf '%s\n' "$out" | grep -c 'not enough privileges (Code 497); a grant of this release may still be loading')
  if [ "${rcv:-9}" = 0 ] && [ "${tot:-0}" -ge 18 ] && [ "${tot:-99}" -le 60 ] && [ "$n1" = 1 ] && printf '%s' "$out" | grep -q 'applied 1'; then ok "schema applier: a grant that arrives after 20 s is waited for (total ${tot}s, one refusal line), the step is applied"
  else fail "schema applier, late grant: rc=${rcv:-?} total=${tot:-?}s refusal lines=$n1: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; GREEN497=0; fi
  out=$(run497 /w/run-schema/apply.sh 100000 20)
  rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\) .*/\1/p'); tot=$(printf '%s\n' "$out" | sed -n 's/.*TOTAL=\([0-9]*\)$/\1/p')
  if [ "${rcv:-0}" != 0 ] && [ "${tot:-0}" -ge 18 ] && [ "${tot:-99}" -le 40 ] && [ "$(printf '%s\n' "$out" | grep -c 'giving up')" = 1 ] && printf '%s' "$out" | grep -q 'Code: 497. DB::Exception: chart_ddl: Not enough privileges'; then ok "schema applier: a grant that never arrives: red after the limit (${tot}s), the server's own message (Code 497) in the log"
  else fail "schema applier, no grant: rc=${rcv:-?} total=${tot:-?}s: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; fi
  if [ "${GREEN497:-1}" = 1 ]; then
    out=$(run497 /w/run-schema-mut/apply.sh 20 120)
    rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\) .*/\1/p')
    if printf '%s' "$out" | grep -q '^RC=' && [ "${rcv:-0}" != 0 ] && printf '%s' "$out" | grep -q 'Code: 497'; then ok "mutant (no repeat on 497): the late-grant case ends red with the 497 message, as predicted"
    else fail "mutant (no repeat on 497) did not go red as predicted: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"; fi
  else fail "mutant not counted: the unmutated late-grant case was not green"; fi
else fail "schema applier's script not rendered: the late-grant cases did not run"; fi

# --- 3e. the schema applier's three kinds of guard answer: an empty answer is "nothing to do" (exit 0, the step is skipped: an apply before a switch is
# due must not fail), an error keeps the server's own text in the summary, and a client that fails and prints nothing says exactly that.
mkdir -p "$W/stubG"
cat > "$W/stubG/clickhouse-client" <<'SH'
#!/bin/sh
case "$STUB_MODE" in
  err) echo "Code: 47. DB::Exception: Unknown expression identifier Timestamp in scope (UNKNOWN_IDENTIFIER)" >&2; exit 1 ;;
  empty) exit 0 ;;
  silent) exit 1 ;;
esac
SH
chmod 755 "$W/stubG/clickhouse-client"; chmod -R a+rX "$W"
if [ -f "$W/run-schema/apply.sh" ]; then
  runG() { # STUB_MODE
    timeout 100 docker exec -e STUB_MODE="$1" -e PATH="/w/stubG:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-dir -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"' 2>&1 </dev/null; }
  out=$(runG empty); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'already in place 1, failed 0'; then ok "schema applier: an empty guard answer skips the step and the run exits 0"
  else fail "schema applier, empty guard answer: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
  out=$(runG err); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-0}" != 0 ] && printf '%s' "$out" | grep -q 'last answer for step 1-x: Code: 47' && ! printf '%s' "$out" | grep -q 'no answer from the server'; then ok "schema applier: a failing guard keeps the server's own text in the summary"
  else fail "schema applier, failing guard: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
  # three days in the list: the summary counts the days filled (once it said 2 for any number: the loop shared retry's attempt counter)
  mkdir -p "$W/schema-days"; echo G > "$W/schema-days/2-y.guard.sql"; echo E > "$W/schema-days/2-y.each.sql"; echo "S @DAY@" > "$W/schema-days/2-y.sql"; chmod -R a+rX "$W"
  cat > "$W/stubG/clickhouse-client" <<'SH'
#!/bin/sh
case "$STUB_MODE" in
  err) echo "Code: 47. DB::Exception: Unknown expression identifier Timestamp in scope (UNKNOWN_IDENTIFIER)" >&2; exit 1 ;;
  empty) exit 0 ;;
  silent) exit 1 ;;
  days) q=""; while [ $# -gt 0 ]; do [ "$1" = "--query" ] && q=$2; shift; done
        # the guard: 1 until the last day was sent, then 0; with STUB_STAYS always 1 (days that no statement can complete)
        case "$q" in G) if [ -z "${STUB_STAYS:-}" ] && [ -f /tmp/stubG.done ]; then echo 0; else echo 1; fi ;; "S 2026-12-01") touch /tmp/stubG.done; echo ok ;; P) echo 1 ;; E) printf '2026-12-01\n2026-12-02\n2026-12-03\n' ;; *) echo ok ;; esac ;;
esac
SH
  out=$(timeout 100 docker exec -e STUB_MODE=days -e PATH="/w/stubG:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-days -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"' 2>&1 </dev/null); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'step 2-y: applied (3 days)'; then ok "schema applier: three days filled are counted as three"
  else fail "schema applier, day count: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
  docker exec chl-listen rm -f /tmp/stubG.done >/dev/null 2>&1 </dev/null
  out=$(timeout 100 docker exec -e STUB_MODE=days -e STUB_STAYS=1 -e PATH="/w/stubG:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-days -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"' 2>&1 </dev/null); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'failed 0, not finished 1' && [ "$(printf '%s\n' "$out" | grep -c 'day 2026-12-03 filled')" = 2 ]; then ok "schema applier: a list of days that does not change ends after two passes, and the run says that it is not finished"
  else fail "schema applier, a list that stays: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
  # a step whose condition does not hold yet: the guard says 0, the .pending query says 1
  mkdir -p "$W/schema-pending"; echo N > "$W/schema-pending/4-w.guard.sql"; echo S > "$W/schema-pending/4-w.sql"; echo P > "$W/schema-pending/4-w.pending"; chmod -R a+rX "$W"
  out=$(timeout 100 docker exec -e STUB_MODE=days -e PATH="/w/stubG:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-pending -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"' 2>&1 </dev/null); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'step 4-w: not yet' && printf '%s' "$out" | grep -q 'already in place 0, failed 0, not yet 1'; then ok "schema applier: a step whose condition does not hold yet is named, not counted as in place"
  else fail "schema applier, not yet: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
  out=$(runG silent); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-0}" != 0 ] && printf '%s' "$out" | grep -q 'last answer for step 1-x: the client ended with status 1 and printed nothing'; then ok "schema applier: a client that fails and prints nothing is told apart from an empty answer"
  else fail "schema applier, silent failure: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-400)"; fi
fi

# --- 3f. the schema applier and a step whose query id is in use (Code 216): the run waits and asks the guard again, without counting an attempt; after SCHEMA_BUSY_WAIT
# seconds it leaves a step with an id of its own (the page's fills) to the other run and stays green. Only the statement carries the id, never the guard.
# A step with the id that all changes of the schema share fails then, also when the statement that holds the id is the run's own: the first try ended with a timeout (Code 209) and the
# server is still at work on it. Every step of that id fails by name, and a step without it is still applied. The mutant (the old rule for that id) must stay green there.
mkdir -p "$W/stub216" "$W/schema-lock"; echo G > "$W/schema-lock/3-z.guard.sql"; echo S > "$W/schema-lock/3-z.sql"; echo one-at-a-time > "$W/schema-lock/3-z.lock"
cat > "$W/stub216/clickhouse-client" <<'SH'
#!/bin/sh
q=""; id=""; rep=""; while [ $# -gt 0 ]; do case "$1" in --query) q=$2 ;; --query_id) id=$2 ;; --replace_running_query=0) rep=0 ;; esac; shift; done
if [ "$q" = G ]; then [ -z "$id" ] || { echo "the guard carries an id" >&2; exit 1; }; echo 1; exit 0; fi
[ "$id" = one-at-a-time ] || { echo "the statement carries no id" >&2; exit 1; }
[ "$rep" = 0 ] || { echo "the statement may take the place of a running one" >&2; exit 1; }
n=$(cat /tmp/stub216.n 2>/dev/null || echo 0); echo $((n + 1)) > /tmp/stub216.n
if [ "$n" -lt "$BUSY_TIMES" ]; then echo "Code: 216. DB::Exception: Received from 127.0.0.1:9000. DB::Exception: Query with id = one-at-a-time is already running. (QUERY_WITH_SAME_ID_IS_ALREADY_RUNNING)" >&2; exit 216; fi
echo done
SH
chmod 755 "$W/stub216/clickhouse-client"; chmod -R a+rX "$W"
if [ -f "$W/run-schema/apply.sh" ]; then
  run216() { # how often the id is in use, SCHEMA_BUSY_WAIT
    docker exec chl-listen rm -f /tmp/stub216.n >/dev/null 2>&1 </dev/null
    timeout 100 docker exec -e BUSY_TIMES="$1" -e PATH="/w/stub216:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-lock -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      -e SCHEMA_BUSY_WAIT="$2" -e SCHEMA_BUSY_STEP=1 chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"' 2>&1 </dev/null; }
  out=$(run216 3 60); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'applied 1, already in place 0, failed 0$' && [ "$(printf '%s\n' "$out" | grep -c 'a statement with its query id is running; waiting')" = 1 ] && ! printf '%s' "$out" | grep -q 'attempt'; then ok "schema applier: a query id in use three times is waited for, one line, no attempt counted, then the step is applied"
  else fail "schema applier, id in use: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; fi
  out=$(run216 100000 3); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'failed 0, left to another run 1'; then ok "schema applier: a query id that stays in use: the step is left to the other run, the run exits 0"
  else fail "schema applier, id stays in use: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; fi
  # two changes of the schema that hang and one step without an id behind them
  mkdir -p "$W/stubhang" "$W/schema-hang" "$W/run-schema-old"
  for s in 1-a 2-b; do echo G > "$W/schema-hang/$s.guard.sql"; echo S > "$W/schema-hang/$s.sql"; echo krateo-schema-change > "$W/schema-hang/$s.lock"; done
  echo G > "$W/schema-hang/3-c.guard.sql"; echo S > "$W/schema-hang/3-c.sql"
  cat > "$W/stubhang/clickhouse-client" <<'SH'
#!/bin/sh
q=""; id=""; while [ $# -gt 0 ]; do case "$1" in --query) q=$2 ;; --query_id) id=$2 ;; esac; shift; done
if [ "$q" = G ]; then [ -z "$id" ] || { echo "the guard carries an id" >&2; exit 1; }; echo 1; exit 0; fi
[ -n "$id" ] || { echo done; exit 0; }
if [ ! -f /tmp/stubhang.sent ]; then touch /tmp/stubhang.sent; echo "Code: 209. DB::NetException: Timeout exceeded while reading from socket. (SOCKET_TIMEOUT)" >&2; exit 209; fi
echo "Code: 216. DB::Exception: Received from 127.0.0.1:9000. DB::Exception: Query with id = $id is already running. (QUERY_WITH_SAME_ID_IS_ALREADY_RUNNING)" >&2; exit 216
SH
  python3 -I - "$W/run-schema/apply.sh" "$W/run-schema-old/apply.sh" <<'PY'
import sys
s = open(sys.argv[1]).read()
a = 'if [ "$STEP_ID" = krateo-schema-change ]; then'
assert s.count(a) == 1, "the rule for the shared id is not where the mutant expects it"
open(sys.argv[2], "w").write(s.replace(a, "if false; then"))
PY
  chmod 755 "$W/stubhang/clickhouse-client"; chmod -R a+rX "$W"
  runhang() { # folder of apply.sh
    docker exec chl-listen rm -f /tmp/stubhang.sent >/dev/null 2>&1 </dev/null
    timeout 100 docker exec -e PATH="/w/stubhang:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-hang -e SCHEMA_ATTEMPTS=3 -e SCHEMA_BACKOFF=1 \
      -e SCHEMA_BUSY_WAIT=3 -e SCHEMA_BUSY_STEP=1 chl-listen sh -c 'sh /w/'"$1"'/apply.sh; echo "RC=$?"' 2>&1 </dev/null; }
  out=$(runhang run-schema); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 1 ] && [ "$(printf '%s\n' "$out" | grep -cE '^schema: FAILED step (1-a|2-b) ')" = 2 ] && printf '%s' "$out" | grep -q 'last answer for step 1-a: a statement with the query id krateo-schema-change was still running after 3 s' \
     && printf '%s' "$out" | grep -q 'step 3-c: applied' && ! printf '%s' "$out" | grep -q 'left to another run'; then ok "schema applier: a change of the schema that hangs: its step and the next one of that id fail by name, the other step is applied, the run ends red"
  else fail "schema applier, a change that hangs: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-700)"; fi
  out=$(runhang run-schema-old); rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p')
  if [ "${rcv:-9}" = 0 ] && printf '%s' "$out" | grep -q 'failed 0, left to another run 2'; then ok "mutant (the old rule for that id): the same case ends green, as predicted"
  else fail "mutant (the old rule for that id) did not behave as predicted: rc=${rcv:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; fi

  # --- 3g. a step that names the right it needs (.right) and is looked at again after its statement (.verify). The stub answers R (the right), P (still to run), G (the guard) and S.
  mkdir -p "$W/stubright" "$W/schema-right"
  echo G > "$W/schema-right/1-r.guard.sql"; echo S > "$W/schema-right/1-r.sql"; echo R > "$W/schema-right/1-r.right"; echo P > "$W/schema-right/1-r.pending"; echo true > "$W/schema-right/1-r.verify"
  cat > "$W/stubright/clickhouse-client" <<'SH'
#!/bin/sh
q=""; while [ $# -gt 0 ]; do [ "$1" = "--query" ] && q=$2; shift; done
echo "$q" >> /tmp/stubright.log
[ -f /tmp/stubright.t0 ] || date +%s > /tmp/stubright.t0
case "$q" in
  R) if [ $(( $(date +%s) - $(cat /tmp/stubright.t0) )) -ge "${RIGHT_AFTER:-0}" ]; then echo 1; else echo 0; fi ;;
  G) if [ -n "${NO_TABLE:-}" ] || { [ -f /tmp/stubright.made ] && [ -z "${WITHOUT_EFFECT:-}" ]; }; then echo 0; else echo 1; fi ;;
  P) echo "${NO_TABLE:-0}" ;;
  S) touch /tmp/stubright.made ;;
esac
SH
  chmod 755 "$W/stubright/clickhouse-client"; chmod -R a+rX "$W"
  runright() { # SCHEMA_ACCESS_WAIT, then the stub's variables
    _wait=$1; shift
    docker exec chl-listen sh -c 'rm -f /tmp/stubright.*' >/dev/null 2>&1 </dev/null
    timeout 100 docker exec "$@" -e PATH="/w/stubright:/usr/bin:/bin" -e CH_HOST=127.0.0.1 -e CH_USER=chart_ddl -e CLICKHOUSE_PASSWORD= -e SCHEMA_DIR=/w/schema-right -e SCHEMA_ATTEMPTS=1 -e SCHEMA_BACKOFF=1 \
      -e SCHEMA_ACCESS_WAIT="$_wait" -e SCHEMA_ACCESS_STEP=1 chl-listen sh -c 'sh /w/run-schema/apply.sh; echo "RC=$?"; echo "SENT=$(grep -c "^S" /tmp/stubright.log)"' 2>&1 </dev/null; }
  judge() { # what, exit code, statements sent, text in the output
    rcv=$(printf '%s\n' "$out" | sed -n 's/^RC=\([0-9]*\)$/\1/p'); sent=$(printf '%s\n' "$out" | sed -n 's/^SENT=\([0-9]*\)$/\1/p')
    if [ "${rcv:-9}" = "$2" ] && [ "${sent:-9}" = "$3" ] && printf '%s' "$out" | grep -qF "$4"; then ok "schema applier: $1"
    else fail "schema applier: $1: rc=${rcv:-?}, statements sent ${sent:-?}: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-500)"; fi; }
  out=$(runright 30 -e RIGHT_AFTER=4); judge "a right that arrives after 4 s is waited for, then the step is applied" 0 1 'applied 1, already in place 0, failed 0'
  out=$(runright 3 -e RIGHT_AFTER=100000); judge "a right that never arrives: the step fails and names it, its statement is not sent" 1 0 'last answer for step 1-r: the login does not have the right this step needs: R'
  out=$(runright 3 -e NO_TABLE=1); judge "the right is there and the table is not: not yet, no statement" 0 0 'already in place 0, failed 0, not yet 1'
  out=$(runright 3 -e WITHOUT_EFFECT=1); judge "a statement without an effect is a failure" 1 1 'last answer for step 1-r: the statement ended without an error and the guard still says 1'
else fail "schema applier's script not rendered: the query id cases did not run"; fi

# --- 4. a real server: the server's own limit, then a paused server
docker rm -f chl-server >/dev/null 2>&1 </dev/null
# The client runs in a container of its own, over a network: pausing the server must not freeze the client and its timeout with it.
docker network create chl-net >/dev/null 2>&1 </dev/null
docker rm -f chl-client >/dev/null 2>&1 </dev/null
docker run -d --name chl-server --network chl-net -e CLICKHOUSE_SKIP_USER_SETUP=1 -v "$W:/w:ro" "$IMAGE" >/dev/null 2>&1 </dev/null || { fail "cannot start the ClickHouse server"; }
docker run -d --name chl-client --network chl-net --entrypoint sleep -v "$W:/w:ro" "$IMAGE" 3000 >/dev/null 2>&1 </dev/null || { fail "cannot start the client container"; }
for _ in $(seq 1 60); do docker exec chl-server clickhouse-client -q 'SELECT 1' >/dev/null 2>&1 </dev/null && break; sleep 2; done
if docker exec chl-server clickhouse-client -q 'SELECT 1' >/dev/null 2>&1 </dev/null; then
  for c in "${CASES[@]}"; do
    f=${c%%:*}; fn=${c##*:}
    out=$(dx -e CH_HOST=chl-server -e CH_PORT=9000 -e CH_QUERY_TIMEOUT=2 -e CH_CONNECT_TIMEOUT=3 chl-client /w/call.sh "/w/$f" "$fn" -q 'SELECT sleepEachRow(1) FROM numbers(5) SETTINGS max_block_size = 1 FORMAT Null')
    if printf '%s' "$out" | grep -q 'Code: 159' && ! printf '%s' "$out" | grep -q 'RC=0'; then ok "server limit: $f the server stops the query (Code 159)"
    else fail "server limit: $f: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"; fi
  done
  # paused server: the client is connected, the server never answers
  c=${CASES[0]}; f=${c%%:*}; fn=${c##*:}
  ( dx -e CH_HOST=chl-server -e CH_PORT=9000 -e CH_QUERY_TIMEOUT=2 -e CH_CONNECT_TIMEOUT=3 chl-client /w/call.sh "/w/$f" "$fn" -q 'SELECT sleepEachRow(1) FROM numbers(30) SETTINGS max_block_size = 1, max_execution_time = 0 FORMAT Null' > "$W/paused.out" ) &
  sleep 2; docker pause chl-server >/dev/null 2>&1 </dev/null
  wait; docker unpause chl-server >/dev/null 2>&1 </dev/null
  el=$(sed -n 's/^RC=.* ELAPSED=\([0-9]*\)/\1/p' "$W/paused.out")
  # the block adds its own --max_execution_time after "$@"; the later setting wins for the server, the wall-clock cap is what this checks
  if grep -qE 'Code: 209|Timeout' "$W/paused.out" && [ "${el:-99}" -le 40 ]; then ok "paused server: $f ends after ${el}s with a timeout line"
  else fail "paused server: $f elapsed=${el:-?}: $(tr '\n' ' ' < "$W/paused.out" | cut -c1-300)"; fi
fi

# --- 5. a stub client prints its arguments: per-call limit, no server limit, defaults
mkdir -p "$W/stub"; printf '#!/bin/sh\necho "ARGS $*"\n' > "$W/stub/clickhouse-client"; chmod 755 "$W/stub/clickhouse-client"
for c in "${CASES[@]}"; do
  f=${c%%:*}; fn=${c##*:}
  case $fn in CHQ) ;; *) continue;; esac
  a=$(docker exec -e PATH="/w/stub:/usr/bin:/bin" -e CH_QUERY_TIMEOUT=9 -e CH_CONNECT_TIMEOUT=4 chl-listen /w/call.sh "/w/$f" "$fn" -q 'SELECT 1' 2>&1 </dev/null)
  case $a in *--max_execution_time=9*--*|*--max_execution_time=9\ *) ok "stub: $f sends --max_execution_time=9 and --connect_timeout=4";; *) fail "stub default: $f: $a";; esac
  printf '%s' "$a" | grep -q -- '--connect_timeout=4 ' || fail "stub: $f lacks --connect_timeout=4: $a"
  printf '%s' "$a" | grep -q -- '--handshake_timeout_ms=4000' || fail "stub: $f lacks --handshake_timeout_ms=4000: $a"
  a=$(docker exec -e PATH="/w/stub:/usr/bin:/bin" -e CH_QUERY_TIMEOUT=9 -e CH_CONNECT_TIMEOUT=4 -e CH_QT=77 chl-listen /w/call.sh "/w/$f" "$fn" -q 'SELECT 1' 2>&1 </dev/null)
  case $a in *--max_execution_time=77\ *) ok "stub: $f CH_QT=77 overrides the query limit";; *) fail "stub CH_QT: $f: $a";; esac
  a=$(docker exec -e PATH="/w/stub:/usr/bin:/bin" -e CH_QUERY_TIMEOUT=9 -e CH_CONNECT_TIMEOUT=4 -e CH_NOSRV=1 chl-listen /w/call.sh "/w/$f" "$fn" -q 'SELECT 1' 2>&1 </dev/null)
  case $a in *max_execution_time*) fail "stub CH_NOSRV: $f still sends max_execution_time: $a";; *) ok "stub: $f CH_NOSRV=1 sends no max_execution_time";; esac
done

echo "failures: $FAILS"
[ "$FAILS" -eq 0 ]
