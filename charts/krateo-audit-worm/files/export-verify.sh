#!/bin/sh
# shellcheck disable=SC1091,SC2015,SC2059
# The verifier's database half (ClickHouse image). It compares what the export RECORDED with what the store HOLDS, with the reader's key (the
# other container, export-ship.sh in reader mode), and writes its answer to its own table, krateo_audit_export_verify. It cannot write the
# writer's table and the writer cannot write this one: a day is verified only by this job.
#
# Per day (oldest-unverified first) and per recorded object it asks the reader to look at EVERY version of the object: how many carry the
# recorded sha256, how many do not, and whether the ones that do have the lock that was recorded (earlier AND later are findings). Result of a day:
#   unreadable  the store could not be read: never verified, never a reason to upload anything
#   differs     a recorded object has no version with the recorded sha256 (missing or squatted): the next export run puts it again
#   retention   a version's retain-until or mode is not what was recorded (earlier, later, none, weaker)
#   foreign     everything recorded is there and right, other versions exist too: the evidence is intact, an incident is open
#   incomplete  a check the store could not answer (not_checked lists which): never counted as passed unless allowUnchecked says so
#   verified    every recorded object is there, right, locked as recorded, and nothing else
#
# Environment: CH_HOST CH_PORT CH_DB, CLICKHOUSE_USER and CLICKHOUSE_PASSWORD (the verifier's login), EXPORT_TABLE VERIFY_TABLE,
# VERIFY_MAX_DAYS VERIFY_RECHECK_SECONDS VERIFY_WITHIN_SECONDS VERIFY_ALLOW_UNCHECKED (space separated: retention list_versions).
set -u
. /scripts/export-lib.sh
EVENT_NAME=krateo.audit.export.verify
EVENT_SERVICE=krateo-audit-verifier
export EVENT_NAME EVENT_SERVICE

W=/work
Q=$W/q
TAB=$(printf '\t')
mkdir -p "$Q"

CHQ() { clickhouse-client --host "$CH_HOST" --port "$CH_PORT" --database "$CH_DB" --history_file=/dev/null "$@" </dev/null 2>"$W/ch.err"; }

N_NEW=0 N_FVER=0 N_DAYS=0 N_VERIFIED=0 N_DIFFERS=0 N_FOREIGN=0 N_RETENTION=0 N_UNREADABLE=0 N_INCOMPLETE=0 FAIL_REASON="" FAIL_TEXT="" ENDED=0 SHIP_USED=0 TASKN=0 WAITING=""

finish() {
  # the store container is running whether or not a day needed it: it is always told to end
  if [ "$ENDED" = 0 ]; then
    ENDED=1
    mktask 'op=end\n'
    _i=0
    while [ ! -f "$W/ship.exited" ] && [ "$_i" -lt 1500 ]; do sleep 0.2; _i=$((_i + 1)); done
  fi
  # days uploaded more than VERIFY_WITHIN_SECONDS ago that are still not verified (or incomplete only by choice): what the alert reads
  _late=$(CHQ -q "SELECT count() FROM (SELECT day, argMax(manifest_sha256, recorded_at) AS msha, min(recorded_at) AS first_at FROM $EXPORT_TABLE GROUP BY day) e
                  LEFT JOIN (SELECT day, argMax(manifest_sha256, recorded_at) AS vm, argMax(result, recorded_at) AS vr FROM $VERIFY_TABLE GROUP BY day) v ON e.day = v.day
                  WHERE e.first_at < now64(3) - INTERVAL $VERIFY_WITHIN_SECONDS SECOND AND NOT (v.vm = e.msha AND v.vr IN ('verified', 'foreign'))" 2>/dev/null) || _late=""
  case "$_late" in '' | *[!0-9]*) _late=unknown ;; esac
  _find=$((N_DIFFERS + N_FOREIGN + N_RETENTION))
  _extra=$(printf ',"krateo.audit.export.verify.days":"%s","krateo.audit.export.verify.verified":"%s","krateo.audit.export.verify.differs":"%s","krateo.audit.export.verify.foreign":"%s","krateo.audit.export.verify.retention":"%s","krateo.audit.export.verify.unreadable":"%s","krateo.audit.export.verify.incomplete":"%s","krateo.audit.export.verify.findings":"%s","krateo.audit.export.verify.new_findings":"%s","krateo.audit.export.verify.foreign_versions":"%s","krateo.audit.export.verify.late":"%s"' \
    "$N_DAYS" "$N_VERIFIED" "$N_DIFFERS" "$N_FOREIGN" "$N_RETENTION" "$N_UNREADABLE" "$N_INCOMPLETE" "$_find" "$N_NEW" "$N_FVER" "$_late")
  if [ -n "$FAIL_REASON" ]; then
    emit_line ERROR failed "$FAIL_REASON" "$FAIL_TEXT" "$_extra"
    exit 1
  fi
  if [ "$N_UNREADABLE" -gt 0 ]; then emit_line WARN failed store_unreadable "the store could not be read for $N_UNREADABLE day(s)" "$_extra"; exit 1; fi
  if [ -n "$WAITING" ]; then emit_line INFO waiting "$WAITING" "" "$_extra"
  elif [ "$N_DAYS" = 0 ]; then emit_line INFO idle "" "" "$_extra"
  else emit_line INFO success "" "" "$_extra"; fi
  exit 0
}
die() { FAIL_REASON=$1; FAIL_TEXT=${2:-}; finish; }
chdie() { die "$1" "$(head -c 300 "$W/ch.err" 2>/dev/null)"; }
trap 'if [ "$ENDED" = 0 ] && [ -z "$FAIL_REASON" ]; then FAIL_REASON=verifier_interrupted; finish; fi' INT TERM

mktask() {
  TASKN=$((TASKN + 1))
  _n=$(printf '%06d' "$TASKN")
  printf "$@" >"$Q/$_n.tmp" && mv "$Q/$_n.tmp" "$Q/$_n.task"
  SHIP_USED=1
}
result_of() { sed -n "s/^$2=//p" "$Q/$(printf '%06d' "$1").result" | head -1; }
wait_result() { # N: block until the task is answered (a verify task is always answered ok; a failure of the helper itself ends the run)
  _w=$(printf '%06d' "$1")
  _i=0
  while [ ! -f "$Q/$_w.result" ]; do
    if [ -f "$W/ship.exited" ] && [ ! -f "$Q/$_w.result" ]; then die store_helper_exited "the store helper ended before task $1 was answered"; fi
    sleep 0.2; _i=$((_i + 1))
    [ "$_i" -lt 9000 ] || die store_timeout "no answer for task $1 in 30 minutes"
  done
  [ "$(result_of "$1" status)" = ok ] || die "$(result_of "$1" reason)" "$(result_of "$1" text)"
}
ship_ready() {
  SHIP_USED=1 # from here the helper is running: a run that ends below must tell it to end too
  _i=0
  while [ ! -f "$W/ship.ready" ]; do
    [ ! -f "$W/ship.exited" ] || die store_helper_exited "the store helper ended before it was ready"
    sleep 0.2; _i=$((_i + 1))
    [ "$_i" -lt 1500 ] || die store_timeout "the store helper was not ready in 5 minutes"
  done
  [ "$(sed -n 's/^status=//p' "$W/ship.ready")" = ok ] || die "$(sed -n 's/^reason=//p' "$W/ship.ready")" "$(sed -n 's/^text=//p' "$W/ship.ready")"
}
isnum() { case "$1" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }
ishex() { case "$1" in '' | *[!0-9a-f]*) return 1 ;; *) [ "${#1}" = 64 ] ;; esac; }
dayname() { printf '%s' "$1" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'; }

has() {
  R=$(CHQ -q "SELECT count() FROM system.tables WHERE database = currentDatabase() AND name = '$1'") || chdie clickhouse_unreachable
  case "$R" in 0 | 1) ;; *) die clickhouse_unexpected_answer "has $1: $R" ;; esac
}
has "$EXPORT_TABLE"; _hx=$R
if [ "$_hx" != 1 ]; then WAITING=no_export; finish; fi
has "$VERIFY_TABLE"; _hv=$R
if [ "$_hv" = 0 ]; then
  CHQ -q "CREATE TABLE IF NOT EXISTS $VERIFY_TABLE (
      day Date, recorded_at DateTime64(3, 'UTC'), manifest_sha256 String, result LowCardinality(String), detail String,
      objects_checked UInt32, versions_seen UInt32, foreign_versions UInt32, missing Array(String), not_checked Array(String), foreign_ids Array(String)
    ) ENGINE = MergeTree ORDER BY (day, recorded_at)" || chdie verify_table_not_created
  echo "created $VERIFY_TABLE" >&2
fi

# the days to look at: never verified, verified against another manifest, uploaded again since, or last looked at a long time ago (oldest look first)
CHQ -q "SELECT toString(e.day), e.msha, arrayStringConcat(e.objs, ';'), e.lstate, e.lmode, if(e.lstate = 'locked', formatDateTime(fromUnixTimestamp64Nano(toInt64(e.ru)), '%Y-%m-%dT%H:%i:%SZ', 'UTC'), '') FROM
          (SELECT day, argMax(manifest_sha256, recorded_at) AS msha, argMax(objects, recorded_at) AS objs, argMax(lock_state, recorded_at) AS lstate,
                  argMax(lock_mode, recorded_at) AS lmode, argMax(retain_until_ns, recorded_at) AS ru, max(recorded_at) AS et FROM $EXPORT_TABLE GROUP BY day) e
          LEFT JOIN
          (SELECT day, argMax(manifest_sha256, recorded_at) AS vm, max(recorded_at) AS vt FROM $VERIFY_TABLE GROUP BY day) v ON e.day = v.day
          WHERE v.vm != e.msha OR v.vt < e.et OR v.vt < now64(3) - INTERVAL $VERIFY_RECHECK_SECONDS SECOND
          ORDER BY v.vt ASC, e.day ASC LIMIT $VERIFY_MAX_DAYS FORMAT TSV" >"$W/days.tsv" || chdie clickhouse_query_failed

while IFS="$TAB" read -r DAY MSHA OBJS _LSTATE LMODE RET; do
  [ -n "$DAY" ] || continue
  dayname "$DAY" && ishex "$MSHA" || die clickhouse_unexpected_answer "a day to verify"
  [ "$SHIP_USED" = 1 ] || ship_ready
  SHIP_USED=1
  _first=""
  OLDIFS=$IFS
  IFS=';'
  for _o in $OBJS; do
    IFS=$OLDIFS
    _k=${_o%%|*}; _r=${_o#*|}; _b=${_r%%|*}; _s=${_r#*|}
    ishex "$_s" && isnum "$_b" || die bookkeeping_malformed "an object of $DAY"
    mktask 'op=verify\nkey=%s\nbytes=%s\nsha256=%s\nretain=%s\nmode=%s\n' "$_k" "$_b" "$_s" "$RET" "$LMODE"
    _first=${_first:-$TASKN}
    IFS=';'
  done
  IFS=$OLDIFS
  # the answers
  RES=verified; MISSING=""; NOTC=""; NOBJ=0; NVER=0; NFOR=0; DETAIL=""; FIDS=""
  # what the last look at this day saw: a finding is NEW when its result changed or a foreign version appeared since; an old, locked squatter's version
  # cannot be removed and must not ring for ever, but a second one must
  _prev=$(CHQ -q "SELECT concat(argMax(result, recorded_at), ' ', arrayStringConcat(argMax(foreign_ids, recorded_at), ',')) FROM $VERIFY_TABLE WHERE day = toDate('$DAY') GROUP BY day") || chdie clickhouse_query_failed
  PREV_RES=${_prev%% *}; PREV_FIDS=""
  case "$_prev" in *" "*) PREV_FIDS=${_prev#* } ;; esac
  _k=${_first:-1}
  [ -n "$_first" ] || _k=$((TASKN + 1))
  _idx=0
  OLDIFS=$IFS
  IFS=';'
  for _o in $OBJS; do
    IFS=$OLDIFS
    _key=${_o%%|*}
    wait_result "$_k"
    NOBJ=$((NOBJ + 1))
    _un=$(result_of "$_k" unreadable)
    if [ -n "$_un" ]; then RES=unreadable; DETAIL="$_key: $_un"; IFS=';'; _k=$((_k + 1)); continue; fi
    _m=$(result_of "$_k" matching); _f=$(result_of "$_k" foreign); _v=$(result_of "$_k" versions)
    _re=$(result_of "$_k" ret_early); _rl=$(result_of "$_k" ret_late); _rn=$(result_of "$_k" ret_none); _rw=$(result_of "$_k" ret_weak); _rok=$(result_of "$_k" ret_ok); _uc=$(result_of "$_k" unchecked)
    NVER=$((NVER + _v)); NFOR=$((NFOR + _f))
    _fi=$(result_of "$_k" foreign_ids)
    [ -z "$_fi" ] || FIDS="${FIDS:+$FIDS,}$_fi"
    [ -z "$_uc" ] || case " $NOTC " in *" $_uc "*) ;; *) NOTC="${NOTC:+$NOTC }$_uc" ;; esac
    if [ "$_m" = 0 ]; then
      MISSING="${MISSING:+$MISSING;}$_key"
      [ "$RES" = unreadable ] || RES=differs
    elif [ "$((_re + _rl + _rn + _rw))" -gt 0 ] && [ "${_rok:-0}" = 0 ]; then
      # (an extra identical version with another lock does not matter while one version has the recorded lock: that one is the evidence)
      DETAIL="${DETAIL:+$DETAIL, }$_key retain early $_re later $_rl none $_rn weaker $_rw"
      [ "$RES" = verified ] || [ "$RES" = foreign ] || [ "$RES" = incomplete ] && RES=retention
    elif [ "$_f" -gt 0 ]; then
      DETAIL="${DETAIL:+$DETAIL, }$_key has $_f version(s) with other content"
      [ "$RES" != verified ] || RES=foreign
    fi
    IFS=';'
    _k=$((_k + 1))
  done
  IFS=$OLDIFS
  # a check the store could not make is never a pass, unless the operator said it may be left out
  if [ -n "$NOTC" ] && { [ "$RES" = verified ] || [ "$RES" = foreign ]; }; then
    for _c in $(printf '%s' "$NOTC" | tr '+' ' '); do
      case " $VERIFY_ALLOW_UNCHECKED " in *" $_c "*) ;; *) RES=incomplete ;; esac
    done
  fi
  # new findings: a changed result among the bad ones, or foreign version ids the last row did not have
  NEWF=0
  case "$RES" in
    differs | retention | foreign)
      [ "$PREV_RES" = "$RES" ] || NEWF=1
      OLDIFS=$IFS; IFS=','
      for _id in $FIDS; do
        case ",$PREV_FIDS," in *",$_id,"*) ;; *) NEWF=1 ;; esac
      done
      IFS=$OLDIFS ;;
  esac
  N_NEW=$((N_NEW + NEWF)); N_FVER=$((N_FVER + NFOR))
  _fa="[]"
  if [ -n "$FIDS" ]; then _fa="['$(printf '%s' "$FIDS" | sed "s/,/','/g")']"; fi
  _nc="[]"
  if [ -n "$NOTC" ]; then _nc="['$(printf '%s' "$NOTC" | tr ' +' ',' | sed "s/,/','/g")']"; fi
  _mi="[]"
  if [ -n "$MISSING" ]; then _mi="['$(printf '%s' "$MISSING" | sed "s/;/','/g")']"; fi
  CHQ -q "INSERT INTO $VERIFY_TABLE (day, recorded_at, manifest_sha256, result, detail, objects_checked, versions_seen, foreign_versions, missing, not_checked, foreign_ids) VALUES (toDate('$DAY'), now64(3, 'UTC'), '$MSHA', '$RES', '$(sanitize "$DETAIL")', $NOBJ, $NVER, $NFOR, $_mi, $_nc, $_fa)" || chdie verify_row_not_written
  N_DAYS=$((N_DAYS + 1))
  case "$RES" in
    verified) N_VERIFIED=$((N_VERIFIED + 1)) ;;
    foreign) N_FOREIGN=$((N_FOREIGN + 1)) ;;
    differs) N_DIFFERS=$((N_DIFFERS + 1)) ;;
    retention) N_RETENTION=$((N_RETENTION + 1)) ;;
    incomplete) N_INCOMPLETE=$((N_INCOMPLETE + 1)) ;;
    unreadable) N_UNREADABLE=$((N_UNREADABLE + 1)) ;;
  esac
  echo "verify: $DAY $RES${DETAIL:+ ($(sanitize "$DETAIL"))}" >&2
done <"$W/days.tsv"

finish
