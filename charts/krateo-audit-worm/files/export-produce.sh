#!/bin/sh
# shellcheck disable=SC1091,SC2015,SC2059
# The export Job's database half (ClickHouse image). It decides which UTC days are due, recomputes each day's chain from the rows it is
# about to export, writes the day's files into /work one at a time, and hands each to export-ship.sh (the store half, another container
# with the store's key) through /work/q. Only after the shipper has read every object of a day back does it record the day in the
# bookkeeping table (the shipper holds only PutObject and PutObjectRetention rights, so read-back happens only where the store allows it).
# It never holds a store key; the shipper never holds a database login.
#
# Environment (all from the chart): CH_HOST CH_PORT CH_DB, CLICKHOUSE_USER and CLICKHOUSE_PASSWORD (read by the client, never an argument),
# WORM_TABLE SEAL_TABLE EXPORT_TABLE VERIFY_TABLE REPAIR_MAX CLOCK_SKEW_SECONDS S3_MODE (readBack|writeOnly) S3_CONDITIONAL, GRACE_SECONDS MAX_DAYS PART_MAX_BYTES RECHECK_DAYS MAX_RETAIN, LOCK_ENABLED (true|false) LOCK_MODE LOCK_DAYS.
# Signing (SIGN_ENABLED=1, export.signing): two more containers of the pod, which this script asks through /work/sq the way it asks the store helper through /work/q:
# `sign` (the key service's image, the pod's service-account token and nothing else) signs a message it builds from the manifest FILE, and `check` (OpenSSL, no credential)
# verifies the signature against the pinned public keys before it is uploaded as manifest.<sha256>.<16 hex>.sig, beside the day, with the day's lock. A day whose signature
# cannot be had is written unsigned and a later run signs it (SIGN_LATE: the regenerated manifest must hash as recorded, nothing but the signature is added). HEADS_TABLE
# (checkpoint.enabled): the signed heads the sealer wrote for the day's seals go into checkpoints.jsonl, listed in the manifest. SIGN_BACKFILL_DAYS SIGN_ALERT_AFTER SIGN_WAIT.
# One JSON line on stdout per run (export-lib.sh emit_line). Exit 0 unless the run failed.
set -u
. /scripts/export-lib.sh

W=/work
Q=$W/q
OUT=$W/out
TAB=$(printf '\t')
EMPTY_SHA=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
GENESIS=$(printf '%s' krateo-audit-genesis | sha256sum | cut -c1-64)
SQ=$W/sq
mkdir -p "$Q" "$OUT" "$SQ"
SIGN_ENABLED=${SIGN_ENABLED:-0}; HEADS_TABLE=${HEADS_TABLE:-}; SIGN_BACKFILL_DAYS=${SIGN_BACKFILL_DAYS:-14}; SIGN_ALERT_AFTER=${SIGN_ALERT_AFTER:-14400}; SIGN_WAIT=${SIGN_WAIT:-120}
SIGN_STATE=disabled SIGN_PREPARED=0 SIGN_OK=0 SIGN_N=0 SIGN_ORIGIN="" SIGNED_NOW=0 SIGNED_LATE=0 SIGN_LATE=0 SIG_FILE="" UNSIGNED=0 UNSIGNED_LATE=0
[ "$SIGN_ENABLED" = 1 ] && SIGN_STATE=pending

CHQ() { clickhouse-client --host "$CH_HOST" --port "$CH_PORT" --database "$CH_DB" --history_file=/dev/null "$@" </dev/null 2>"$W/ch.err"; }

DAYS_EXPORTED=0 RETAINED=0 CHECKED=0 LAST_DAY="" WAITING="" TASKN=0 FAIL_REASON="" FAIL_TEXT="" ENDED=0 SHIP_USED=0 CEIL_DAYS="" RB=none RB_DAY=none REPAIR=0 REPAIR_MISSING="" REPAIRED=0 COND=unknown

# ---------------------------------------------------------------- the line, the end
finish() {
  # tell the shipper there is nothing more, and wait for it to leave (bounded)
  : >"$W/sign.end"
  if [ "$ENDED" = 0 ]; then
    ENDED=1
    mktask 'op=end\n'
    _i=0
    _max=3000
    [ "${INTERRUPTED:-0}" != 1 ] || _max=50
    while [ ! -f "$W/ship.exited" ] && [ "$_i" -lt "$_max" ]; do sleep 0.2; _i=$((_i + 1)); done
  fi
  _unl=$(CHQ -q "SELECT count() FROM (SELECT day, argMax(lock_state, recorded_at) AS s FROM $EXPORT_TABLE GROUP BY day) WHERE s != 'locked'" 2>/dev/null) || _unl=""
  case "$_unl" in '' | *[!0-9]*) _unl=unknown ;; esac
  _lock=unlocked
  [ "$LOCK_ENABLED" = true ] && _lock=locked
  # the signature of the export: its state, the days signed in this run (and the ones that were owed), and the unsigned ones, of which the late ones raise the Alert
  _signing=$SIGN_STATE
  [ "$_signing" != pending ] || _signing=idle
  if [ "$SIGN_ENABLED" = 1 ]; then
    _u=$(CHQ -q "SELECT concat(toString(countIf(NOT sg)), ' ', toString(countIf(NOT sg AND fr < now64(3, 'UTC') - INTERVAL $SIGN_ALERT_AFTER SECOND))) FROM (SELECT day, min(recorded_at) AS fr, arrayExists(x -> x LIKE '%.sig|%', argMax(objects, recorded_at)) AS sg FROM $EXPORT_TABLE WHERE day >= toDate(now('UTC')) - $SIGN_BACKFILL_DAYS GROUP BY day)" 2>/dev/null) || _u=""
    case "$_u" in [0-9]*" "[0-9]*) UNSIGNED=${_u%% *}; UNSIGNED_LATE=${_u#* } ;; *) UNSIGNED=unknown; UNSIGNED_LATE=unknown ;; esac
  fi
  _extra=$(printf ',"krateo.audit.export.signing":"%s","krateo.audit.export.signed_days":"%s","krateo.audit.export.signed_late_days":"%s","krateo.audit.export.unsigned_days":"%s","krateo.audit.export.unsigned_late_days":"%s",' \
    "$(sanitize "$_signing")" "$SIGNED_NOW" "$SIGNED_LATE" "$UNSIGNED" "$UNSIGNED_LATE")$(printf '"krateo.audit.export.days_exported":"%s","krateo.audit.export.last_day":"%s","krateo.audit.export.retained_days":"%s","krateo.audit.export.rechecked_objects":"%s","krateo.audit.export.lock":"%s","krateo.audit.export.unlocked_days":"%s","krateo.audit.export.waiting":"%s","krateo.audit.export.readback":"%s","krateo.audit.export.mode":"%s","krateo.audit.export.conditional":"%s","krateo.audit.export.repaired_days":"%s"' \
    "$DAYS_EXPORTED" "$LAST_DAY" "$RETAINED" "$CHECKED" "$_lock" "$_unl" "$WAITING" "$RB" "${S3_MODE:-readBack}" "$COND" "$REPAIRED")
  if [ -n "$FAIL_REASON" ]; then
    emit_line ERROR failed "$FAIL_REASON" "$FAIL_TEXT" "$_extra"
    exit 1
  fi
  if [ -n "$WAITING" ]; then
    emit_line INFO waiting "$WAITING" "" "$_extra"
  elif [ "$DAYS_EXPORTED" = 0 ] && [ "$RETAINED" = 0 ] && [ "$REPAIRED" = 0 ]; then
    emit_line INFO idle "" "" "$_extra"
  else
    emit_line INFO success "" "" "$_extra"
  fi
  exit 0
}
die() { FAIL_REASON=$1; FAIL_TEXT=${2:-}; finish; }
# a failed ClickHouse call: the reason is the server's refusal, never silence
chdie() { die "$1" "$(head -c 300 "$W/ch.err" 2>/dev/null)"; }
# A TERM is the kubelet's: the Job's time limit (activeDeadlineSeconds), a deletion or an eviction. It gives 30 s before it kills, so the line is written at once
# (finish waits only about 10 s for the shipper, which may be stuck in a call to the store). With the Job's own limit as the cause (the script has run to within 90 s of JOB_DEADLINE_SECONDS) the reason is `deadline`.
T_START=$(date -u +%s) # not $SECONDS: this script is POSIX sh
# shellcheck disable=SC2317,SC2329 # called by the trap below, which shellcheck does not follow
on_term() {
  [ "$ENDED" = 0 ] && [ -z "$FAIL_REASON" ] || return 0
  INTERRUPTED=1
  if [ "${JOB_DEADLINE_SECONDS:-0}" -gt 0 ] && [ $(($(date -u +%s) - T_START)) -ge $((JOB_DEADLINE_SECONDS - 90)) ]; then FAIL_REASON=deadline; else FAIL_REASON=exporter_interrupted; fi
  FAIL_TEXT="stopped by SIGTERM after $(($(date -u +%s) - T_START)) s; tasks given to the shipper: $TASKN, days exported: $DAYS_EXPORTED, last day: ${LAST_DAY:-none}"
  finish
}
trap on_term INT TERM

# ---------------------------------------------------------------- the queue
# mktask FORMAT ARGS...: writes a task to the queue. (Not a pipe into a function: a pipeline's last command runs in a subshell and the
# task counter would be lost.)
mktask() {
  TASKN=$((TASKN + 1))
  _n=$(printf '%06d' "$TASKN")
  printf "$@" >"$Q/$_n.tmp" && mv "$Q/$_n.tmp" "$Q/$_n.task"
  SHIP_USED=1
}
result_of() { sed -n "s/^$2=//p" "$Q/$(printf '%06d' "$1").result" | head -1; }
# wait_task N: block until task N has its result; a failed one ends the run with the shipper's reason
wait_task() {
  _w=$(printf '%06d' "$1")
  [ "$1" -gt 0 ] || return 0
  [ ! -f "$Q/$_w.seen" ] || return 0 # answered ok and cleaned up already: its file name may be in use again by a later day
  _i=0
  while [ ! -f "$Q/$_w.result" ]; do
    if [ -f "$W/ship.exited" ] && [ ! -f "$Q/$_w.result" ]; then die store_helper_exited "the store helper ended before task $1 was answered"; fi
    sleep 0.2; _i=$((_i + 1))
    [ "$_i" -lt 9000 ] || die store_timeout "no answer for task $1 in 30 minutes"
  done
  _st=$(result_of "$1" status)
  if [ "$_st" != ok ]; then die "$(result_of "$1" reason)" "$(result_of "$1" text)"; fi
  case "$(result_of "$1" readback)" in
    not_verified) RB=not_verified; RB_DAY=not_verified ;;
    verified) [ "$RB" = not_verified ] || RB=verified; [ "$RB_DAY" = not_verified ] || RB_DAY=verified ;;
  esac
  # an uploaded and read-back part is not needed on disk any more: this is what keeps the work volume small on a large day
  _f=$(sed -n 's/^file=//p' "$Q/$_w.task" | head -1)
  case "$_f" in "$OUT"/*) rm -f "$_f" ;; esac
  : >"$Q/$_w.seen"
}
# drain K: wait until at most K tasks are unanswered
drain() {
  _upto=$((TASKN - $1))
  _k=1
  while [ "$_k" -le "$_upto" ]; do wait_task "$_k"; _k=$((_k + 1)); done
}
# put_task KEY FILE RETAIN COVERS -> sets LAST_BYTES LAST_SHA LAST_TASK. RETAIN is empty when the lock is off or lapsed: then the task carries
# no date and the shipper builds no lock header at all. In a repair (REPAIR=1) every object must hash as the database recorded it, and only the
# objects the verifier found missing are sent, and sent WITHOUT the condition: one more version, with the lock.
put_task() {
  LAST_BYTES=$(wc -c <"$2" | tr -d ' ')
  LAST_SHA=$(sha256sum "$2" | cut -c1-64)
  _unc=0
  if [ "$REPAIR" = 1 ]; then
    grep -Fxq "$1|$LAST_BYTES|$LAST_SHA" "$W/rec.objs" || die repair_mismatch "$1 does not come out as the database recorded it"
    case ";$REPAIR_MISSING;" in
      *";$1;"*) _unc=1 ;;
      *) LAST_TASK=$TASKN; case "$2" in "$OUT"/*) rm -f "$2" ;; esac; return 0 ;;
    esac
  fi
  mktask 'op=put\nkey=%s\nfile=%s\nbytes=%s\nsha256=%s\nretain=%s\ncovers=%s\nuncond=%s\n' "$1" "$2" "$LAST_BYTES" "$LAST_SHA" "$3" "$4" "$_unc"
  LAST_TASK=$TASKN
}
ship_ready() {
  SHIP_USED=1 # from here the helper is running: a run that ends below must tell it to end too
  _i=0
  while [ ! -f "$W/ship.ready" ]; do
    [ ! -f "$W/ship.exited" ] || die store_helper_exited "the store helper ended before it was ready"
    sleep 0.2; _i=$((_i + 1))
    [ "$_i" -lt 1500 ] || die store_timeout "the store helper was not ready in 5 minutes"
  done
  if [ "$(sed -n 's/^status=//p' "$W/ship.ready")" != ok ]; then
    die "$(sed -n 's/^reason=//p' "$W/ship.ready")" "$(sed -n 's/^text=//p' "$W/ship.ready")"
  fi
}

# ---------------------------------------------------------------- signing
# sign_prepare: once per run, when something is to be signed: wait for the signing step to say it can use the key service, and take the chain's origin (the
# seal_hash of seal 1). A key service that cannot be used is a STATE of the run (signing=down:<reason>), never a failure: the export goes on unsigned.
sign_prepare() {
  [ "$SIGN_ENABLED" = 1 ] && [ "$SIGN_PREPARED" = 0 ] || return 0
  SIGN_PREPARED=1
  _i=0
  while [ ! -f "$W/sign.ready" ]; do
    sleep 0.5; _i=$((_i + 1))
    if [ "$_i" -ge $((SIGN_WAIT * 2)) ]; then SIGN_STATE=down:timeout; return 0; fi
  done
  if [ "$(sed -n 's/^status=//p' "$W/sign.ready")" != ok ]; then
    SIGN_STATE="down:$(sed -n 's/^reason=//p' "$W/sign.ready" | tr -cd 'a-z_' | cut -c1-40)"
    return 0
  fi
  R=$(CHQ -q "SELECT ifNull(any(seal_hash), '') FROM $SEAL_TABLE WHERE seal_seq = 1") || chdie clickhouse_query_failed
  ishex "$R" || { SIGN_STATE=down:no_origin; return 0; }
  SIGN_ORIGIN=$R; SIGN_OK=1; SIGN_STATE=ok
}
# sign_file FILE: asks the signing step to sign a manifest and the check step to verify the signature against the pin. Sets SIG_FILE (the signature object) and returns 0,
# or returns 1 with SIGN_STATE saying why, and no further attempt in this run.
sign_file() {
  SIG_FILE=""
  sign_prepare
  [ "$SIGN_OK" = 1 ] || return 1
  SIGN_N=$((SIGN_N + 1)); _sn=$(printf '%06d' "$SIGN_N")
  printf 'op=sign\nfile=%s\norigin=%s\n' "$1" "$SIGN_ORIGIN" >"$SQ/$_sn.tmp" && mv "$SQ/$_sn.tmp" "$SQ/$_sn.task"
  _i=0
  while [ ! -f "$SQ/$_sn.check.result" ]; do
    if [ -f "$SQ/$_sn.sign.result" ] && [ "$(sed -n 's/^status=//p' "$SQ/$_sn.sign.result")" != ok ]; then
      SIGN_STATE="down:$(sed -n 's/^reason=//p' "$SQ/$_sn.sign.result" | tr -cd 'a-z_' | cut -c1-40)"; SIGN_OK=0; return 1
    fi
    sleep 0.3; _i=$((_i + 1))
    if [ "$_i" -ge $((SIGN_WAIT * 3)) ]; then SIGN_STATE=down:timeout; SIGN_OK=0; return 1; fi
  done
  if [ "$(sed -n 's/^status=//p' "$SQ/$_sn.check.result")" != ok ]; then
    SIGN_STATE="refused:$(sed -n 's/^reason=//p' "$SQ/$_sn.check.result" | tr -cd 'a-z_' | cut -c1-40)"; SIGN_OK=0; return 1
  fi
  SIG_FILE=$(sed -n 's/^sigfile=//p' "$SQ/$_sn.sign.result" | head -1)
  [ -s "$SIG_FILE" ] || { SIGN_STATE=down:no_file; SIGN_OK=0; return 1; }
  return 0
}
# sign_day: after the day's manifest is in the store, its signature object, put with the day's lock, as a file of its own: its name carries the manifest's sha256 and
# the signature's own, so nothing that took a name before can block it. In a repair (REPAIR=1) a recorded signature object that the store still has is kept as recorded;
# one that is missing is signed anew (it cannot be regenerated byte for byte: a signature is not reproducible), as a new object that replaces it in the record.
sign_day() {
  if [ "$REPAIR" = 1 ] && [ "$SIGN_LATE" = 0 ]; then
    _rs=$(grep -F '.sig|' "$W/rec.objs" | head -1)
    if [ -n "$_rs" ]; then
      _rk=${_rs%%|*}
      case ";$REPAIR_MISSING;" in
        *";$_rk;"*) [ "$SIGN_ENABLED" = 1 ] || return 0 ;;
        *) printf '%s\n' "$_rs" >>"$W/day.objects"; return 0 ;;
      esac
    fi
  fi
  [ "$SIGN_ENABLED" = 1 ] || return 0
  sign_file "$W/manifest.json" || return 0
  _sname="manifest.$MAN_SHA.$(sha256sum "$SIG_FILE" | cut -c1-16).sig"
  _rp=$REPAIR; REPAIR=0
  put_task "$DAYPATH/$_sname" "$SIG_FILE" "$RETAIN" "$COVERS"
  REPAIR=$_rp
  wait_task "$LAST_TASK"
  printf '%s|%s|%s\n' "$DAYPATH/$_sname" "$LAST_BYTES" "$LAST_SHA" >>"$W/day.objects"
  SIGNED_NOW=$((SIGNED_NOW + 1))
}

# ---------------------------------------------------------------- small queries
# These set R and are called directly, never inside $(...): a die in a subshell would only end the subshell.
has() { # NAME -> R is 1 or 0; any other answer is an error, never "absent"
  R=$(CHQ -q "SELECT count() FROM system.tables WHERE database = currentDatabase() AND name = '$1'") || chdie clickhouse_unreachable
  case "$R" in 0 | 1) ;; *) die clickhouse_unexpected_answer "has $1: $R" ;; esac
}
q1() { # SQL [REASON] -> R
  R=$(CHQ -q "$1") || chdie "${2:-clickhouse_query_failed}"
}
isnum() { case "$1" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }
isint() { case "${1#-}" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }
ishex() { case "$1" in '' | *[!0-9a-f]*) return 1 ;; *) [ "${#1}" = 64 ] ;; esac; }
dayname() { printf '%s' "$1" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'; }

# ---------------------------------------------------------------- the schema, the plan
has "$SEAL_TABLE"; HAS_SEAL=$R
has "$WORM_TABLE"; HAS_WORM=$R
if [ "$HAS_SEAL" != 1 ] || [ "$HAS_WORM" != 1 ]; then
  WAITING=no_chain
  finish
fi
has "$EXPORT_TABLE"; HAS_EXP=$R
if [ "$HAS_EXP" = 0 ]; then
  CHQ -q "CREATE TABLE IF NOT EXISTS $EXPORT_TABLE (
      day Date, recorded_at DateTime64(3, 'UTC'), kind LowCardinality(String),
      first_seal_seq UInt64, last_seal_seq UInt64, chain_in String, chain_out String,
      row_count UInt64, parts UInt32, manifest_sha256 String, manifest_bytes UInt64, objects Array(String),
      lock_state LowCardinality(String), lock_mode LowCardinality(String), retain_until_ns UInt64, covers_until_ns UInt64,
      finding_at DateTime64(3, 'UTC'), readback LowCardinality(String)
    ) ENGINE = MergeTree ORDER BY (day, recorded_at)" || chdie export_table_not_created
  echo "created $EXPORT_TABLE" >&2
fi

q1 "SELECT count() FROM $SEAL_TABLE" seal_table_unreadable; SEALS=$R
isnum "$SEALS" || die clickhouse_unexpected_answer "seal count"
if [ "$SEALS" = 0 ]; then WAITING=no_seal; finish; fi
q1 "SELECT toString(toDate(window_end, 'UTC')) FROM $SEAL_TABLE ORDER BY seal_seq LIMIT 1"; FIRST_DAY=$R
q1 "SELECT toString(toUnixTimestamp64Nano(window_end)) FROM $SEAL_TABLE ORDER BY seal_seq DESC LIMIT 1"; HEAD_END=$R
q1 "SELECT toString(toUnixTimestamp64Nano(now64(9)))"; NOW_NS=$R
dayname "$FIRST_DAY" || die clickhouse_unexpected_answer "first day"
isint "$HEAD_END" || die clickhouse_unexpected_answer "head window_end"
isnum "$NOW_NS" || die clickhouse_unexpected_answer "now"
TODAY_END_NS=$(( (NOW_NS / 86400000000000 + 1) * 86400000000000 ))

# day_bounds DAY -> DAY_START DAY_END (Unix ns, UTC) and DAY_NEXT (the day after)
day_bounds() {
  _b=$(CHQ -q "SELECT concat(toString(toUnixTimestamp64Nano(toDateTime64('$1 00:00:00', 9, 'UTC'))), ' ', toString(toUnixTimestamp64Nano(toDateTime64('$1 00:00:00', 9, 'UTC') + INTERVAL 1 DAY)), ' ', toString(toDate('$1') + 1))") || chdie clickhouse_query_failed
  DAY_START=${_b%% *}; _r=${_b#* }; DAY_END=${_r%% *}; DAY_NEXT=${_r#* }
  isnum "$DAY_START" && isnum "$DAY_END" && dayname "$DAY_NEXT" || die clickhouse_unexpected_answer "day bounds of $1"
}
# The day to export next: the first day from FIRST_DAY with no bookkeeping row. A hole in the middle is filled before anything newer.
next_day() { # -> ND
  q1 "SELECT toString(greatest(toDate('$FIRST_DAY'), ifNull(max(day), toDate('1970-01-01')))) FROM $EXPORT_TABLE" bookkeeping_unreadable; _last=$R
  dayname "$_last" || die clickhouse_unexpected_answer "last recorded day"
  ND=$(CHQ -q "SELECT toString(min(d)) FROM (SELECT addDays(toDate('$FIRST_DAY'), toUInt32(number)) AS d FROM numbers(toUInt64(dateDiff('day', toDate('$FIRST_DAY'), toDate('$_last')) + 2))) WHERE d NOT IN (SELECT day FROM $EXPORT_TABLE)") || chdie clickhouse_query_failed
  dayname "$ND" || die clickhouse_unexpected_answer "next day"
}

# ---------------------------------------------------------------- one day
retain_for() { # COVERS -> RETAIN (ISO, UTC), RETAIN_NS, RETAIN_STATE: locked, lapsed (its date has passed) or unlocked (the lock is off)
  RETAIN=""; RETAIN_STATE=unlocked; RETAIN_NS=0
  [ "$LOCK_ENABLED" = true ] || return 0
  _u=$(CHQ -q "SELECT concat(toString($1 + $LOCK_DAYS * 86400 * 1000000000), ' ', formatDateTime(fromUnixTimestamp64Nano(toInt64($1 + $LOCK_DAYS * 86400 * 1000000000)), '%Y-%m-%dT%H:%i:%SZ', 'UTC'))") || chdie clickhouse_query_failed
  RETAIN_NS=${_u%% *}
  isnum "$RETAIN_NS" || die clickhouse_unexpected_answer "retain-until"
  if [ "$RETAIN_NS" -le "$NOW_NS" ]; then RETAIN_STATE=lapsed; return 0; fi
  RETAIN=${_u#* }; RETAIN_STATE=locked
}

PART_N=0 PART_FILE="" PART_BYTES=0 PART_ROWS=0 PART_FIRST="" PART_LAST=""
close_part() {
  [ -n "$PART_FILE" ] || return 0
  _name=${PART_FILE##*/}
  put_task "$DAYPATH/$_name" "$PART_FILE" "$RETAIN" "$COVERS"
  printf '%s|%s|%s|%s|%s|%s\n' "$_name" "$LAST_BYTES" "$LAST_SHA" "$PART_ROWS" "$PART_FIRST" "$PART_LAST" >>"$W/day.parts"
  printf '%s|%s|%s\n' "$DAYPATH/$_name" "$LAST_BYTES" "$LAST_SHA" >>"$W/day.objects"
  PART_FILE=""
}

# lock_record DAY RETAIN RETAIN_NS COVERS MANIFEST_SHA DAYPATH: writes lock-<UTC time>.json (write-once, beside the day) and waits for it. The store's own
# retention answer stays the authority; this file documents when and what was asked. No such file for a day means it was never locked.
lock_record() {
  _lt=$(date -u +%Y%m%dT%H%M%SZ); _la=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  _lf="$W/lock-$1.json"
  printf '{\n"schema":"krateo-audit-export-lock/v1",\n"day":"%s",\n"mode":"%s",\n"retain_until":"%s",\n"retain_until_ns":"%s",\n"covers_until_ns":"%s",\n"retention_days":%s,\n"applied_at":"%s",\n"manifest_sha256":"%s"\n}\n' \
    "$1" "$LOCK_MODE" "$2" "$3" "$4" "$LOCK_DAYS" "$_la" "$5" >"$_lf"
  _rp=$REPAIR; REPAIR=0
  put_task "$6/lock-$_lt.json" "$_lf" "$2" "$4"
  REPAIR=$_rp
  wait_task "$LAST_TASK"
  rm -f "$_lf"
}

clear_out() { rm -f "${OUT:?}"/*; }

# sign_late_record: a day that was exported unsigned and has now been signed: one more row of the bookkeeping table, the last one with the signature object added
# to its objects and everything else as it was. The lock of the object is the day's (put_task sent it with the object).
sign_late_record() {
  _sig=$(grep -F '.sig|' "$W/day.objects" | tail -1)
  [ -n "$_sig" ] || return 0
  CHQ -q "INSERT INTO $EXPORT_TABLE SELECT day, now64(3, 'UTC'), argMax(kind, recorded_at), argMax(first_seal_seq, recorded_at), argMax(last_seal_seq, recorded_at), argMax(chain_in, recorded_at), argMax(chain_out, recorded_at), argMax(row_count, recorded_at), argMax(parts, recorded_at), argMax(manifest_sha256, recorded_at), argMax(manifest_bytes, recorded_at), arrayConcat(argMax(objects, recorded_at), ['$_sig']), argMax(lock_state, recorded_at), argMax(lock_mode, recorded_at), argMax(retain_until_ns, recorded_at), argMax(covers_until_ns, recorded_at), argMax(finding_at, recorded_at), argMax(readback, recorded_at) FROM $EXPORT_TABLE WHERE day = toDate('$DAY') GROUP BY day" || chdie bookkeeping_failed
  SIGNED_LATE=$((SIGNED_LATE + 1))
}

export_day() { # DAY
  DAY=$1
  day_bounds "$DAY"
  _Y=${DAY%%-*}; _M=${DAY#*-}; _M=${_M%%-*}; _D=${DAY##*-}
  DAYPATH="$_Y/$_M/$_D"
  DAY_FIRST_TASK=$((TASKN + 1)); RB_DAY=none
  : >"$W/day.parts"; : >"$W/day.objects"; : >"$W/seals.jsonl"; clear_out
  PART_N=0; PART_FILE=""; PART_BYTES=0; PART_ROWS=0
  # the day before: its row in the bookkeeping table (the manifest links to it)
  PREV_LINE=null
  PREV_OUT=""
  if [ "$DAY" != "$FIRST_DAY" ]; then
    _p=$(CHQ -q "SELECT concat(toString(day), ' ', argMax(chain_out, recorded_at), ' ', argMax(manifest_sha256, recorded_at), ' ', toString(argMax(covers_until_ns, recorded_at))) FROM $EXPORT_TABLE WHERE day = toDate('$DAY') - 1 GROUP BY day") || chdie clickhouse_query_failed
    [ -n "$_p" ] || die previous_day_missing "no record of the day before $DAY"
    _pd=${_p%% *}; _r=${_p#* }; PREV_OUT=${_r%% *}; _pm=${_r#* }; _pc=${_pm#* }; _pm=${_pm%% *}
    ishex "$PREV_OUT" && ishex "$_pm" && isint "$_pc" || die previous_day_malformed "the record of the day before $DAY"
    PREV_LINE=$(printf '{"day":"%s","chain_out":"%s","manifest_sha256":"%s","covers_until_ns":"%s"}' "$_pd" "$PREV_OUT" "$_pm" "$_pc")
  fi
  _first=0
  [ "$DAY" = "$FIRST_DAY" ] && _first=1
  # Seals of both forms (see the chart's scripts). A table without the four more columns holds the first form. EARLIER_DIGEST is part of the hash of the first second-form seal.
  _cols=$(CHQ -q "SELECT count() FROM system.columns WHERE database = currentDatabase() AND table = '$SEAL_TABLE' AND name IN ('seal_form', 'newest_ns', 'period_days', 'earlier')") || chdie clickhouse_query_failed
  _zero=$(CHQ -q "SELECT count() FROM $SEAL_TABLE WHERE seal_seq = 0") || chdie clickhouse_query_failed
  [ "$_zero" = 0 ] || die chain_broken "a seal has the number 0, or the question was not answered: '$_zero'"
  EARLIER_DIGEST=-; FIRST2=0
  case "$_cols" in
    0) _forms="1, 0, 0" ;;
    4)
      _forms="seal_form, newest_ns, period_days"
      FIRST2=$(CHQ -q "SELECT minIf(seal_seq, seal_form = 2 AND seal_seq >= 1) FROM $SEAL_TABLE") || chdie clickhouse_query_failed
      isnum "$FIRST2" || die clickhouse_unexpected_answer "the first seal of the second form"
      if [ "$FIRST2" -gt 1 ]; then
        EARLIER_DIGEST=$(CHQ -q "SELECT lower(hex(SHA256(arrayStringConcat(arrayMap(r -> concat(toString(r.1), '|', toString(r.2), '|', toString(r.3), '|', toString(r.4), '|', toString(r.5)),
            arraySort(groupArray((s.seal_seq, toUnixTimestamp64Nano(s.window_start), toUnixTimestamp64Nano(s.window_end), f.c, f.n)))), '\n'))))
          FROM (SELECT seal_seq, window_start, window_end FROM $SEAL_TABLE WHERE seal_seq >= 1 AND seal_seq < $FIRST2) AS s
          LEFT JOIN (SELECT toUInt64(i) AS seal_seq, e.1 AS c, e.2 AS n FROM (SELECT earlier FROM $SEAL_TABLE WHERE seal_seq = $FIRST2 LIMIT 1)
                     ARRAY JOIN earlier AS e, arrayEnumerate(earlier) AS i) AS f ON s.seal_seq = f.seal_seq") || chdie clickhouse_query_failed
        ishex "$EARLIER_DIGEST" || die clickhouse_unexpected_answer "the digest of the first form's figures"
      fi ;;
    *) die chain_broken "the seal table has $_cols of the four columns of the second form" ;;
  esac
  CHQ -q "SELECT seal_seq, toUnixTimestamp64Nano(window_start), toUnixTimestamp64Nano(window_end), row_count, segment_hash, prev_seal_hash, seal_hash, toUnixTimestamp64Nano(sealed_at), $_forms
          FROM $SEAL_TABLE WHERE toUnixTimestamp64Nano(window_start) < $DAY_END AND ($_first = 1 OR toUnixTimestamp64Nano(window_start) >= $DAY_START) ORDER BY seal_seq FORMAT TSV" >"$W/seals.tsv" || chdie clickhouse_query_failed

  # covers_until: the end of the UTC day that holds the last window of the day's files (never before the day's own end). A window that starts in
  # the day can run past midnight, and after a seal outage it can hold rows of several days: the retention counts from here.
  COVERS=$DAY_END
  if [ -s "$W/seals.tsv" ]; then
    _mx=$(cut -f3 "$W/seals.tsv" | sort -n | tail -1)
    isint "$_mx" || die clickhouse_unexpected_answer "the last window end of $DAY"
    _c=$(( (_mx + 86399999999999) / 86400000000000 * 86400000000000 ))
    [ "$_c" -le "$DAY_END" ] || COVERS=$_c
    # A window cannot end in the future. One that does (a server clock that was wrong, or somebody holding the sealer's login) would put COVERS, and so
    # the lock date, years ahead, and a COMPLIANCE lock cannot be undone: the run ends BEFORE anything of the day is uploaded or locked.
    if [ "$_mx" -gt $((NOW_NS + CLOCK_SKEW_SECONDS * 1000000000)) ] || [ "$COVERS" -gt "$TODAY_END_NS" ]; then
      die window_in_future "a window of $DAY ends after the present time (plus $CLOCK_SKEW_SECONDS s of skew): nothing is uploaded or locked"
    fi
  fi
  retain_for "$COVERS"
  NSEALS=0 ROWS_TOTAL=0 FIRST_WS="" LAST_WE="" FIRST_SEQ="" LAST_SEQ="" CHAIN_IN="" CHAIN_OUT="" P_SEQ="" P_END="" P_HASH="" COVER_SEQ=""
  KIND=windows
  if [ ! -s "$W/seals.tsv" ]; then
    KIND=no_window
    _c=$(CHQ -q "SELECT concat(toString(seal_seq), ' ', seal_hash) FROM $SEAL_TABLE WHERE toUnixTimestamp64Nano(window_start) < $DAY_START ORDER BY seal_seq DESC LIMIT 1") || chdie clickhouse_query_failed
    [ -n "$_c" ] || die chain_gap "no seal starts in $DAY and none came before it"
    COVER_SEQ=${_c%% *}; CHAIN_IN=${_c#* }; CHAIN_OUT=$CHAIN_IN
    isnum "$COVER_SEQ" && ishex "$CHAIN_IN" || die chain_broken "the seal that spans $DAY is malformed"
    if [ -n "$PREV_OUT" ] && [ "$CHAIN_IN" != "$PREV_OUT" ]; then die chain_link_broken "$DAY does not continue the chain_out recorded for the day before"; fi
  else
    while IFS="$TAB" read -r SEQ WS WE RC SEG PRV SH SA FO NW PD; do
      isnum "$SEQ" && isint "$WS" && isint "$WE" && isnum "$RC" && ishex "$SEG" && ishex "$PRV" && ishex "$SH" && isnum "$SA" && isnum "$FO" && isint "$NW" && isnum "$PD" || die chain_broken "a seal of $DAY is malformed"
      if [ "$NSEALS" = 0 ]; then
        FIRST_SEQ=$SEQ; CHAIN_IN=$PRV
        if [ "$SEQ" = 1 ]; then
          [ "$PRV" = "$GENESIS" ] || die chain_broken "seal 1: prev_seal_hash is not the genesis hash"
        else
          _l=$(CHQ -q "SELECT concat(toString(toUnixTimestamp64Nano(window_end)), ' ', seal_hash) FROM $SEAL_TABLE WHERE seal_seq = $((SEQ - 1))") || chdie clickhouse_query_failed
          [ -n "$_l" ] || die chain_gap "seal $((SEQ - 1)) is missing, the seal before the first of $DAY"
          P_END=${_l%% *}; P_HASH=${_l#* }
          [ "$WS" = "$P_END" ] || die chain_broken "seal $SEQ: its window does not start where seal $((SEQ - 1)) ended"
          [ "$PRV" = "$P_HASH" ] || die chain_broken "seal $SEQ: prev_seal_hash is not the seal_hash of seal $((SEQ - 1))"
        fi
        if [ -n "$PREV_OUT" ] && [ "$PRV" != "$PREV_OUT" ]; then die chain_link_broken "$DAY does not continue the chain_out recorded for the day before"; fi
      else
        [ "$SEQ" = $((P_SEQ + 1)) ] || die chain_gap "seal $SEQ follows seal $P_SEQ"
        [ "$WS" = "$P_END" ] || die chain_broken "seal $SEQ: its window does not start where seal $P_SEQ ended"
        [ "$PRV" = "$P_HASH" ] || die chain_broken "seal $SEQ: prev_seal_hash is not the seal_hash of seal $P_SEQ"
      fi
      [ "$WE" -ge "$WS" ] || die chain_broken "seal $SEQ: the window ends before it starts"

      # the rows of this seal: recomputed from the very rows that are written
      if [ "$RC" -gt 0 ]; then
        if [ -n "$PART_FILE" ] && [ "$PART_BYTES" -ge "$PART_MAX_BYTES" ]; then close_part; fi
        if [ -z "$PART_FILE" ]; then
          drain 1
          PART_N=$((PART_N + 1))
          PART_FILE=$(printf '%s/rows-%04d.jsonl.gz' "$OUT" "$PART_N")
          : >"$PART_FILE"; PART_BYTES=0; PART_ROWS=0; PART_FIRST=""; PART_LAST=""
        fi
        rm -f "$W/hf" "$W/seg.out" "$W/stats" "$W/ch.rc" "$W/gz.rc"
        mkfifo "$W/hf"
        ( sha256sum <"$W/hf" | cut -c1-64 >"$W/seg.out" ) &
        SHAPID=$!
        {
          clickhouse-client --host "$CH_HOST" --port "$CH_PORT" --database "$CH_DB" --history_file=/dev/null --queries-file /scripts/export-stream.sql \
            --param_worm="$WORM_TABLE" --param_seq="$SEQ" --param_ws="$WS" --param_we="$WE" 2>"$W/ch.err"
          echo $? >"$W/ch.rc"
        } | awk -F'\t' -v hf="$W/hf" -v stats="$W/stats" '
            { if ($1 != "0") bad++; printf "%s", $2 > hf; print $3; n++; bytes += length($3) + 1 }
            END { if (n == 0) printf "" > hf; close(hf); printf "%d %d %d\n", n, bad, bytes > stats }' | { gzip -n -6 >>"$PART_FILE"; echo $? >"$W/gz.rc"; }
        wait "$SHAPID"
        [ "$(cat "$W/ch.rc" 2>/dev/null)" = 0 ] || chdie clickhouse_stream_failed
        [ "$(cat "$W/gz.rc" 2>/dev/null)" = 0 ] || die part_write_failed "gzip did not finish (is the work volume full?)"
        read -r N_ROWS N_BAD N_BYTES <"$W/stats" || die clickhouse_stream_failed "the stream of seal $SEQ left no count"
        SEG_NOW=$(cat "$W/seg.out" 2>/dev/null)
        [ "$N_BAD" = 0 ] || die chain_broken "seal $SEQ: $N_BAD rows whose pre-image does not hash to their row_hash"
        [ "$N_ROWS" = "$RC" ] || die chain_broken "seal $SEQ: $N_ROWS rows exported, the seal says $RC"
        [ "$SEG_NOW" = "$SEG" ] || die chain_broken "seal $SEQ: the exported rows do not hash to its segment_hash"
        PART_BYTES=$((PART_BYTES + N_BYTES)); PART_ROWS=$((PART_ROWS + N_ROWS))
        [ -n "$PART_FIRST" ] || PART_FIRST=$SEQ
        PART_LAST=$SEQ
      else
        [ "$SEG" = "$EMPTY_SHA" ] || die chain_broken "seal $SEQ: no rows, and its segment_hash is not the hash of nothing"
      fi
      _more=""
      if [ "$FO" = 2 ]; then
        _ed=""
        if [ "$SEQ" = "$FIRST2" ] && [ "$SEQ" -gt 1 ]; then _ed=$EARLIER_DIGEST; fi
        _sh=$(printf 'krateo-audit-seal/2|%s|%s|%s|%s|%s|%s|%s|%s|%s' "$SEQ" "$WS" "$WE" "$RC" "$NW" "$PD" "$SEG" "$PRV" "$_ed" | sha256sum | cut -c1-64)
        [ "$_sh" = "$SH" ] || die chain_broken "seal $SEQ: seal_hash is not the hash of its fields (second form)"
        _more=$(printf ',"form":2,"newest_ns":"%s","period_days":%s,"earlier_digest":"%s"' "$NW" "$PD" "$_ed")
      else
        [ "$FO" = 1 ] || die chain_broken "seal $SEQ: unknown form $FO"
        [ "$FIRST2" = 0 ] || [ "$SEQ" -lt "$FIRST2" ] || die chain_broken "seal $SEQ is of the first form and follows seal $FIRST2 of the second"
        _sh=$(printf '%s%s' "$SEG" "$PRV" | sha256sum | cut -c1-64)
        [ "$_sh" = "$SH" ] || die chain_broken "seal $SEQ: seal_hash is not sha256(segment_hash || prev_seal_hash)"
      fi
      printf '{"seal_seq":%s,"window_start_ns":"%s","window_end_ns":"%s","row_count":%s,"segment_hash":"%s","prev_seal_hash":"%s","seal_hash":"%s","sealed_at_ns":"%s"%s}\n' \
        "$SEQ" "$WS" "$WE" "$RC" "$SEG" "$PRV" "$SH" "$SA" "$_more" >>"$W/seals.jsonl"
      NSEALS=$((NSEALS + 1)); ROWS_TOTAL=$((ROWS_TOTAL + RC)); LAST_SEQ=$SEQ; CHAIN_OUT=$SH
      [ -n "$FIRST_WS" ] || FIRST_WS=$WS
      LAST_WE=$WE
      P_SEQ=$SEQ; P_END=$WE; P_HASH=$SH
    done <"$W/seals.tsv"
    close_part
  fi

  # seals.jsonl, then the manifest, last
  FILES_JSON=""
  if [ "$KIND" = windows ]; then
    put_task "$DAYPATH/seals.jsonl" "$W/seals.jsonl" "$RETAIN" "$COVERS"
    printf '%s|%s|%s\n' "$DAYPATH/seals.jsonl" "$LAST_BYTES" "$LAST_SHA" >>"$W/day.objects"
    FILES_JSON=$(printf '{"name":"seals.jsonl","bytes":%s,"sha256":"%s"}' "$LAST_BYTES" "$LAST_SHA")
    while IFS='|' read -r _pn _pb _ps _pr _pf _pl; do
      FILES_JSON="$FILES_JSON,$(printf '{"name":"%s","bytes":%s,"sha256":"%s","rows":%s,"first_seal_seq":%s,"last_seal_seq":%s}' "$_pn" "$_pb" "$_ps" "$_pr" "$_pf" "$_pl")"
    done <"$W/day.parts"
    # the signed heads the sealer wrote for the day's seals, from the copies in the database. Only the seals BELOW the day's last one: a head written for a seal that
    # already exists can still be written later for the newest, and a file that changed after the day was exported could not be regenerated as recorded. The newest
    # seals are covered by the heads of the next day. In a repair the file is there if the record says it was.
    _heads=0
    if [ "$REPAIR" = 1 ]; then grep -Fq '/checkpoints.jsonl|' "$W/rec.objs" && _heads=1
    elif [ -n "$HEADS_TABLE" ]; then _heads=1; fi
    if [ "$_heads" = 1 ]; then
      : >"$W/checkpoints.jsonl"
      has "$HEADS_TABLE"
      if [ "$R" = 1 ] && [ "$LAST_SEQ" -gt "$FIRST_SEQ" ]; then
        CHQ -q "SELECT seal_seq, kind, key_id, toUnixTimestamp64Nano(signed_at), base64Encode(message), signature FROM $HEADS_TABLE WHERE seal_seq >= $FIRST_SEQ AND seal_seq < $LAST_SEQ ORDER BY seal_seq, signed_at, signature FORMAT TSV" >"$W/heads.tsv" || chdie clickhouse_query_failed
        while IFS="$TAB" read -r _hs _hk _hi _ht _hm _hg; do
          [ -n "$_hs" ] || continue
          isnum "$_hs" && isint "$_ht" || die chain_broken "a signed head of $DAY is malformed"
          case "$_hk" in head | anchor) ;; *) die chain_broken "a signed head of $DAY has the kind $_hk" ;; esac
          case "$_hi" in '' | *[!a-z0-9._-]*) die chain_broken "a signed head of $DAY has a key id with other characters" ;; esac
          case "$_hm" in '' | *[!A-Za-z0-9+/=]*) die chain_broken "a signed head of $DAY has a message that is not base64" ;; esac
          case "$_hg" in '' | *[!A-Za-z0-9+/=:]*) die chain_broken "a signed head of $DAY has a signature with other characters" ;; esac
          printf '{"seal_seq":%s,"kind":"%s","key_id":"%s","signed_at_ns":"%s","message_b64":"%s","signature":"%s"}\n' "$_hs" "$_hk" "$_hi" "$_ht" "$_hm" "$_hg" >>"$W/checkpoints.jsonl"
        done <"$W/heads.tsv"
      fi
      if [ -s "$W/checkpoints.jsonl" ]; then
        put_task "$DAYPATH/checkpoints.jsonl" "$W/checkpoints.jsonl" "$RETAIN" "$COVERS"
        printf '%s|%s|%s\n' "$DAYPATH/checkpoints.jsonl" "$LAST_BYTES" "$LAST_SHA" >>"$W/day.objects"
        FILES_JSON="$FILES_JSON,$(printf '{"name":"checkpoints.jsonl","bytes":%s,"sha256":"%s"}' "$LAST_BYTES" "$LAST_SHA")"
      elif [ "$REPAIR" = 1 ]; then
        die repair_mismatch "the signed heads of $DAY are not there as recorded"
      fi
    fi
    _fs=false
    [ "$FIRST_SEQ" = 1 ] && _fs=true
    # the earliest and latest event time of the day's rows (their own Timestamp), so a record can be found by event time
    EV_MIN=null; EV_MAX=null
    if [ "$ROWS_TOTAL" -gt 0 ]; then
      _ev=$(CHQ -q "SELECT concat(toString(toUnixTimestamp64Nano(min(Timestamp))), ' ', toString(toUnixTimestamp64Nano(max(Timestamp)))) FROM $WORM_TABLE WHERE ingested_at > fromUnixTimestamp64Nano($FIRST_WS) AND ingested_at <= fromUnixTimestamp64Nano($LAST_WE)") || chdie clickhouse_query_failed
      _e1=${_ev%% *}; _e2=${_ev#* }
      isint "$_e1" && isint "$_e2" || die clickhouse_unexpected_answer "the event times of $DAY"
      EV_MIN="\"$_e1\""; EV_MAX="\"$_e2\""
    fi
    printf '{\n"schema":"krateo-audit-export/v1",\n"day":"%s",\n"day_start_ns":"%s",\n"day_end_ns":"%s",\n"covers_until_ns":"%s",\n"kind":"windows",\n"first_day":%s,\n"seal_count":%s,\n"first_seal_seq":%s,\n"last_seal_seq":%s,\n"chain_in":"%s",\n"chain_out":"%s",\n"row_count":%s,\n"event_time_min_ns":%s,\n"event_time_max_ns":%s,\n"covered_by_seal_seq":null,\n"previous_day":%s,\n"files":[%s]\n}\n' \
      "$DAY" "$DAY_START" "$DAY_END" "$COVERS" "$_fs" "$NSEALS" "$FIRST_SEQ" "$LAST_SEQ" "$CHAIN_IN" "$CHAIN_OUT" "$ROWS_TOTAL" "$EV_MIN" "$EV_MAX" "$PREV_LINE" "$FILES_JSON" >"$W/manifest.json"
  else
    printf '{\n"schema":"krateo-audit-export/v1",\n"day":"%s",\n"day_start_ns":"%s",\n"day_end_ns":"%s",\n"covers_until_ns":"%s",\n"kind":"no_window",\n"first_day":false,\n"seal_count":0,\n"first_seal_seq":null,\n"last_seal_seq":null,\n"chain_in":"%s",\n"chain_out":"%s",\n"row_count":0,\n"event_time_min_ns":null,\n"event_time_max_ns":null,\n"covered_by_seal_seq":%s,\n"previous_day":%s,\n"files":[]\n}\n' \
      "$DAY" "$DAY_START" "$DAY_END" "$COVERS" "$CHAIN_IN" "$CHAIN_OUT" "$COVER_SEQ" "$PREV_LINE" >"$W/manifest.json"
  fi
  # the manifest only after every earlier object is answered and read back
  drain 0
  put_task "$DAYPATH/manifest.json" "$W/manifest.json" "$RETAIN" "$COVERS"
  printf '%s|%s|%s\n' "$DAYPATH/manifest.json" "$LAST_BYTES" "$LAST_SHA" >>"$W/day.objects"
  MAN_BYTES=$LAST_BYTES MAN_SHA=$LAST_SHA
  if [ "$REPAIR" = 1 ] && [ "$MAN_SHA" != "$REC_MSHA" ]; then die repair_mismatch "the regenerated manifest of $DAY is not the recorded one"; fi
  wait_task "$LAST_TASK"
  # the signature of the manifest, as an object of its own (a late run signs a day that was written unsigned and stops here: nothing else of the day changes)
  sign_day
  if [ "$SIGN_LATE" = 1 ]; then sign_late_record; clear_out; return 0; fi
  # read back, all of it: every task of the day answered ok (wait_task dies otherwise); the lock state is what the store reported
  LOCK_STATE=unlocked LOCK_MODE_REC="" RETAIN_REC=0
  if [ "$RETAIN_STATE" = locked ]; then
    # the smallest retain-until the store reported over the day's objects (each was read back at least as long as wanted)
    LOCK_STATE=locked; LOCK_MODE_REC=$LOCK_MODE; RETAIN_REC=$RETAIN_NS
    _k=$DAY_FIRST_TASK
    while [ "$_k" -le "$LAST_TASK" ]; do
      _rr=$(result_of "$_k" retain_ns)
      if isnum "$_rr" && [ "$_rr" -lt "$RETAIN_REC" ]; then RETAIN_REC=$_rr; fi
      _k=$((_k + 1))
    done
    # a lock record for this application, written once, after the lock is on: mode, date, when, and the manifest it belongs to
    lock_record "$DAY" "$RETAIN" "$RETAIN_NS" "$COVERS" "$MAN_SHA" "$DAYPATH"
  elif [ "$RETAIN_STATE" = lapsed ]; then
    LOCK_STATE=lapsed
  fi
  _objs=$(awk 'BEGIN{printf "["} {printf "%s'"'"'%s'"'"'", (NR>1?",":""), $0} END{printf "]"}' "$W/day.objects")
  _np=$(wc -l <"$W/day.parts" | tr -d ' ')
  CHQ -q "INSERT INTO $EXPORT_TABLE (day, recorded_at, kind, first_seal_seq, last_seal_seq, chain_in, chain_out, row_count, parts, manifest_sha256, manifest_bytes, objects, lock_state, lock_mode, retain_until_ns, covers_until_ns, finding_at, readback) VALUES (toDate('$DAY'), now64(3, 'UTC'), '$KIND', ${FIRST_SEQ:-0}, ${LAST_SEQ:-0}, '$CHAIN_IN', '$CHAIN_OUT', $ROWS_TOTAL, $_np, '$MAN_SHA', $MAN_BYTES, $_objs, '$LOCK_STATE', '$LOCK_MODE_REC', $RETAIN_REC, $COVERS, ${REPAIR_FINDING:-toDateTime64(0, 3, 'UTC')}, '$RB_DAY')" || chdie bookkeeping_failed
  if [ "$REPAIR" = 1 ]; then REPAIRED=$((REPAIRED + 1)); else DAYS_EXPORTED=$((DAYS_EXPORTED + 1)); LAST_DAY=$DAY; fi
  clear_out
}

# ---------------------------------------------------------------- run: new days, then the lock catch-up, then rechecks
# (write-only mode) does the store honour the condition? A key that cannot read can only ask by trying: see export-ship.sh probe
if [ "${S3_MODE:-readBack}" = writeOnly ] && [ "${S3_CONDITIONAL:-true}" = true ]; then
  ship_ready
  SHIP_USED=1
  _pd=$(date -u +%Y%m%d)
  printf 'probe %s\n' "$_pd" >"$W/probe.txt"
  _pb=$(wc -c <"$W/probe.txt" | tr -d ' '); _ps=$(sha256sum "$W/probe.txt" | cut -c1-64)
  mktask 'op=probe\nkey=probe/%s.txt\nfile=%s\nbytes=%s\nsha256=%s\n' "$_pd" "$W/probe.txt" "$_pb" "$_ps"
  wait_task "$TASKN"
  COND=$(result_of "$TASKN" cond)
elif [ "${S3_CONDITIONAL:-true}" != true ]; then
  COND=off
fi

# findings of the verifier that name objects missing from the store: the database is the authority, so the day is regenerated (it must come out
# byte for byte as recorded) and the missing objects are put again, unconditionally, with the lock, as a further version. One upload per finding:
# the export row that answers a finding names it (finding_at), and nothing but a `differs` finding ever starts one.
has "$VERIFY_TABLE"; HAS_VER=$R
if [ "$HAS_VER" = 1 ]; then
  CHQ -q "SELECT toString(e.day), toString(v.vt), arrayStringConcat(v.vmissing, ';'), e.msha, arrayStringConcat(e.objs, ';'), e.nrep FROM
            (SELECT day, argMax(manifest_sha256, recorded_at) AS msha, argMax(objects, recorded_at) AS objs, max(finding_at) AS answered, max(recorded_at) AS et, uniqExactIf(finding_at, finding_at > toDateTime64(0, 3, 'UTC')) AS nrep FROM $EXPORT_TABLE GROUP BY day) e
          INNER JOIN
            (SELECT day, argMax(result, recorded_at) AS vr, argMax(manifest_sha256, recorded_at) AS vm, max(recorded_at) AS vt, argMax(missing, recorded_at) AS vmissing FROM $VERIFY_TABLE GROUP BY day) v
          ON e.day = v.day
          WHERE v.vr = 'differs' AND v.vm = e.msha AND v.vt > e.answered AND v.vt > e.et ORDER BY e.day LIMIT $MAX_DAYS FORMAT TSV" >"$W/findings.tsv" || chdie clickhouse_query_failed
  while IFS="$TAB" read -r FDAY FAT FMISSING REC_MSHA FOBJS FNREP; do
    [ -n "$FDAY" ] || continue
    dayname "$FDAY" && ishex "$REC_MSHA" || die clickhouse_unexpected_answer "a finding"
    isint "$FNREP" || die clickhouse_unexpected_answer "a finding count"
    # a squatter who plants again after every repair would be answered for ever: a hard ceiling per day, and its own alert reason
    if [ "$FNREP" -ge "${REPAIR_MAX:-3}" ]; then CEIL_DAYS="${CEIL_DAYS:+$CEIL_DAYS }$FDAY"; echo "repair: $FDAY already repaired $FNREP time(s), not again" >&2; continue; fi
    printf '%s' "$FOBJS" | tr ';' '\n' >"$W/rec.objs"
    REPAIR_MISSING=$FMISSING
    REPAIR_FINDING="toDateTime64('$FAT', 3, 'UTC')"
    REPAIR=1
    [ "$SHIP_USED" = 1 ] || ship_ready
    SHIP_USED=1
    echo "repair: $FDAY, the verifier found objects missing; putting them again" >&2
    export_day "$FDAY"
    REPAIR=0; REPAIR_FINDING=""
  done <"$W/findings.tsv"
fi

COUNT=0
while [ "$COUNT" -lt "$MAX_DAYS" ]; do
  next_day
  day_bounds "$ND"
  if [ "$HEAD_END" -lt "$DAY_END" ]; then WAITING=unsealed; break; fi
  _grace_end=$(CHQ -q "SELECT toString($DAY_END + $GRACE_SECONDS * 1000000000)") || chdie clickhouse_query_failed
  if [ "$NOW_NS" -lt "$_grace_end" ]; then WAITING=grace; break; fi
  [ "$SHIP_USED" = 1 ] || ship_ready
  SHIP_USED=1
  export_day "$ND"
  COUNT=$((COUNT + 1))
done
# a day that is not yet due is not news when other days were exported in this run
if [ "$DAYS_EXPORTED" -gt 0 ]; then WAITING=""; fi

# days exported without a signature (the key service was down, or signing was switched on later) within SIGN_BACKFILL_DAYS: the manifest is regenerated, must hash as
# the database recorded it, and only the signature is added, as an object of its own with the day's lock, which a locked day allows. Nothing is tried while the signing
# step says the key service cannot be used, and a run that already failed to sign stops here.
if [ "$SIGN_ENABLED" = 1 ] && [ "$MAX_RETAIN" -gt 0 ]; then
  CHQ -q "SELECT toString(day), msha, arrayStringConcat(objs, ';') FROM (SELECT day, argMax(manifest_sha256, recorded_at) AS msha, argMax(objects, recorded_at) AS objs FROM $EXPORT_TABLE GROUP BY day)
          WHERE day >= toDate(now('UTC')) - $SIGN_BACKFILL_DAYS AND NOT arrayExists(x -> x LIKE '%.sig|%', objs) ORDER BY day LIMIT $MAX_RETAIN FORMAT TSV" >"$W/unsigned.tsv" || chdie clickhouse_query_failed
  while IFS="$TAB" read -r SDAY REC_MSHA SOBJS; do
    [ -n "$SDAY" ] || continue
    dayname "$SDAY" && ishex "$REC_MSHA" || die clickhouse_unexpected_answer "an unsigned day"
    sign_prepare
    [ "$SIGN_OK" = 1 ] || break
    printf '%s' "$SOBJS" | tr ';' '\n' >"$W/rec.objs"
    REPAIR_MISSING=""; REPAIR_FINDING=""
    REPAIR=1; SIGN_LATE=1
    [ "$SHIP_USED" = 1 ] || ship_ready
    SHIP_USED=1
    echo "sign: $SDAY was exported without a signature; signing it now" >&2
    export_day "$SDAY"
    REPAIR=0; SIGN_LATE=0
  done <"$W/unsigned.tsv"
fi

if [ "$LOCK_ENABLED" = true ]; then
  # days exported earlier whose objects are not yet locked as configured. The date is counted from the day's covers_until, as at export time.
  # Never shortened: a longer retention already there is left, and the store refuses a shorter one.
  CHQ -q "SELECT toString(day), toString(want), mode, objs, msha, toString(cu) FROM (
            SELECT day, argMax(lock_state, recorded_at) AS ls, argMax(lock_mode, recorded_at) AS lm, argMax(retain_until_ns, recorded_at) AS ru,
                   arrayStringConcat(argMax(objects, recorded_at), ';') AS objs, argMax(manifest_sha256, recorded_at) AS msha,
                   argMax(covers_until_ns, recorded_at) AS cu,
                   cu + 86400000000000 * $LOCK_DAYS AS want, '$LOCK_MODE' AS mode
            FROM $EXPORT_TABLE GROUP BY day)
          WHERE want > $NOW_NS AND (ls != 'locked' OR ru < want OR (lm = 'GOVERNANCE' AND mode = 'COMPLIANCE'))
          ORDER BY day LIMIT $MAX_RETAIN FORMAT TSV" >"$W/pending.tsv" || chdie clickhouse_query_failed
  while IFS="$TAB" read -r PDAY PWANT PMODE POBJS PMSHA PCOV; do
    [ -n "$PDAY" ] || continue
    dayname "$PDAY" && isnum "$PWANT" && isnum "$PCOV" && ishex "$PMSHA" || die clickhouse_unexpected_answer "a pending day"
    [ "$PMODE" = "$LOCK_MODE" ] || die clickhouse_unexpected_answer "a pending day's mode"
    # the same bound for a covers recorded earlier: a lock is never extended from a date that lies after the present day
    [ "$PCOV" -le "$TODAY_END_NS" ] || die window_in_future "the recorded covers_until of $PDAY lies after the present day: no lock is applied"
    [ "$SHIP_USED" = 1 ] || ship_ready
    SHIP_USED=1
    q1 "SELECT formatDateTime(fromUnixTimestamp64Nano(toInt64($PWANT)), '%Y-%m-%dT%H:%i:%SZ', 'UTC')"; PRET=$R
    _first_task=""
    OLDIFS=$IFS
    IFS=';'
    for _o in $POBJS; do
      IFS=$OLDIFS
      _k=${_o%%|*}; _r=${_o#*|}; _b=${_r%%|*}; _s=${_r#*|}
      ishex "$_s" && isnum "$_b" || die bookkeeping_malformed "an object of $PDAY"
      mktask 'op=retain\nkey=%s\nbytes=%s\nsha256=%s\nretain=%s\ncovers=%s\n' "$_k" "$_b" "$_s" "$PRET" "$PCOV"
      _first_task=${_first_task:-$TASKN}
      IFS=';'
    done
    IFS=$OLDIFS
    drain 0
    # every object answered ok: the day is locked as configured; the store's own retain-until is the smallest reported (when it may be read)
    _min=$PWANT
    _k=$_first_task
    while [ "$_k" -le "$TASKN" ]; do
      _rr=$(result_of "$_k" retain_ns)
      if isnum "$_rr" && [ "$_rr" -lt "$_min" ]; then _min=$_rr; fi
      _k=$((_k + 1))
    done
    _py=${PDAY%%-*}; _pm=${PDAY#*-}; _pm=${_pm%%-*}; _pd=${PDAY##*-}
    lock_record "$PDAY" "$PRET" "$PWANT" "$PCOV" "$PMSHA" "$_py/$_pm/$_pd"
    CHQ -q "INSERT INTO $EXPORT_TABLE SELECT day, now64(3, 'UTC'), argMax(kind, recorded_at), argMax(first_seal_seq, recorded_at), argMax(last_seal_seq, recorded_at), argMax(chain_in, recorded_at), argMax(chain_out, recorded_at), argMax(row_count, recorded_at), argMax(parts, recorded_at), argMax(manifest_sha256, recorded_at), argMax(manifest_bytes, recorded_at), argMax(objects, recorded_at), 'locked', '$LOCK_MODE', $_min, argMax(covers_until_ns, recorded_at), argMax(finding_at, recorded_at), argMax(readback, recorded_at) FROM $EXPORT_TABLE WHERE day = toDate('$PDAY') GROUP BY day" || chdie bookkeeping_failed
    RETAINED=$((RETAINED + 1))
  done <"$W/pending.tsv"
fi

if [ "$RECHECK_DAYS" -gt 0 ] && [ "${S3_MODE:-readBack}" != writeOnly ]; then
  CHQ -q "SELECT arrayStringConcat(argMax(objects, recorded_at), ';') FROM $EXPORT_TABLE GROUP BY day ORDER BY day DESC LIMIT $RECHECK_DAYS FORMAT TSV" >"$W/recheck.tsv" || chdie clickhouse_query_failed
  while IFS= read -r POBJS; do
    [ -n "$POBJS" ] || continue
    [ "$SHIP_USED" = 1 ] || ship_ready
    SHIP_USED=1
    OLDIFS=$IFS
    IFS=';'
    for _o in $POBJS; do
      IFS=$OLDIFS
      _k=${_o%%|*}; _r=${_o#*|}; _b=${_r%%|*}; _s=${_r#*|}
      ishex "$_s" && isnum "$_b" || die bookkeeping_malformed "a recorded object"
      mktask 'op=check\nkey=%s\nbytes=%s\nsha256=%s\n' "$_k" "$_b" "$_s"
      CHECKED=$((CHECKED + 1))
      IFS=';'
    done
    IFS=$OLDIFS
    drain 0
  done <"$W/recheck.tsv"
fi

[ -z "$CEIL_DAYS" ] || die repair_ceiling "the days $CEIL_DAYS were repaired the maximum number of times and are still found not as recorded"
finish
