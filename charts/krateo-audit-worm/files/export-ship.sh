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
#   op=end     leave.
#
# No delete is ever issued, and nothing here passes a key as an argument: the store's key pair is in the environment of this
# container only (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY).
# Environment: S3_ENDPOINT S3_BUCKET S3_PREFIX (no slashes at the ends; may be empty) S3_REGION S3_PATH_STYLE (true|false),
# LOCK_ENABLED (true|false) LOCK_MODE (COMPLIANCE|GOVERNANCE).
set -u
W=/work
Q=$W/q
BUCKET=$S3_BUCKET
PFX=""
[ -z "$S3_PREFIX" ] || PFX="$S3_PREFIX/"
export AWS_EC2_METADATA_DISABLED=true AWS_MAX_ATTEMPTS=5 AWS_RETRY_MODE=standard AWS_PAGER="" HOME=$W/ship-home
export AWS_DEFAULT_REGION="${S3_REGION:-us-east-1}"
export AWS_CONFIG_FILE=$W/ship-home/config
mkdir -p "$HOME"
{
  printf '[default]\nregion = %s\n' "$AWS_DEFAULT_REGION"
  [ "$S3_PATH_STYLE" != true ] || printf 's3 =\n  addressing_style = path\n'
} >"$AWS_CONFIG_FILE"

trap 'touch "$W/ship.exited"' EXIT

S3() { aws --endpoint-url "$S3_ENDPOINT" --cli-connect-timeout 10 --cli-read-timeout 300 --no-cli-pager "$@"; }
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

# apply_retention KEY RETAIN: never shortens, never weakens; then reads it back. Sets AR_FAIL (a reason) or "".
apply_retention() {
  local want_epoch
  AR_FAIL=""
  want_epoch=$(iso2epoch "$2") || { AR_FAIL=bad_retain_date; return; }
  head_obj "$1" || { AR_FAIL=object_missing; return; }
  lock_state_of_head
  if [ -n "$LK_MODE" ] && [ "$LK_EPOCH" -ge "$want_epoch" ] && { [ "$LK_MODE" = "$LOCK_MODE" ] || [ "$LK_MODE" = COMPLIANCE ]; }; then return 0; fi
  # an existing longer retention stays: the new one is the longer of the two
  if [ -n "$LK_MODE" ] && [ "$LK_EPOCH" -gt "$want_epoch" ]; then return 0; fi
  local mode=$LOCK_MODE
  [ "$LK_MODE" != COMPLIANCE ] || mode=COMPLIANCE
  if ! S3 s3api put-object-retention --bucket "$BUCKET" --key "$1" --retention "Mode=$mode,RetainUntilDate=$2" 2>"$ERR"; then
    classify
    AR_FAIL=lock_not_applied
    return
  fi
  head_obj "$1" || { AR_FAIL=readback_failed; return; }
  lock_enough "$want_epoch" || AR_FAIL=lock_not_applied
}

do_put() { # KEY FILE BYTES SHA RETAIN
  local key=$1 file=$2 bytes=$3 sha=$4 retain=$5 full="$PFX$1" b64 existed=0 args want=0
  [ -f "$file" ] || { fail local_file_missing "$file"; return; }
  [ -z "$retain" ] || want=$(iso2epoch "$retain") || { fail bad_retain_date "$retain"; return; }
  b64=$(hex2b64 "$sha")
  head_obj "$full"
  case "$HEAD_STATE" in
    present)
      if sha_matches "$full" "$bytes" "$sha"; then existed=1; else fail object_differs "$full is in the store with other content; it is never overwritten"; return; fi ;;
    absent) ;;
    denied) fail store_denied "$ERR_TEXT"; return ;;
    *) fail store_unreachable "$ERR_TEXT"; return ;;
  esac
  if [ "$existed" = 0 ]; then
    args=(s3api put-object --bucket "$BUCKET" --key "$full" --body "$file" --checksum-algorithm SHA256 --checksum-sha256 "$b64")
    if [ "$LOCK_ENABLED" = true ] && [ -n "$retain" ]; then
      args+=(--object-lock-mode "$LOCK_MODE" --object-lock-retain-until-date "$retain")
    fi
    local try
    for try in conditional plain; do
      if [ "$try" = conditional ] && [ "$COND_UNSUPPORTED" = 1 ]; then continue; fi
      if [ "$try" = conditional ]; then
        S3 "${args[@]}" --if-none-match '*' >/dev/null 2>"$ERR"
      else
        # no conditional write on this store: the head above is the check
        head_obj "$full"
        [ "$HEAD_STATE" = absent ] || { fail store_unreachable "the object appeared while the conditional write was being tried"; return; }
        S3 "${args[@]}" >/dev/null 2>"$ERR"
      fi
      if [ $? -eq 0 ]; then break; fi
      classify
      case "$ERR_CLASS" in
        precondition)
          # somebody wrote it between our head and our put: the same content is success
          head_obj "$full"
          if [ "$HEAD_STATE" = present ] && sha_matches "$full" "$bytes" "$sha"; then existed=1; break; fi
          fail object_differs "$full appeared during the write with other content"; return ;;
        unsupported)
          if [ "$try" = conditional ]; then COND_UNSUPPORTED=1; echo "ship: this store does not take If-None-Match; checking with a head instead" >&2; continue; fi
          fail store_error "$ERR_TEXT"; return ;;
        lockrefused) fail bucket_without_lock "$ERR_TEXT"; return ;;
        denied) fail store_denied "$ERR_TEXT"; return ;;
        digest) fail upload_digest_mismatch "$ERR_TEXT"; return ;;
        *) fail store_unreachable "$ERR_TEXT"; return ;;
      esac
    done
  fi
  # a pre-existing object written without the lock, or with a shorter one: apply it now
  if [ "$LOCK_ENABLED" = true ] && [ -n "$retain" ] && [ "$existed" = 1 ]; then
    apply_retention "$full" "$retain"
    [ -z "$AR_FAIL" ] || { fail "$AR_FAIL" "${ERR_TEXT:-$full}"; return; }
  fi
  # read back: size, sha256 and (lock on) mode and retain-until, as the store reports them
  head_obj "$full" || { fail readback_failed "$ERR_TEXT"; return; }
  sha_matches "$full" "$bytes" "$sha" || { fail readback_mismatch "$full does not read back with the size and sha256 that were written"; return; }
  if [ "$LOCK_ENABLED" = true ] && [ -n "$retain" ]; then
    lock_enough "$want" || { fail lock_not_in_force "$full reads back with mode '$LK_MODE' until '$LK_UNTIL', wanted $LOCK_MODE until $retain"; return; }
  fi
  echo "ship: put $key existed=$existed locked=$([ -n "$LK_MODE" ] && echo yes || echo no)" >&2
  answer ok "" "" "existed=$existed" "$(readback_lines "$sha")"
}

do_retain() { # KEY BYTES SHA RETAIN
  local full="$PFX$1"
  head_obj "$full" || { fail "$([ "$HEAD_STATE" = absent ] && echo object_missing || echo store_unreachable)" "$ERR_TEXT"; return; }
  sha_matches "$full" "$2" "$3" || { fail object_differs "$full is not the object that was exported"; return; }
  apply_retention "$full" "$4"
  [ -z "$AR_FAIL" ] || { fail "$AR_FAIL" "${ERR_TEXT:-$full}"; return; }
  echo "ship: retention of $1 applied" >&2
  answer ok "" "" "$(readback_lines "$3")"
}

do_check() { # KEY BYTES SHA
  local full="$PFX$1"
  head_obj "$full" || { fail "$([ "$HEAD_STATE" = absent ] && echo object_missing || echo store_unreachable)" "$ERR_TEXT"; return; }
  sha_matches "$full" "$2" "$3" || { fail object_differs "$full no longer has the size and sha256 that were exported"; return; }
  answer ok "" "" "$(readback_lines "$3")"
}

# ---------------------------------------------------------------- preflight
COND_UNSUPPORTED=0
preflight() {
  if ! S3 s3api head-bucket --bucket "$BUCKET" >/dev/null 2>"$ERR"; then
    classify
    case "$ERR_CLASS" in
      absent) printf 'status=failed\nreason=bucket_missing\ntext=%s\n' "$ERR_TEXT" ;;
      denied) printf 'status=failed\nreason=store_denied\ntext=%s\n' "$ERR_TEXT" ;;
      *) printf 'status=failed\nreason=store_unreachable\ntext=%s\n' "$ERR_TEXT" ;;
    esac
    return
  fi
  if [ "$LOCK_ENABLED" = true ]; then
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
  op="" key="" file="" bytes="" sha="" retain=""
  while IFS='=' read -r k v; do
    case "$k" in
      op) op=$v ;; key) key=$v ;; file) file=$v ;; bytes) bytes=$v ;; sha256) sha=$v ;; retain) retain=$v ;;
    esac
  done <"$Q/$f.task"
  if [ "$op" = end ]; then answer ok "" ""; exit 0; fi
  if [ "$FAILED" = 1 ]; then
    # after a failure nothing else is written: the manifest must never follow a part that did not make it
    answer failed skipped_after_failure "an earlier object of this run failed"
    n=$((n + 1))
    continue
  fi
  if ! [[ "$key" =~ ^[0-9]{4}/[0-9]{2}/[0-9]{2}/[A-Za-z0-9._-]+$ && "$bytes" =~ ^[0-9]+$ && "$sha" =~ ^[0-9a-f]{64}$ && "$retain" =~ ^[0-9TZ:-]*$ ]]; then
    fail bad_task "a task of the queue is malformed"
  else
    case "$op" in
      put) case "$file" in "$W"/*) do_put "$key" "$file" "$bytes" "$sha" "$retain" ;; *) fail bad_task "a file outside the work volume" ;; esac ;;
      retain) do_retain "$key" "$bytes" "$sha" "$retain" ;;
      check) do_check "$key" "$bytes" "$sha" ;;
      *) fail bad_task "unknown op" ;;
    esac
  fi
  n=$((n + 1))
done
