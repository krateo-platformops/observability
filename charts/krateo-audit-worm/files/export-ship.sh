#!/bin/bash
# shellcheck disable=SC2015,SC2059,SC2181
# The export Job's store half (AWS CLI image). It holds the store's key and no database login. It does what export-produce.sh
# puts in /work/q, one task at a time, in order, and answers each in <task>.result:
#
#   op=put     a file, once: head first, a conditional put (If-None-Match: *) where the store takes it, then a read-back of size,
#              sha256 and, with the lock on, mode and retain-until. An object that is already there with the same sha256 is
#              success; one with another sha256 is `object_differs`, never an overwrite.
#   op=retain  the retention of an object written without the lock (or with a shorter one): checked to be the very object first,
#              never shortened, never weakened, read back.
#   op=check   a recorded object is still there, with the recorded size and sha256.
#   op=probe   (write-only mode) puts a small object twice with the condition; the second answer must be 412 (does the store honour it?).
#   op=verify  (reader mode, the verifier's key) lists ALL versions of an object, hashes each, reads each one's mode and retain-until.
#
# S3_MODE: readBack (default: the key may head, get and list; an AccessDenied is an ERROR, never a switch), writeOnly (the key has PutObject and
# PutObjectRetention only: no head, get or list is ever sent; a 412 means "exists, not compared") or reader (the verifier: reads, never writes).
#   op=end     leave.
#
# No delete is ever issued, and nothing here passes a key as an argument: the store's key pair is in the environment of this
# container only (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY).
# Environment: S3_ENDPOINT S3_BUCKET S3_PREFIX (no slashes at the ends; may be empty) S3_REGION S3_PATH_STYLE (true|false),
# LOCK_ENABLED (true|false) LOCK_MODE (COMPLIANCE|GOVERNANCE) LOCK_DAYS (the retention in days, only to bound the dates it is asked to send).
set -u
W=/work
Q=$W/q
BUCKET=$S3_BUCKET
PFX=""
[ -z "$S3_PREFIX" ] || PFX="$S3_PREFIX/"
export AWS_EC2_METADATA_DISABLED=true AWS_PAGER="" HOME=$W/ship-home
# The CLI's own attempts and mode, and our loop by time (STORE_RETRY_SECONDS, STORE_RETRY_PAUSE), come from the Job (export.s3.retry); the defaults here are the chart's.
export AWS_MAX_ATTEMPTS="${AWS_MAX_ATTEMPTS:-3}" AWS_RETRY_MODE="${AWS_RETRY_MODE:-standard}"
export AWS_DEFAULT_REGION="${S3_REGION:-us-east-1}"
export AWS_CONFIG_FILE=$W/ship-home/config
mkdir -p "$HOME"
{
  printf '[default]\nregion = %s\n' "$AWS_DEFAULT_REGION"
  [ "$S3_PATH_STYLE" != true ] || printf 's3 =\n  addressing_style = path\n'
} >"$AWS_CONFIG_FILE"

trap 'touch "$W/ship.exited"' EXIT
exec 4>&2
trap '[ -z "${SC_PID:-}" ] || kill "$SC_PID" 2>/dev/null; exit 143' TERM INT
STORE_NOTE_FD=4 # the notes of the store loop go to the container's log, not into the error file of the call

# --- store_call begin: the same text in krateo-audit-worm files/export-ship.sh and krateo-store-backup lib.sh (hack/check-store-call.py compares them) ---
# store_retriable ERRFILE: 0 when the CLI's error is one that may pass: HTTP 500, 502, 503 or 504, SlowDown, ServiceUnavailable, InternalError, RequestTimeout,
# a throttle, a timeout, a refused or reset connection, a name that does not resolve. Anything else (AccessDenied, NoSuchKey, any other 4xx, a bad
# signature) is an answer and ends the call at once.
store_retriable() {
  grep -Eq 'An error occurred \((500|502|503|504|InternalError|ServiceUnavailable|SlowDown|RequestTimeout|Throttling|ThrottlingException|TooManyRequestsException)\)|Could not connect to the endpoint|[Cc]onnect timeout|[Rr]ead timeout|[Cc]onnection (was closed|reset|aborted)|Connection refused|EndpointConnectionError|Temporary failure in name resolution|Name or service not known|Broken pipe|IncompleteRead' "$1" 2>/dev/null
}
# store_call ERRFILE CMD ARGS...: runs CMD, and the standard output of the attempt that worked comes out. A failed attempt that store_retriable accepts is
# repeated every STORE_RETRY_PAUSE seconds (default 3) until STORE_RETRY_SECONDS (default 60) have passed since the call began; each repeat adds a line to
# $W/store_retries and a note to file descriptor STORE_NOTE_FD (default 2). Anything else ends the call at once with the exit code of CMD. The standard error of the last attempt is
# in ERRFILE. CMD runs in the background and the shell waits for it: bash runs a trap only after a foreground child has ended, and a TERM must be taken at once.
store_call() {
  local err=$1 rc n=0 start=$SECONDS pause=${STORE_RETRY_PAUSE:-3} limit=${STORE_RETRY_SECONDS:-60}
  shift
  while :; do
    "$@" >"$err.out" 2>"$err" &
    SC_PID=$!
    wait "$SC_PID"
    rc=$?
    SC_PID=""
    if [ "$rc" -eq 0 ]; then cat "$err.out"; return 0; fi
    store_retriable "$err" || return "$rc"
    [ $((SECONDS - start + pause)) -le "$limit" ] || return "$rc"
    n=$((n + 1))
    echo x >>"$W/store_retries"
    echo "store: attempt $n failed (exit $rc): $(head -c 200 "$err" | tr '\n' ' '); trying again in ${pause}s" >&"${STORE_NOTE_FD:-2}"
    sleep "$pause" &
    wait $!
  done
}
# --- store_call end ---
# The one way to the store. A small call (head, list, retention, lock configuration, head-bucket) waits 30 s for an answer; put-object and get-object, which move a
# day's files, wait 300 s: the wait is for the store's answer, not for the upload. A refusal that may pass is repeated by time (store_call).
S3() {
  local rc rt=30 e="$W/s3call.$BASHPID.err"
  case "${1:-} ${2:-}" in "s3api put-object" | "s3api get-object") rt=300 ;; esac
  # `s3 cp ... -` streams an object through a pipe (the read-back): a stream cannot be started again halfway, so it makes the CLI's own attempts only.
  if [ "${1:-} ${2:-}" = "s3 cp" ]; then aws --endpoint-url "$S3_ENDPOINT" --cli-connect-timeout 10 --cli-read-timeout 300 --no-cli-pager "$@"; return $?; fi
  store_call "$e" aws --endpoint-url "$S3_ENDPOINT" --cli-connect-timeout 10 --cli-read-timeout "$rt" --no-cli-pager "$@"
  rc=$?
  cat "$e" >&2 2>/dev/null
  rm -f "$e" "$e.out"
  return "$rc"
}
sanitize() { printf '%s' "$1" | tr -c 'A-Za-z0-9 ._:/=,|-' '_' | cut -c1-200; }
ERR=$W/ship.err
ERR_CLASS="" ERR_TEXT="" AR_FAIL="" LK_MODE="" LK_UNTIL="" LK_EPOCH=0

hex2b64() { printf "$(printf '%s' "$1" | sed 's/../\\x&/g')" | base64 -w0; }
b642hex() { printf '%s' "$1" | base64 -d | od -An -tx1 | tr -d ' \n'; }
iso2epoch() { date -u -d "$1" +%s 2>/dev/null; }

# classify the text of a failed call: absent, denied or unreachable
classify() {
  local e
  e=$(cat "$ERR" 2>/dev/null)
  case "$e" in
    *"(404)"* | *"Not Found"* | *NoSuchKey* | *NoSuchBucket*) ERR_CLASS=absent ;;
    *"(403)"* | *Forbidden* | *AccessDenied*) ERR_CLASS=denied ;;
    *PreconditionFailed* | *"(412)"* | *ConditionalRequestConflict*) ERR_CLASS=precondition ;;
    *NotImplemented* | *"(501)"* | *"not supported"* | *"not implemented"*) ERR_CLASS=unsupported ;;
    *InvalidRequest* | *ObjectLock* | *"Object Lock"* | *"object lock"*) ERR_CLASS=lockrefused ;;
    *BadDigest* | *"does not match"* | *XAmzContentSHA256Mismatch*) ERR_CLASS=digest ;;
    *) ERR_CLASS=other ;;
  esac
  ERR_TEXT=$(sanitize "$(head -c 300 "$ERR" 2>/dev/null)")
}

HEAD_JSON="" HEAD_STATE=""
head_obj() { # KEY -> HEAD_STATE present|absent|denied|other, HEAD_JSON
  HEAD_JSON=$(S3 s3api head-object --bucket "$BUCKET" --key "$1" --checksum-mode ENABLED 2>"$ERR")
  if [ $? -eq 0 ]; then HEAD_STATE=present; return 0; fi
  classify
  case "$ERR_CLASS" in absent) HEAD_STATE=absent ;; denied) HEAD_STATE=denied ;; *) HEAD_STATE=other ;; esac
  return 1
}

# sha_matches KEY BYTES SHA -> 0 when the object the last head_obj saw has these bytes and sha256 (the store's own checksum if it
# has one, else the object read once and hashed on the way: nothing is kept)
sha_matches() {
  local len cs got
  len=$(jq -r '.ContentLength // empty' <<<"$HEAD_JSON")
  [ "$len" = "$2" ] || return 1
  cs=$(jq -r '.ChecksumSHA256 // empty' <<<"$HEAD_JSON")
  if [ -n "$cs" ]; then
    [ "$(b642hex "$cs")" = "$3" ]
    return
  fi
  got=$(set -o pipefail; S3 s3 cp "s3://$BUCKET/$1" - 2>"$ERR" | sha256sum) || return 1
  [ "${got%% *}" = "$3" ]
}

# lock_state_of_head -> LK_MODE LK_UNTIL (ISO) LK_EPOCH
lock_state_of_head() {
  LK_MODE=$(jq -r '.ObjectLockMode // empty' <<<"$HEAD_JSON")
  LK_UNTIL=$(jq -r '.ObjectLockRetainUntilDate // empty' <<<"$HEAD_JSON")
  LK_EPOCH=0
  [ -z "$LK_UNTIL" ] || LK_EPOCH=$(iso2epoch "$LK_UNTIL") || LK_EPOCH=0
}
# lock_enough WANT_EPOCH -> 0 when the object has the configured mode (or COMPLIANCE for GOVERNANCE) with a date not before WANT
lock_enough() {
  lock_state_of_head
  [ -n "$LK_MODE" ] || return 1
  [ "$LK_MODE" = "$LOCK_MODE" ] || { [ "$LK_MODE" = COMPLIANCE ] && [ "$LOCK_MODE" = GOVERNANCE ]; } || return 1
  [ "$LK_EPOCH" -ge "$1" ]
}

RESULT_FILE=""
answer() { # status reason text [extra lines...]; writes the task's result atomically
  local st=$1 reason=$2 text=$3
  shift 3
  {
    printf 'status=%s\nreason=%s\ntext=%s\n' "$st" "$reason" "$(sanitize "$text")"
    printf '%s\n' "$@"
  } >"$RESULT_FILE.tmp"
  mv "$RESULT_FILE.tmp" "$RESULT_FILE"
}
FAILED=0
fail() { FAILED=1; answer failed "$1" "${2:-}"; }
# the read-back lines of the object the last head_obj saw
readback_lines() {
  lock_state_of_head
  printf 'bytes=%s\nsha256=%s\nmode=%s\nretain=%s\nretain_ns=%s000000000\nlocked=%s\n' \
    "$(jq -r '.ContentLength // empty' <<<"$HEAD_JSON")" "$1" "$LK_MODE" "$LK_UNTIL" "$LK_EPOCH" "$([ -n "$LK_MODE" ] && echo 1 || echo 0)"
}

# READ_DENIED: the key may not head or read objects (the least-privilege writer holds only PutObject and PutObjectRetention). Then nothing
# is compared here: the answer says readback=not_verified and the verifier, with the reader's login, is the check.
READ_DENIED=0
[ "${S3_MODE:-readBack}" != writeOnly ] || READ_DENIED=1
# check_retain_range RETAIN COVERS_NS -> 0, or sets AR_FAIL=lock_date_out_of_range. The date must lie between LOCK_DAYS-1 and LOCK_DAYS+2
# days after the covered instant, whatever produced it (a wrong clock, a wrong unit): nothing outside is ever sent. No number of days is
# coded here.
check_retain_range() {
  local want cov d
  want=$(iso2epoch "$1") || { AR_FAIL=bad_retain_date; return 1; }
  cov=$(($2 / 1000000000))
  d=$((want - cov))
  if [ "$d" -lt $(((LOCK_DAYS - 1) * 86400)) ] || [ "$d" -gt $(((LOCK_DAYS + 2) * 86400)) ]; then AR_FAIL=lock_date_out_of_range; return 1; fi
  # and, independent of anything the producer said (covers included), against THIS container's clock: never later than now + the days + 2
  [ "$want" -le $(($(date -u +%s) + (LOCK_DAYS + 2) * 86400)) ] || { AR_FAIL=lock_date_out_of_range; return 1; }
  return 0
}

# put_retention KEY RETAIN: a separate retention call (only for a lock turned on after the object was written). Sets AR_FAIL.
put_retention() {
  if ! S3 s3api put-object-retention --bucket "$BUCKET" --key "$1" --retention "Mode=$LOCK_MODE,RetainUntilDate=$2" 2>"$ERR"; then
    classify
    case "$ERR_CLASS" in denied) AR_FAIL=store_denied ;; absent) AR_FAIL=object_missing ;; *) AR_FAIL=lock_refused ;; esac
  fi
}

# apply_retention KEY RETAIN: never shortens, never weakens; then reads it back when the key may. Sets AR_FAIL (a reason) or "".
apply_retention() {
  local want_epoch mode
  AR_FAIL=""
  want_epoch=$(iso2epoch "$2") || { AR_FAIL=bad_retain_date; return; }
  if [ "$READ_DENIED" = 0 ]; then
    head_obj "$1" || { if [ "$HEAD_STATE" = denied ]; then AR_FAIL=store_denied; else AR_FAIL=object_missing; fi; return; }
  fi
  if [ "$READ_DENIED" = 1 ]; then
    # the store itself refuses to shorten or weaken a retention: its refusal is the answer
    put_retention "$1" "$2"
    return
  fi
  lock_state_of_head
  if [ -n "$LK_MODE" ] && [ "$LK_EPOCH" -ge "$want_epoch" ] && { [ "$LK_MODE" = "$LOCK_MODE" ] || [ "$LK_MODE" = COMPLIANCE ]; }; then return 0; fi
  # an existing longer retention stays: the new one is the longer of the two
  if [ -n "$LK_MODE" ] && [ "$LK_EPOCH" -gt "$want_epoch" ]; then return 0; fi
  mode=$LOCK_MODE
  [ "$LK_MODE" != COMPLIANCE ] || mode=COMPLIANCE
  if ! S3 s3api put-object-retention --bucket "$BUCKET" --key "$1" --retention "Mode=$mode,RetainUntilDate=$2" 2>"$ERR"; then
    classify
    AR_FAIL=lock_refused
    return
  fi
  head_obj "$1" || { AR_FAIL=readback_failed; return; }
  lock_enough "$want_epoch" || AR_FAIL=lock_not_in_force
}

do_put() { # KEY FILE BYTES SHA RETAIN COVERS UNCOND
  local key=$1 file=$2 bytes=$3 sha=$4 retain=$5 covers=$6 uncond=${7:-0} full="$PFX$1" b64 existed=0 args want=0 lockon=0 unverified=0
  [ -f "$file" ] || { fail local_file_missing "$file"; return; }
  # the lock is asked for only when it is on AND the day has a date; with it off no lock header and no retention call is ever built
  if [ "${LOCK_ENABLED:-false}" = true ] && [ -n "$retain" ]; then
    lockon=1
    AR_FAIL=""
    check_retain_range "$retain" "${covers:-0}" || { fail "$AR_FAIL" "$retain is not within the allowed range after the covered instant"; return; }
    want=$(iso2epoch "$retain") || { fail bad_retain_date "$retain"; return; }
  fi
  b64=$(hex2b64 "$sha")
  if [ "$READ_DENIED" = 0 ] && [ "$uncond" = 0 ]; then
    head_obj "$full"
    case "$HEAD_STATE" in
      present)
        if sha_matches "$full" "$bytes" "$sha"; then existed=1; else fail object_differs "$full is in the store with other content; it is never overwritten"; return; fi ;;
      absent) ;;
      denied) fail store_denied "$ERR_TEXT"; return ;;
      *) fail store_unreachable "$ERR_TEXT"; return ;;
    esac
  fi
  if [ "$existed" = 0 ]; then
    args=(s3api put-object --bucket "$BUCKET" --key "$full" --body "$file" --checksum-algorithm SHA256 --checksum-sha256 "$b64")
    # the lock travels IN the put: there is never an object without its lock, and a crash leaves it absent or locked
    if [ "$lockon" = 1 ]; then
      args+=(--object-lock-mode "$LOCK_MODE" --object-lock-retain-until-date "$retain")
    fi
    local try
    for try in conditional plain; do
      if [ "$try" = conditional ] && { [ "$COND_UNSUPPORTED" = 1 ] || [ "$uncond" = 1 ]; }; then continue; fi
      if [ "$try" = conditional ]; then
        S3 "${args[@]}" --if-none-match '*' >/dev/null 2>"$ERR"
      else
        # no conditional write on this store: the head above is the check (when the key may head; else a rerun adds an identical version)
        if [ "$READ_DENIED" = 0 ]; then
          head_obj "$full"
          [ "$HEAD_STATE" = absent ] || { fail store_unreachable "the object appeared while the conditional write was being tried"; return; }
        fi
        S3 "${args[@]}" >/dev/null 2>"$ERR"
      fi
      if [ $? -eq 0 ]; then break; fi
      classify
      case "$ERR_CLASS" in
        precondition)
          # a copy is there already (an earlier try, or somebody else): the same content is success; without read rights it is left to the verifier
          if [ "$READ_DENIED" = 0 ]; then
            head_obj "$full"
            if [ "$HEAD_STATE" = present ] && sha_matches "$full" "$bytes" "$sha"; then existed=1; break
            else fail object_differs "$full appeared during the write with other content"; return; fi
          fi
          existed=1; unverified=1; break ;;
        unsupported)
          if [ "$try" = conditional ]; then COND_UNSUPPORTED=1; echo "ship: this store does not take If-None-Match; writing plainly" >&2; continue; fi
          fail store_error "$ERR_TEXT"; return ;;
        lockrefused) fail bucket_without_lock "$ERR_TEXT"; return ;;
        denied) fail store_denied "$ERR_TEXT"; return ;;
        digest) fail upload_digest_mismatch "$ERR_TEXT"; return ;;
        *) fail store_unreachable "$ERR_TEXT"; return ;;
      esac
    done
  fi
  # a pre-existing object written without the lock, or with a shorter one: apply it now (readable stores only)
  if [ "$lockon" = 1 ] && [ "$existed" = 1 ] && [ "$unverified" = 0 ] && [ "$READ_DENIED" = 0 ]; then
    apply_retention "$full" "$retain"
    [ -z "$AR_FAIL" ] || { fail "$AR_FAIL" "${ERR_TEXT:-$full}"; return; }
  fi
  # read back: size, sha256 and (lock on) mode and retain-until, as the store reports them, when the key may
  if [ "$READ_DENIED" = 0 ] && [ "$unverified" = 0 ]; then
    head_obj "$full"
    if [ "$HEAD_STATE" != present ]; then fail readback_failed "$ERR_TEXT"; return
    else
      sha_matches "$full" "$bytes" "$sha" || { fail readback_mismatch "$full does not read back with the size and sha256 that were written"; return; }
      if [ "$lockon" = 1 ]; then
        lock_enough "$want" || { fail lock_not_in_force "$full reads back with mode '$LK_MODE' until '$LK_UNTIL', wanted $LOCK_MODE until $retain"; return; }
      fi
    fi
  fi
  if [ "$READ_DENIED" = 1 ] || [ "$unverified" = 1 ]; then
    echo "ship: put $key existed=$existed readback=not_verified" >&2
    answer ok "" "" "existed=$existed" "readback=not_verified" "bytes=$bytes" "sha256=$sha"
  else
    echo "ship: put $key existed=$existed locked=$([ -n "$LK_MODE" ] && echo yes || echo no)" >&2
    answer ok "" "" "existed=$existed" "readback=verified" "$(readback_lines "$sha")"
  fi
}

do_retain() { # KEY BYTES SHA RETAIN COVERS
  local full="$PFX$1"
  AR_FAIL=""
  check_retain_range "$4" "${5:-0}" || { fail "$AR_FAIL" "$4 is not within the allowed range after the covered instant"; return; }
  if [ "$READ_DENIED" = 0 ]; then
    head_obj "$full" || { fail "$([ "$HEAD_STATE" = absent ] && echo object_missing || { [ "$HEAD_STATE" = denied ] && echo store_denied || echo store_unreachable; })" "$ERR_TEXT"; return; }
  fi
  if [ "$READ_DENIED" = 0 ]; then
    sha_matches "$full" "$2" "$3" || { fail object_differs "$full is not the object that was exported"; return; }
  fi
  apply_retention "$full" "$4"
  [ -z "$AR_FAIL" ] || { fail "$AR_FAIL" "${ERR_TEXT:-$full}"; return; }
  echo "ship: retention of $1 applied" >&2
  if [ "$READ_DENIED" = 1 ]; then answer ok "" "" "readback=not_verified"; else answer ok "" "" "readback=verified" "$(readback_lines "$3")"; fi
}

do_check() { # KEY BYTES SHA
  local full="$PFX$1"
  if [ "$READ_DENIED" = 1 ]; then answer ok "" "" "readback=not_verified"; return; fi
  head_obj "$full" || {
    fail "$([ "$HEAD_STATE" = absent ] && echo object_missing || { [ "$HEAD_STATE" = denied ] && echo store_denied || echo store_unreachable; })" "$ERR_TEXT"; return
  }
  sha_matches "$full" "$2" "$3" || { fail object_differs "$full no longer has the size and sha256 that were exported"; return; }
  answer ok "" "" "readback=verified" "$(readback_lines "$3")"
}

# probe KEY FILE: does the store honour If-None-Match? Two conditional puts of the same small object: the second must be refused (412). A first
# 412 means an earlier run made it. Answers cond=works|ignored|unsupported. A write-only key cannot read, so this is the only way to know.
probe() {
  local full="$PFX$1" file=$2 b64
  b64=$(hex2b64 "$(sha256sum <"$file" | cut -c1-64)")
  local args=(s3api put-object --bucket "$BUCKET" --key "$full" --body "$file" --checksum-algorithm SHA256 --checksum-sha256 "$b64" --if-none-match '*')
  S3 "${args[@]}" >/dev/null 2>"$ERR"
  if [ $? -ne 0 ]; then
    classify
    case "$ERR_CLASS" in
      precondition) ;;
      unsupported) answer ok "" "" "cond=unsupported"; COND_UNSUPPORTED=1; return ;;
      denied) fail store_denied "$ERR_TEXT"; return ;;
      *) fail store_unreachable "$ERR_TEXT"; return ;;
    esac
  fi
  S3 "${args[@]}" >/dev/null 2>"$ERR"
  if [ $? -eq 0 ]; then answer ok "" "" "cond=ignored"; return; fi
  classify
  case "$ERR_CLASS" in
    precondition) answer ok "" "" "cond=works" ;;
    unsupported) answer ok "" "" "cond=unsupported"; COND_UNSUPPORTED=1 ;;
    denied) fail store_denied "$ERR_TEXT" ;;
    *) fail store_unreachable "$ERR_TEXT" ;;
  esac
}

# do_verify KEY BYTES SHA RETAIN_ISO MODE: every VERSION of the object, as the reader sees it. Counts the versions with the recorded sha256 (matching)
# and the others (foreign); of the matching ones, how many carry the expected mode and retain-until, an earlier one, a later one, none. A thing the
# store cannot answer is named in `unchecked`, never counted as passed. Never sets FAILED: one unreadable object must not stop the others.
do_verify() {
  local full="$PFX$1" vlist n=0 matching=0 foreign=0 ok=0 early=0 late=0 none=0 weak=0 fids="" unchecked="" want=0 vid h cs got rj mode until ep vsha
  [ -z "$4" ] || want=$(iso2epoch "$4") || want=0
  if ! vlist=$(S3 s3api list-object-versions --bucket "$BUCKET" --prefix "$full" --output json 2>"$ERR"); then
    classify
    case "$ERR_CLASS" in denied) unchecked="list_versions" ;; *) answer ok "" "" "unreadable=$ERR_CLASS" ; return ;; esac
    # without ListBucketVersions only the current version can be looked at
    vlist='{"Versions":[{"Key":"'"$full"'","VersionId":"null","IsLatest":true}]}'
  fi
  while IFS= read -r vid; do
    [ -n "$vid" ] || continue
    n=$((n + 1))
    h=$(S3 s3api head-object --bucket "$BUCKET" --key "$full" --version-id "$vid" --checksum-mode ENABLED 2>"$ERR") || { classify; answer ok "" "" "unreadable=$ERR_CLASS"; return; }
    vsha=""
    if [ "$(jq -r '.ContentLength // empty' <<<"$h")" = "$2" ]; then
      cs=$(jq -r '.ChecksumSHA256 // empty' <<<"$h")
      if [ -n "$cs" ]; then vsha=$(b642hex "$cs")
      else
        got=$(set -o pipefail; S3 s3api get-object --bucket "$BUCKET" --key "$full" --version-id "$vid" "$W/verify.tmp" >/dev/null 2>"$ERR" && sha256sum <"$W/verify.tmp") || { classify; rm -f "$W/verify.tmp"; answer ok "" "" "unreadable=$ERR_CLASS"; return; }
        rm -f "$W/verify.tmp"; vsha=${got%% *}
      fi
    fi
    if [ "$vsha" != "$3" ]; then foreign=$((foreign + 1)); fids="${fids:+$fids,}$(printf '%s' "$vid" | tr -c 'A-Za-z0-9._-' _ | cut -c1-80)"; continue; fi
    matching=$((matching + 1))
    [ -n "$4" ] || continue
    if rj=$(S3 s3api get-object-retention --bucket "$BUCKET" --key "$full" --version-id "$vid" --output json 2>"$ERR"); then
      mode=$(jq -r '.Retention.Mode // empty' <<<"$rj"); until=$(jq -r '.Retention.RetainUntilDate // empty' <<<"$rj")
      if [ -z "$mode" ]; then none=$((none + 1)); continue; fi
      ep=$(iso2epoch "$until") || ep=0
      if [ "$mode" != "$5" ] && ! { [ "$mode" = COMPLIANCE ] && [ "$5" = GOVERNANCE ]; }; then weak=$((weak + 1)); fi
      if [ "$ep" -lt "$want" ]; then early=$((early + 1)); elif [ "$ep" -gt "$want" ]; then late=$((late + 1)); else ok=$((ok + 1)); fi
    else
      classify
      case "$ERR_CLASS" in
        denied) unchecked="${unchecked:+$unchecked+}retention" ;;
        absent) none=$((none + 1)) ;;
        *) answer ok "" "" "unreadable=$ERR_CLASS"; return ;;
      esac
    fi
  done < <(jq -r --arg k "$full" '.Versions[]? | select(.Key == $k) | .VersionId' <<<"$vlist")
  answer ok "" "" "versions=$n" "matching=$matching" "foreign=$foreign" "foreign_ids=$fids" "ret_ok=$ok" "ret_early=$early" "ret_late=$late" "ret_none=$none" "ret_weak=$weak" "unchecked=${unchecked:-}"
}

# ---------------------------------------------------------------- preflight
COND_UNSUPPORTED=0
[ "${S3_CONDITIONAL:-true}" = true ] || COND_UNSUPPORTED=1
[ "$COND_UNSUPPORTED" = 0 ] || echo "ship: conditional writes are switched off (export.s3.conditionalWrite=false): a second put of an object makes a second version" >&2
preflight() {
  # a write-only key sends nothing but puts: no head, no list, no lock-configuration read, not even here
  if [ "${S3_MODE:-readBack}" = writeOnly ]; then printf 'status=ok\n'; return; fi
  if ! S3 s3api head-bucket --bucket "$BUCKET" >/dev/null 2>"$ERR"; then
    classify
    case "$ERR_CLASS" in
      absent) printf 'status=failed\nreason=bucket_missing\ntext=%s\n' "$ERR_TEXT" ;;
      denied) printf 'status=failed\nreason=store_denied\ntext=%s\n' "$ERR_TEXT"; return ;;
      *) printf 'status=failed\nreason=store_unreachable\ntext=%s\n' "$ERR_TEXT"; return ;;
    esac
    case "$ERR_CLASS" in absent) return ;; esac
  fi
  if [ "${LOCK_ENABLED:-false}" = true ]; then
    local cfg
    if cfg=$(S3 s3api get-object-lock-configuration --bucket "$BUCKET" 2>"$ERR"); then
      if [ "$(jq -r '.ObjectLockConfiguration.ObjectLockEnabled // empty' <<<"$cfg")" != Enabled ]; then
        printf 'status=failed\nreason=bucket_without_lock\ntext=the bucket does not have Object Lock enabled\n'
        return
      fi
    else
      classify
      case "$(cat "$ERR")" in
        *ObjectLockConfigurationNotFound*) printf 'status=failed\nreason=bucket_without_lock\ntext=the bucket does not have Object Lock enabled\n'; return ;;
        *)
          # the key may not be allowed to read the configuration; a put with lock headers on a bucket without the lock is refused by the store itself
          echo "ship: the bucket's lock configuration could not be read ($ERR_CLASS); the writes will prove it" >&2 ;;
      esac
    fi
  fi
  printf 'status=ok\n'
}
preflight >"$W/ship.ready.tmp"
mv "$W/ship.ready.tmp" "$W/ship.ready"

# ---------------------------------------------------------------- the tasks, in order
n=1
idle=0
while :; do
  f=$(printf '%06d' "$n")
  if [ ! -f "$Q/$f.task" ]; then
    sleep 0.2
    idle=$((idle + 1))
    if [ "$idle" -gt 9000 ]; then echo "ship: no task for 30 minutes; leaving" >&2; exit 1; fi
    continue
  fi
  idle=0
  RESULT_FILE=$Q/$f.result
  op="" key="" file="" bytes="" sha="" retain="" covers="" uncond="" mode=""
  while IFS='=' read -r k v; do
    case "$k" in
      op) op=$v ;; key) key=$v ;; file) file=$v ;; bytes) bytes=$v ;; sha256) sha=$v ;; retain) retain=$v ;; covers) covers=$v ;; uncond) uncond=$v ;; mode) mode=$v ;;
    esac
  done <"$Q/$f.task"
  if [ "$op" = end ]; then answer ok "" ""; exit 0; fi
  if [ "$FAILED" = 1 ]; then
    # after a failure nothing else is written: the manifest must never follow a part that did not make it
    answer failed skipped_after_failure "an earlier object of this run failed"
    n=$((n + 1))
    continue
  fi
  if ! [[ "$key" =~ ^([0-9]{4}/[0-9]{2}/[0-9]{2}|probe)/[A-Za-z0-9._-]+$ && "$bytes" =~ ^[0-9]+$ && "$sha" =~ ^[0-9a-f]{64}$ && "$retain" =~ ^[0-9TZ:-]*$ && "$covers" =~ ^[0-9]*$ && "$uncond" =~ ^[01]?$ && "$mode" =~ ^[A-Z]*$ ]]; then
    fail bad_task "a task of the queue is malformed"
  else
    case "$op" in
      put) case "$file" in "$W"/*) do_put "$key" "$file" "$bytes" "$sha" "$retain" "$covers" "${uncond:-0}" ;; *) fail bad_task "a file outside the work volume" ;; esac ;;
      retain) do_retain "$key" "$bytes" "$sha" "$retain" "$covers" ;;
      check) do_check "$key" "$bytes" "$sha" ;;
      verify) do_verify "$key" "$bytes" "$sha" "$retain" "$mode" ;;
      probe) case "$file" in "$W"/*) probe "$key" "$file" ;; *) fail bad_task "a file outside the work volume" ;; esac ;;
      *) fail bad_task "unknown op" ;;
    esac
  fi
  n=$((n + 1))
done
