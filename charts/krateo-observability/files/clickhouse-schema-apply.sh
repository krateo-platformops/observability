#!/bin/sh
# Applies the chart's ClickHouse schema (files/clickhouse-schema.yaml, one pair of files per step in $SCHEMA_DIR:
# <n>-<name>.guard.sql and <n>-<name>.sql). Run by the schema Job and the self-healing CronJob, as the ClickHouse user chart_ddl.
#
#  - Each step is independent: its GUARD (a SELECT that returns 1 when the step still has to run) is evaluated first, and the
#    statement runs only then. A complete schema therefore costs SELECTs only and writes NO DDL (the Replicated `default`
#    database logs every DDL statement, even a CREATE ... IF NOT EXISTS on an existing table).
#  - A guard or a statement that fails is retried with a doubling backoff (SCHEMA_BACKOFF seconds, at most 60, SCHEMA_ATTEMPTS
#    attempts), which covers a ClickHouse that is still starting or rolling and a transient error such as NOT_A_LEADER.
#    ACCESS_DENIED (497) and SYNTAX_ERROR (62) are not retried: they cannot pass.
#  - A step that still fails does not stop the others. The run ends with one line per failed step and exits 1.
# Environment: CH_HOST, CH_PORT (9000), CH_USER, CLICKHOUSE_PASSWORD (read by clickhouse-client), SCHEMA_DIR (/schema).
set -u
DIR=${SCHEMA_DIR:-/schema}
ATTEMPTS=${SCHEMA_ATTEMPTS:-12}
BACKOFF=${SCHEMA_BACKOFF:-5}

ch() { clickhouse-client --host "$CH_HOST" --port "${CH_PORT:-9000}" --user "$CH_USER" "$@"; }

# retry <step> <what> <file>: runs the file's query; prints its output on success.
retry() {
  _step=$1; _what=$2; _file=$3; _n=1; _delay=$BACKOFF
  while :; do
    if _out=$(ch --query "$(cat "$_file")" 2>&1); then
      printf '%s' "$_out"
      return 0
    fi
    echo "schema: step $_step: $_what attempt $_n/$ATTEMPTS failed: $(printf '%s' "$_out" | tr '\n' ' ' | cut -c1-500)" >&2
    case $_out in *"Code: 497."* | *"Code: 62."*) return 1 ;; esac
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
