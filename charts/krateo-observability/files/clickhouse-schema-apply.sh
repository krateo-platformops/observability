#!/bin/sh
# Applies the chart's ClickHouse schema (files/clickhouse-schema.yaml, one pair of files per step in $SCHEMA_DIR:
# <n>-<name>.guard.sql and <n>-<name>.sql). Run by the schema Job and the self-healing CronJob, as the ClickHouse user chart_ddl.
#
#  - Each step is independent: its GUARD (a SELECT that returns 1 when the step still has to run) is evaluated first, and the
#    statement runs only then. A complete schema therefore costs SELECTs only and writes NO DDL (the Replicated `default`
#    database logs every DDL statement, even a CREATE ... IF NOT EXISTS on an existing table).
#  - A guard or a statement that fails is retried with a doubling backoff (SCHEMA_BACKOFF seconds, at most 60, SCHEMA_ATTEMPTS
#    attempts), which covers a ClickHouse that is still starting or rolling and a transient error such as NOT_A_LEADER.
#    SYNTAX_ERROR (62) is not retried: it cannot pass. ACCESS_DENIED (497) is retried only for a short, bounded time after the script started
#    (SCHEMA_ACCESS_WAIT seconds, 120, every SCHEMA_ACCESS_STEP seconds, 5): the operator reloads users.d a little after the Job starts, so a
#    right granted in the same release can arrive late. After that time it fails with the server's own message, as before: a right that is
#    really missing stays red. The time is counted from the start of the script, once, not per step.
#  - A step that still fails does not stop the others. The run ends with one line per failed step and exits 1.
# Environment: CH_HOST, CH_PORT (9000), CH_USER, CLICKHOUSE_PASSWORD (read by clickhouse-client), SCHEMA_DIR (/schema).
set -u
DIR=${SCHEMA_DIR:-/schema}
ATTEMPTS=${SCHEMA_ATTEMPTS:-12}
BACKOFF=${SCHEMA_BACKOFF:-5}
ACCESS_WAIT=${SCHEMA_ACCESS_WAIT:-120}
ACCESS_STEP=${SCHEMA_ACCESS_STEP:-5}
T_START=$(date +%s)

# TIME LIMITS: no call waits without a limit. The server stops a query after CH_QUERY_TIMEOUT seconds (max_execution_time: error 159), the client
# waits ten seconds longer for that answer and gives up on its own, a connection that cannot be made ends after CH_CONNECT_TIMEOUT
# (--handshake_timeout_ms covers a server that accepts the connection and never greets), and a wall-clock cap around the client covers a
# server that greets and then goes silent. A call that ends this way prints a ClickHouse-style line (Code: 209, SOCKET_TIMEOUT) and is
# retried like any other transient error, so one hung attempt no longer takes the Job's whole deadline.
CH_QUERY_TIMEOUT=${CH_QUERY_TIMEOUT:-300}
CH_CONNECT_TIMEOUT=${CH_CONNECT_TIMEOUT:-30}
ch() {
  _hard=$(( (CH_QUERY_TIMEOUT > CH_CONNECT_TIMEOUT ? CH_QUERY_TIMEOUT : CH_CONNECT_TIMEOUT) + 15 ))
  _cw=""
  if command -v timeout >/dev/null 2>&1; then _cw="timeout -k 5 $_hard"; fi
  _cq=0
  $_cw clickhouse-client --host "$CH_HOST" --port "${CH_PORT:-9000}" --user "$CH_USER" --connect_timeout="$CH_CONNECT_TIMEOUT" --handshake_timeout_ms=$((CH_CONNECT_TIMEOUT * 1000)) --send_timeout=$((CH_QUERY_TIMEOUT + 10)) --receive_timeout=$((CH_QUERY_TIMEOUT + 10)) --max_execution_time="$CH_QUERY_TIMEOUT" "$@" || _cq=$?
  case "$_cq" in 124|137|143) echo "Code: 209. Timeout exceeded: the client was stopped after $_hard seconds without an answer (SOCKET_TIMEOUT)" >&2 ;; esac
  return "$_cq"
}

# retry <step> <what> <file>: runs the file's query; prints its output on success.
retry() {
  _step=$1; _what=$2; _file=$3; _n=1; _delay=$BACKOFF; _acc=""
  while :; do
    if _out=$(ch --query "$(cat "$_file")" 2>&1); then
      printf '%s' "$_out"
      return 0
    fi
    # a refusal for rights is repeated every few seconds: its text is printed at the first refusal and at the end only
    _quiet=""; case $_out in *"Code: 497."*) [ -n "$_acc" ] && _quiet=1 ;; esac
    _el=$(( $(date +%s) - T_START ))
    [ -n "$_quiet" ] && [ "$_el" -lt "$ACCESS_WAIT" ] || echo "schema: step $_step: $_what attempt $_n/$ATTEMPTS failed: $(printf '%s' "$_out" | tr '\n' ' ' | cut -c1-500)" >&2
    case $_out in
      *"Code: 62."*) return 1 ;;
      *"Code: 497."*)
        _el=$(( $(date +%s) - T_START ))
        if [ "$_el" -ge "$ACCESS_WAIT" ]; then
          echo "schema: step $_step: $_what: still not enough privileges (Code 497) after $_el s of waiting for the grant; giving up" >&2
          return 1
        fi
        [ -n "$_acc" ] || echo "schema: step $_step: $_what: not enough privileges (Code 497); a grant of this release may still be loading: trying again every $ACCESS_STEP s until $ACCESS_WAIT s after the start" >&2
        _acc=1
        sleep "$ACCESS_STEP"
        continue ;;
    esac
    [ "$_n" -ge "$ATTEMPTS" ] && return 1
    sleep "$_delay"
    _n=$((_n + 1)); _delay=$((_delay * 2)); [ "$_delay" -gt 60 ] && _delay=60
  done
}

applied=0; skipped=0; failed=""
for g in "$DIR"/*.guard.sql; do
  base=${g%.guard.sql}
  step=$(basename "$base")
  if ! need=$(retry "$step" guard "$g"); then
    failed="$failed $step"; continue
  fi
  if [ "$need" != "1" ]; then
    skipped=$((skipped + 1)); continue
  fi
  echo "schema: step $step: applying" >&2
  if retry "$step" statement "$base.sql" >/dev/null; then
    applied=$((applied + 1)); echo "schema: step $step: applied" >&2
  else
    failed="$failed $step"
  fi
done
echo "schema: applied $applied, already in place $skipped, failed $(printf '%s' "$failed" | wc -w | tr -d ' ')" >&2
if [ -n "$failed" ]; then
  for s in $failed; do echo "schema: FAILED step $s (its statement is in the ConfigMap key $s.sql)" >&2; done
  exit 1
fi
exit 0
