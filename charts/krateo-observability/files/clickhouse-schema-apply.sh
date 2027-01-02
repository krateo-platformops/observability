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
#  - A step may name its own login (file <n>-<name>.login holds `page_ddl`): the audit page's steps use the second login, which has rights on
#    krateo_audit that chart_ddl does not have. Its user and password come from PAGE_DDL_USER and PAGE_DDL_PASSWORD (a step that names a login
#    the pod does not have fails by name, it is never run as chart_ddl).
#  - A step may have a file <n>-<name>.each.sql: a SELECT that returns days (YYYY-MM-DD, one per line, newest first). The step's statement runs once
#    per day with @DAY@ replaced, each day timed in the log. A day whose statement times out is NOT repeated in this run (the server may still be
#    running it; the statements are idempotent and the next run starts from the days that still differ).
#    After a pass over the list the guard is asked again: a record can count from now on that did not when the list was made (it arrived meanwhile, or
#    has become old enough). The passes end when no day is left, when a pass was given the same list as the one before it, or after five; days that
#    are still left are named and counted as "not finished" in the last line. That is not a failure: the next run looks again.
#  - A step may have a file <n>-<name>.pending: a SELECT that returns 1 when the step has still to run but its condition does not hold yet. Without it
#    such a step could not be told from one that is in place. It is named, and counted as "not yet" in the last line.
#  - A step may have a file <n>-<name>.lock: a fixed query id for its statement. ClickHouse refuses a second query with the id of one that is still
#    running (Code 216), so statements that share an id never run at the same time, whichever run (Job, CronJob) sends them. There is nothing to
#    release or to expire: the id is free when the query has ended, whatever became of the client that sent it. A refused run waits
#    (SCHEMA_BUSY_STEP seconds, 5, at a time) and asks the step's guard again, for SCHEMA_BUSY_WAIT seconds in all (600).
#    Every step that changes something has one. The audit page's fills and the creation of rv_page share theirs: a fill may take long, so after that time the step is left to
#    the other run, which is not a failure (the next run of the CronJob looks again). All the others share `krateo-schema-change` (0.1.140): such a change takes seconds, so an
#    id that is held for all that time is a statement that hangs, another run's or this run's own after a timeout, and the step FAILS.
#    "a statement with its query id is running" can also mean another step with the same id.
#  - A step may have a file <n>-<name>.if: a SELECT that is asked before everything else. Anything but 1: the step does not apply to this server and counts as in place. Its guard is not sent
#    then, because a query that names a table which is not there is an error, also where its condition would be false.
#  - A step may have a file <n>-<name>.right: a CHECK GRANT, which returns 1 when the login has the right the step needs. It is asked before the guard,
#    every SCHEMA_ACCESS_STEP seconds until SCHEMA_ACCESS_WAIT seconds after the start, and without the right the step fails: a guard cannot see a table the login has no right on.
#  - A step may have a file <n>-<name>.verify: after its statement the guard is asked once more, and a guard that still says 1 fails the step.
#  - A step may have a file <n>-<name>.warn: it changes nothing. When its guard says 1, the one line its statement returns is written as `schema: WARN ...`
#    and counted as a warning in the last line; the run does not fail for it. The Job always writes it. A CronJob that runs every few minutes gets
#    SCHEMA_WARN_SECONDS, the seconds between two of its runs, and writes it only in the first run of a UTC day; its other runs write no WARN line and end
#    their last line with `not as expected N (named once a day)`.
#  - A step that still fails does not stop the others. The run ends with one line per failed step and exits 1.
# Environment: CH_HOST, CH_PORT (9000), CH_USER, CLICKHOUSE_PASSWORD (read by clickhouse-client), SCHEMA_DIR (/schema).
set -u
DIR=${SCHEMA_DIR:-/schema}
ATTEMPTS=${SCHEMA_ATTEMPTS:-12}
BACKOFF=${SCHEMA_BACKOFF:-5}
ACCESS_WAIT=${SCHEMA_ACCESS_WAIT:-120}
ACCESS_STEP=${SCHEMA_ACCESS_STEP:-5}
BUSY_WAIT=${SCHEMA_BUSY_WAIT:-600}
BUSY_STEP=${SCHEMA_BUSY_STEP:-5}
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
  # with replace_running_query the server would end the statement that holds the id instead of refusing this one
  [ -z "${STEP_LOCK:-}" ] || set -- --query_id "$STEP_LOCK" --replace_running_query=0 "$@"
  CLICKHOUSE_PASSWORD="${STEP_PASSWORD-$CLICKHOUSE_PASSWORD}" $_cw clickhouse-client --host "$CH_HOST" --port "${CH_PORT:-9000}" --user "${STEP_USER:-$CH_USER}" --connect_timeout="$CH_CONNECT_TIMEOUT" --handshake_timeout_ms=$((CH_CONNECT_TIMEOUT * 1000)) --send_timeout=$((CH_QUERY_TIMEOUT + 10)) --receive_timeout=$((CH_QUERY_TIMEOUT + 10)) --max_execution_time="$CH_QUERY_TIMEOUT" "$@" || _cq=$?
  case "$_cq" in 124|137|143) echo "Code: 209. Timeout exceeded: the client was stopped after $_hard seconds without an answer (SOCKET_TIMEOUT)" >&2 ;; esac
  return "$_cq"
}

# retry <step> <what> <file>: runs the file's query; prints its output on success and leaves it in RETRY_OUT (emptied at the start of every call).
# It runs in the main shell (not in $(...)), so its variables (_step _what _file _n _delay _acc _out _rc _quiet _el) are shared with the main loop: that
# loop reads none of them and uses its own names (_bad _filled _t0).
retry() {
  _step=$1; _what=$2; _file=$3; _n=1; _delay=$BACKOFF; _acc=""; RETRY_OUT=""
  while :; do
    if _out=$(ch --query "${QUERY_TEXT:-$(cat "$_file")}" 2>&1); then
      RETRY_OUT=$_out   # for a caller that must not run retry in a subshell (LAST_ERR would not reach the caller)
      printf '%s' "$_out"
      return 0
    else
      _rc=$?
    fi
    # a statement with this query id is still running: no error and no attempt; the caller waits and asks the guard again
    if [ -n "${STEP_LOCK:-}" ]; then case $_out in *"Code: 216."*) BUSY=1; return 1 ;; esac; fi
    LAST_ERR=$(printf '%s' "$_out" | tr '\n' ' ' | cut -c1-400 | sed -E "s/([Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd][A-Za-z_]*)[ =:'\"]+[^ ,)']*/\1=<masked>/g")
    [ -n "$LAST_ERR" ] || LAST_ERR="the client ended with status $_rc and printed nothing"
    # a refusal for rights is repeated every few seconds: its text is printed at the first refusal and at the end only
    _quiet=""; case $_out in *"Code: 497."*) [ -n "$_acc" ] && _quiet=1 ;; esac
    _el=$(( $(date +%s) - T_START ))
    [ -n "$_quiet" ] && [ "$_el" -lt "$ACCESS_WAIT" ] || echo "schema: step $_step: $_what attempt $_n/$ATTEMPTS failed: $(printf '%s' "$_out" | tr '\n' ' ' | cut -c1-500)" >&2
    case $_out in
      *"Code: 62."*) return 1 ;;
      *"Code: 159."*|*"Code: 209."*) [ -n "${NO_RETRY_TIMEOUT:-}" ] && return 1 ;;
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

# fail_step <step>: counts the step as failed and keeps the server's last answer (400 characters, anything after "password" masked) for the summary.
ERRS=""; RETRY_OUT=""
fail_step() {
  failed="$failed $1"
  ERRS="$ERRS$1|${LAST_ERR:-no error text was kept; see the lines above for this step}
"
  LAST_ERR=""
}
# wait_turn <step>: a running statement holds the step's query id. Sleeps once and returns 0 (ask the guard again), or 1 when this run has waited long enough in all.
_spent=0; _spent_change=0; _said=""; left=0; BUSY=""; STEP_LOCK=""
wait_turn() {
  # a change of the schema takes seconds: an id that is held this long is a statement that hangs (another run's, or this run's own after a timeout), so the step is a failure
  if [ "$STEP_ID" = krateo-schema-change ]; then
    if [ "$_spent_change" -ge "$BUSY_WAIT" ]; then
      LAST_ERR="a statement with the query id $STEP_ID was still running after $_spent_change s of waiting: SELECT user, elapsed, query FROM system.processes WHERE query_id = '$STEP_ID'"
      fail_step "$1"; return 1
    fi
    _spent_change=$((_spent_change + BUSY_STEP))
  elif [ "$_spent" -ge "$BUSY_WAIT" ]; then
    left=$((left + 1)); echo "schema: step $1: another run is still working on it after $_spent s of waiting; left to that run" >&2
    return 1
  else _spent=$((_spent + BUSY_STEP)); fi
  [ "$_said" = "$1" ] || echo "schema: step $1: a statement with its query id is running; waiting" >&2
  _said=$1
  sleep "$BUSY_STEP"
  return 0
}
applied=0; skipped=0; failed=""; notyet=0; unfinished=0; warned=0; quiet=0
WARN_NOW=yes
if [ "${SCHEMA_RUN:-job}" = cronjob ] && [ -n "${SCHEMA_WARN_SECONDS:-}" ] && [ $((T_START % 86400)) -ge "$SCHEMA_WARN_SECONDS" ]; then WARN_NOW=""; fi
for g in "$DIR"/*.guard.sql; do
  base=${g%.guard.sql}
  step=$(basename "$base")
  STEP_USER=""; STEP_PASSWORD=""; unset STEP_PASSWORD
  # a step with a `.only` file runs in that kind of run only (SCHEMA_RUN: job = the install/upgrade Job, cronjob = the self-healing CronJob); elsewhere it is not looked at
  if [ -f "$base.only" ] && [ "${SCHEMA_RUN:-}" != "$(cat "$base.only")" ]; then skipped=$((skipped + 1)); continue; fi
  if [ -f "$base.login" ]; then
    case $(cat "$base.login") in
      page_ddl)
        if [ -z "${PAGE_DDL_USER:-}" ] || [ -z "${PAGE_DDL_PASSWORD:-}" ]; then
          echo "schema: step $step: names the login page_ddl, which this pod has no credentials for" >&2; LAST_ERR="this pod has no credentials for the login page_ddl"; fail_step "$step"; continue
        fi
        STEP_USER=$PAGE_DDL_USER; STEP_PASSWORD=$PAGE_DDL_PASSWORD ;;
      *) echo "schema: step $step: names a login this script does not know ($(cat "$base.login" | cut -c1-40))" >&2; LAST_ERR="the step names a login this script does not know"; fail_step "$step"; continue ;;
    esac
  fi
  STEP_ID=""; [ -f "$base.lock" ] && STEP_ID=$(cat "$base.lock")
  _filled=0; _pass=0; _prev=""; _last=""; days=""
  if [ -f "$base.if" ]; then
    if ! retry "$step" condition "$base.if" >/dev/null; then fail_step "$step"; continue; fi
    [ "$RETRY_OUT" = 1 ] || { skipped=$((skipped + 1)); continue; }
  fi
  if [ -f "$base.right" ]; then
    while :; do
      if ! retry "$step" right "$base.right" >/dev/null; then fail_step "$step"; continue 2; fi
      [ "$RETRY_OUT" = 1 ] && break
      if [ $(( $(date +%s) - T_START )) -ge "$ACCESS_WAIT" ]; then LAST_ERR="the login does not have the right this step needs: $(cat "$base.right")"; fail_step "$step"; continue 2; fi
      sleep "$ACCESS_STEP"
    done
  fi
  # One round, unless a statement with this step's query id is running (BUSY): then wait and ask the guard again, because another run may have done the work,
  # or unless days were filled: then the guard is asked again (see above).
  while :; do
    BUSY=""
    # not in a $(...): its failure text (LAST_ERR) must reach fail_step. An empty answer is "nothing to do" (the step is skipped), an error is a failure.
    if ! retry "$step" guard "$g" >/dev/null; then
      fail_step "$step"; break
    fi
    need=$RETRY_OUT
    if [ "$need" != "1" ]; then
      if [ -f "$base.pending" ]; then
        if ! retry "$step" pending "$base.pending" >/dev/null; then fail_step "$step"; break; fi
        if [ "$RETRY_OUT" = 1 ]; then notyet=$((notyet + 1)); echo "schema: step $step: not yet, its condition does not hold; the next run looks again" >&2; break; fi
      fi
      if [ "$_filled" -gt 0 ]; then applied=$((applied + 1)); echo "schema: step $step: applied ($_filled days)" >&2; else skipped=$((skipped + 1)); fi
      break
    fi
    if [ -n "$_last" ]; then
      applied=$((applied + 1)); unfinished=$((unfinished + 1))
      echo "schema: step $step: applied ($_filled days), not finished: days of the last list still differ ($(echo $days | cut -c1-120)); the next run looks again" >&2
      break
    fi
    if [ -f "$base.each.sql" ]; then
      # the guard said some day still has to be filled; ask which ones (the guard's own query, again), then one statement per day
      if ! retry "$step" days "$base.each.sql" >/dev/null; then
        fail_step "$step"; break
      fi
      days=$RETRY_OUT
      _bad=""
      for day in $days; do
        case $day in
          [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
          *) echo "schema: step $step: the day list holds something that is not a date; stopping this step" >&2; LAST_ERR="the day list holds something that is not a date"; _bad=1; break ;;
        esac
        QUERY_TEXT=$(sed "s/@DAY@/$day/g" "$base.sql"); _t0=$(date +%s)
        NO_RETRY_TIMEOUT=1; STEP_LOCK=$STEP_ID
        if retry "$step ($day)" statement "$base.sql" >/dev/null; then
          _filled=$((_filled + 1)); echo "schema: step $step: day $day filled in $(( $(date +%s) - _t0 )) s" >&2
        else
          _bad=1
        fi
        QUERY_TEXT=""; unset QUERY_TEXT; NO_RETRY_TIMEOUT=""; STEP_LOCK=""
        [ -z "$_bad" ] || break
      done
      if [ -n "$BUSY" ]; then wait_turn "$step" && continue; break; fi
      if [ -n "$_bad" ]; then fail_step "$step"; break; fi
      _pass=$((_pass + 1))
      if [ "$days" = "$_prev" ] || [ "$_pass" -ge 5 ]; then _last=1; fi
      _prev=$days
      continue
    fi
    if [ -f "$base.warn" ]; then
      if [ -z "$WARN_NOW" ]; then quiet=$((quiet + 1)); break; fi
      if retry "$step" warning "$base.sql" >/dev/null; then
        # nothing returned (put right since the guard): nothing to say
        if [ -z "$RETRY_OUT" ]; then skipped=$((skipped + 1)); break; fi
        warned=$((warned + 1)); echo "schema: WARN $(printf '%s' "$RETRY_OUT" | tr '\n' ' ' | cut -c1-800)" >&2
      else
        fail_step "$step"
      fi
      break
    fi
    if [ -f "$base.report" ]; then
      # a report step changes nothing: its statement lists what to look at (one line each), the step is counted as failed with those lines as its last answer, so the run ends
      # red AFTER every other step has run (a failed step never stops the later ones)
      if retry "$step" report "$base.sql" >/dev/null; then
        # nothing listed (healed since the guard): nothing to report; the step is not a failure
        if [ -z "$RETRY_OUT" ]; then skipped=$((skipped + 1)); break; fi
        echo "schema: step $step: $(cat "$base.report")" >&2
        printf '%s\n' "$RETRY_OUT" | cut -c1-200 | head -5 | while IFS= read -r _l; do echo "schema: step $step:   $_l" >&2; done
        LAST_ERR=$(printf '%s' "$RETRY_OUT" | head -5 | tr '\n' ';' | cut -c1-400)
      fi
      fail_step "$step"; break
    fi
    echo "schema: step $step: applying" >&2
    STEP_LOCK=$STEP_ID
    if retry "$step" statement "$base.sql" >/dev/null; then
      STEP_LOCK=""   # the guard never carries the id
      if [ -f "$base.verify" ]; then
        if ! retry "$step" guard "$g" >/dev/null; then fail_step "$step"; break; fi
        if [ "$RETRY_OUT" = 1 ]; then LAST_ERR="the statement ended without an error and the guard still says 1"; fail_step "$step"; break; fi
      fi
      applied=$((applied + 1)); echo "schema: step $step: applied" >&2
    elif [ -n "$BUSY" ]; then
      STEP_LOCK=""
      wait_turn "$step" && continue
    else
      fail_step "$step"
    fi
    STEP_LOCK=""
    break
  done
done
echo "schema: applied $applied, already in place $skipped, failed $(printf '%s' "$failed" | wc -w | tr -d ' ')$([ "$left" -eq 0 ] || echo ", left to another run $left")$([ "$unfinished" -eq 0 ] || echo ", not finished $unfinished")$([ "$notyet" -eq 0 ] || echo ", not yet $notyet")$([ "$warned" -eq 0 ] || echo ", warnings $warned")$([ "$quiet" -eq 0 ] || echo ", not as expected $quiet (named once a day)")" >&2
if [ -n "$failed" ]; then
  for s in $failed; do echo "schema: FAILED step $s (its statement is in the ConfigMap key $s.sql)" >&2; done
  printf '%s' "$ERRS" | while IFS= read -r _l; do [ -n "$_l" ] && echo "schema: last answer for step ${_l%%|*}: ${_l#*|}" >&2; done
  exit 1
fi
exit 0
