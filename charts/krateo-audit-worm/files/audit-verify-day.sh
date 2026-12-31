#!/usr/bin/env bash
# Checks downloaded days of the audit export against the hash chain, with no database and no cluster.
#
#   audit-verify-day.sh [--sample N] [--retention-days N] [--now EPOCH_SECONDS]
#                       [--manifest-sha256 HASH | --recorded FILE]
#                       [--manifest-pubkey PEM ...] [--head-pubkey PEM ...] [--chain-origin HASH] [--installation ID] DAYDIR [DAYDIR ...]
#
# DAYDIR is a directory with the files of one UTC day (manifest.json, seals.jsonl, rows-0001.jsonl.gz, ...), as
# downloaded from <prefix>/<YYYY>/<MM>/<DD>/. Several directories are checked in the order given, and the links between
# consecutive days too (a missing day shows as `missing_day`).
#
# --retention-days N  the retention the export was configured with. Days older than the oldest directory given whose retention has passed
#             are `expired` (the bucket's lifecycle removes them, which is correct), not `missing_day`, and the chain is then verified
#             from the oldest directory given ("chain verified from <day>"). Without it, a missing earlier day is only noted.
#             Lock records (lock-*.json) are checked against it too. --now is for tests: the clock to use.
# WHICH VERSION COUNTS. A store with versions can hold several copies of manifest.json and of each file, and neither the newest nor the oldest
# is the one that counts (the hash chain has no key: anyone with write access can recompute a consistent one). The version that counts is the version of
# manifest.json whose sha256 equals the one the database RECORDED for the day, and of each file the version the manifest names by sha256;
# every other version is an incident (`version_differs`). Get the recorded hashes from the database, not from the bucket:
#   SELECT day, argMax(manifest_sha256, recorded_at) FROM krateo_audit_export GROUP BY day ORDER BY day FORMAT TSV
# with a login that has SELECT on that one table (the verifier's, or a read-only auditor login), and save the lines `day sha256` as FILE.
#   --manifest-sha256 HASH  the recorded hash of the (one) day given.   --recorded FILE  lines `YYYY-MM-DD HASH`, for any number of days.
# The directory then holds manifest.json and its other versions as manifest.json.v-<versionId>, and the files likewise. WITHOUT either option the
# script can only say the files are internally consistent, and the last line says so: "origin not proven".
# Files beside the manifest's own list that are allowed: lock-<UTC time>.json (one per application of a lock) and other VERSIONS of a listed
# file, downloaded as <name>.v-<versionId>: identical versions are fine, a version that differs is `version_differs`.
#
# THE SIGNATURE. An export written with export.signing has, beside each day, manifest.<sha256 of the manifest>.<16 hex>.sig: a signature, made by a key in a
# key service that is not the database, over a short message that names the day, the manifest's sha256, the chain's origin (the seal_hash of seal 1) and an
# optional installation label. With --manifest-pubkey (the PEM public key of that key, from YOUR pinned copy; repeat it for every version) this script checks
# it offline with openssl, and then the manifest it names is the record of this check: no database, no recorded hash. A day whose manifest has no signature that verifies
# is `signature`, so a consistent false day written by someone who can write to the bucket fails. The script compares the chain origin across the days given
# (and with --chain-origin HASH, the origin you know: the seal_hash of seal 1) and the installation label (--installation ID). What the signature proves: the
# export job, with access to the key service, made this manifest at the latest on the time in the message, which is not before the day's end. Whoever controls that
# job AND the database can sign false days from then on, and cannot change a day that is already locked.
# --head-pubkey PEM (repeatable) checks checkpoints.jsonl, the signed heads the sealer wrote during the day (a different key): each head's signature, and that its
# seal is the very seal of seals.jsonl. The newest seal of a day is covered by a head only in the NEXT day's file: the script says so, it is not a problem.
#
# Needs bash 4 or later, jq, sha256sum and gzip (zstd for .zst parts), and the usual wc, base64 and date; openssl with either pubkey option. Nothing else.
# --sample N  hashes the pre-image of every Nth row (default 1: every row; 0: none, which checks everything else only).
#             Each hashed row costs about three process starts, so a day of a million rows takes about an hour;
#             the other checks read the files once.
#
# Prints one line per problem, each starting with its class
#   manifest  file  seal  segment  row  count  lock  chain_link  missing_day  version_differs  signature
# (`info` and `expired` lines are not problems.)
# and ends with `ok ...` (exit 0) or `FAILED ...` (exit 1). Exit 2: a tool is missing or the arguments are wrong.
export LC_ALL=C
set -u

SAMPLE=1 RETENTION="" NOW="" EXPECT_SHA="" RECORDED="" CHAIN_ORIGIN="" INSTALLATION=""
MPUBKEYS=() HPUBKEYS=()
USAGE="usage: $0 [--sample N] [--retention-days N] [--now EPOCH] [--manifest-sha256 HASH | --recorded FILE] [--manifest-pubkey PEM ...] [--head-pubkey PEM ...] [--chain-origin HASH] [--installation ID] DAYDIR..."
while [ "$#" -gt 0 ]; do
  case "$1" in
    --sample) SAMPLE="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --retention-days) RETENTION="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --now) NOW="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --manifest-sha256) EXPECT_SHA="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --recorded) RECORDED="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --manifest-pubkey) MPUBKEYS+=("${2:-}"); shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --head-pubkey) HPUBKEYS+=("${2:-}"); shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --chain-origin) CHAIN_ORIGIN="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    --installation) INSTALLATION="${2:-}"; shift 2 2>/dev/null || { echo "$USAGE" >&2; exit 2; } ;;
    *) break ;;
  esac
done
case "$SAMPLE" in '' | *[!0-9]*) echo "--sample takes a number" >&2; exit 2 ;; esac
case "$RETENTION" in *[!0-9]*) echo "--retention-days takes a number" >&2; exit 2 ;; esac
case "$NOW" in *[!0-9]*) echo "--now takes seconds since the epoch" >&2; exit 2 ;; esac
[ -n "$NOW" ] || NOW=$(date -u +%s)
if [ -n "$EXPECT_SHA" ] && ! [[ "$EXPECT_SHA" =~ ^[0-9a-f]{64}$ ]]; then echo "--manifest-sha256 takes 64 hex digits" >&2; exit 2; fi
if [ -n "$EXPECT_SHA" ] && [ -n "$RECORDED" ]; then echo "give --manifest-sha256 or --recorded, not both" >&2; exit 2; fi
if [ -n "$RECORDED" ] && [ ! -r "$RECORDED" ]; then echo "--recorded: cannot read $RECORDED" >&2; exit 2; fi
[ "$#" -ge 1 ] || { echo "$USAGE" >&2; exit 2; }
if [ -n "$CHAIN_ORIGIN" ] && ! [[ "$CHAIN_ORIGIN" =~ ^[0-9a-f]{64}$ ]]; then echo "--chain-origin takes 64 hex digits" >&2; exit 2; fi
if [ -n "$INSTALLATION" ] && ! [[ "$INSTALLATION" =~ ^[A-Za-z0-9._-]{1,64}$ ]]; then echo "--installation takes letters, digits, '.', '_' and '-'" >&2; exit 2; fi
for k in ${MPUBKEYS[@]+"${MPUBKEYS[@]}"} ${HPUBKEYS[@]+"${HPUBKEYS[@]}"}; do
  [ -r "$k" ] || { echo "cannot read the public key file '$k'" >&2; exit 2; }
done
NEED_TOOLS="jq sha256sum gzip wc base64"
if [ "${#MPUBKEYS[@]}" -gt 0 ] || [ "${#HPUBKEYS[@]}" -gt 0 ]; then NEED_TOOLS="$NEED_TOOLS openssl"; fi
for t in $NEED_TOOLS; do
  command -v "$t" >/dev/null 2>&1 || { echo "missing tool: $t" >&2; exit 2; }
done

if [ "${BASH_VERSINFO[0]}" -lt 4 ]; then echo "needs bash 4 or later (on macOS: brew install bash)" >&2; exit 2; fi
PROBLEMS=0
ORIGIN_DB=0 ORIGIN_SIG=0
SIG_ORIGIN="" SIG_INSTALL="" SIG_WHY="" HEAD_MAX_SEQ=0 LAST_SEQ_ALL=0 SEAL1_HASH=""
TOTAL_ROWS=0
DAYS=0
bad() { echo "$1 $2: $3"; PROBLEMS=$((PROBLEMS + 1)); }

HEX64='^[0-9a-f]{64}$'
EMPTY_SHA=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
NS_DAY=86400000000000
WORK=$(mktemp -d) || exit 2
trap 'rm -rf "$WORK"' EXIT

sha_file() { local h; h=$(sha256sum <"$1") || return 1; echo "${h%% *}"; }
sha_text() { local h; h=$(printf '%s' "$1" | sha256sum) || return 1; echo "${h%% *}"; }
size_of() { local n; n=$(wc -c <"$1") || return 1; echo "${n//[[:space:]]/}"; }
# decompress NAME FILE -> stdout
decompress() {
  case "$1" in
    *.gz) gzip -dc "$2" ;;
    *.zst) zstd -dc "$2" ;;
    *) return 1 ;;
  esac
}
GENESIS=$(sha_text krateo-audit-genesis)

# ---- signatures (openssl, offline)
# not the digest of nothing (e3b0c442...): a file that is no key hashes to that, and it must give no fingerprint
fp_of_pem() { openssl pkey -pubin -in "$1" -outform DER 2>/dev/null | sha256sum | cut -c1-16 | grep -v '^e3b0c44298fc1c14$' || true; }
msg_field() { sed -n "s/^$2=//p" "$1" | head -1; }
# pem_for_fp FP FILES... -> the first public key file whose fingerprint (first 16 hex of the sha256 of its DER) is FP
pem_for_fp() {
  local fp="$1" k; shift
  for k in "$@"; do
    if [ "$(fp_of_pem "$k")" = "$fp" ]; then echo "$k"; return 0; fi
  done
  return 1
}
# sig_verifies MESSAGE_FILE SIGNATURE PEM: SIGNATURE is the key service's text, vault:v<N>:<base64 of a DER ECDSA signature>
sig_verifies() {
  [[ "$2" =~ ^vault:v[0-9]+:[A-Za-z0-9+/=]+$ ]] || return 1
  printf '%s' "${2#vault:v*:}" | base64 -d >"$WORK/sig.der" 2>/dev/null || return 1
  openssl dgst -sha256 -verify "$3" -signature "$WORK/sig.der" "$1" >/dev/null 2>&1
}
# sig_valid_for DIR MANIFEST_FILE HASH: is there, in DIR, a signature (any version of the object) that verifies against a pinned manifest key and names this very
# manifest, this day, and the same chain origin and installation as the days before? One that verifies is enough; sets SIG_WHY to the last reason otherwise.
sig_valid_for() {
  local d="$1" mf="$2" h="$3" f day end_ns mday mh b64 sig mfp pem mor minst msat found=0
  SIG_WHY="no signature object for manifest $h in the directory"
  day=$(jq -r '.day // empty' "$mf" 2>/dev/null); end_ns=$(jq -r '.day_end_ns // empty' "$mf" 2>/dev/null)
  for f in "$d"/manifest."$h".*.sig "$d"/manifest."$h".*.sig.v-*; do
    [ -f "$f" ] || continue
    if ! jq -e '.schema == "krateo-audit-export-sig/v1"' "$f" >/dev/null 2>&1; then SIG_WHY="${f##*/} is not a signature object of this export"; continue; fi
    IFS=$'\t' read -r mday mh b64 sig < <(jq -r '[.day, .manifest_sha256, .message_b64, .signature] | map(tostring) | @tsv' "$f")
    if ! printf '%s' "$b64" | base64 -d >"$WORK/m.txt" 2>/dev/null || [ "$(sed -n 1p "$WORK/m.txt")" != krateo-audit-manifest/v1 ]; then SIG_WHY="${f##*/}: the signed message is not a manifest message"; continue; fi
    mfp=$(msg_field "$WORK/m.txt" key_fp); mor=$(msg_field "$WORK/m.txt" chain_origin); minst=$(msg_field "$WORK/m.txt" installation); msat=$(msg_field "$WORK/m.txt" signed_at_ns)
    if [ "$(msg_field "$WORK/m.txt" day)" != "$day" ] || [ "$(msg_field "$WORK/m.txt" manifest_sha256)" != "$h" ] || [ "$mday" != "$day" ] || [ "$mh" != "$h" ]; then SIG_WHY="${f##*/}: the signed message names another day or another manifest"; continue; fi
    if ! pem=$(pem_for_fp "$mfp" "${MPUBKEYS[@]}"); then SIG_WHY="${f##*/}: no pinned manifest key has the fingerprint $mfp (a key that was not pinned, or not this installation's)"; continue; fi
    if ! sig_verifies "$WORK/m.txt" "$sig" "$pem"; then SIG_WHY="${f##*/}: the signature does not verify against the pinned key"; continue; fi
    if ! [[ "$msat" =~ ^[0-9]+$ && "$end_ns" =~ ^[0-9]+$ ]] || [ "$msat" -lt "$end_ns" ]; then SIG_WHY="${f##*/}: signed before the day ended"; continue; fi
    if ! [[ "$mor" =~ $HEX64 ]]; then SIG_WHY="${f##*/}: no chain origin in the signed message"; continue; fi
    if [ -n "$CHAIN_ORIGIN" ] && [ "$mor" != "$CHAIN_ORIGIN" ]; then SIG_WHY="${f##*/}: signed for another chain (origin $mor, not the one given)"; continue; fi
    if [ -n "$SIG_ORIGIN" ] && [ "$mor" != "$SIG_ORIGIN" ]; then SIG_WHY="${f##*/}: signed for another chain than the days before (origin $mor)"; continue; fi
    if [ -n "$INSTALLATION" ] && [ "$minst" != "$INSTALLATION" ]; then SIG_WHY="${f##*/}: signed for installation '$minst', not '$INSTALLATION'"; continue; fi
    if [ -n "$SIG_ORIGIN" ] && [ "$minst" != "$SIG_INSTALL" ]; then SIG_WHY="${f##*/}: signed for installation '$minst', the days before say '$SIG_INSTALL'"; continue; fi
    SIG_ORIGIN=$mor; SIG_INSTALL=$minst; found=1
    echo "info $day: ${f##*/} verifies against the pinned manifest key (signed at ns $msat, chain origin ${mor:0:16}..., installation ${minst})"
    break
  done
  [ "$found" = 1 ]
}
# counts_ok DIR MANIFEST_FILE HASH: the version of the manifest that counts: the recorded one, and/or the one a pinned key signed
counts_ok() {
  if [ -n "$EXPECT_SHA$RECORDED" ]; then recorded_ok "$3" || return 1; fi
  if [ "${#MPUBKEYS[@]}" -gt 0 ]; then sig_valid_for "$1" "$2" "$3" || return 1; fi
  return 0
}

# the forms of the seals, carried from one day to the next: SEEN2 = a seal of the second form came before; the number and the form of the last seal read
SEEN2=0 CARRY_SEQ="" CARRY_FORM=""
PREV_COVERS="" PREV_DAY="" PREV_START="" PREV_OUT="" PREV_MANIFEST_SHA="" FIRST_GIVEN="" FIRST_GIVEN_FIRSTDAY=""

# verify_day DIR: with a recorded hash, builds a view of the directory made of the versions that count, and checks that; the rest is reported.
verify_day() {
  local d="$1"
  if [ -z "$EXPECT_SHA" ] && [ -z "$RECORDED" ] && [ "${#MPUBKEYS[@]}" = 0 ]; then verify_day_dir "$d"; return; fi
  [ -z "$EXPECT_SHA$RECORDED" ] || ORIGIN_DB=1
  [ "${#MPUBKEYS[@]}" = 0 ] || ORIGIN_SIG=1
  local view cand h chosen="" f name want found hh n
  view=$(mktemp -d "$WORK/view.XXXXXX")
  for cand in "$d"/manifest.json "$d"/manifest.json.v-*; do
    [ -f "$cand" ] || continue
    h=$(sha_file "$cand")
    if counts_ok "$d" "$cand" "$h"; then chosen=$cand; break; fi
  done
  if [ -z "$chosen" ]; then
    if [ "${#MPUBKEYS[@]}" -gt 0 ]; then bad signature "$d" "no version of manifest.json is signed by a pinned manifest key and, where a hash was given, recorded: this is not the record of this check ($SIG_WHY)"
    else bad manifest "$d" "no version of manifest.json has a sha256 the database recorded: this is not the record of this check"; fi
    return
  fi
  ln -s "$(cd "$(dirname "$chosen")" && pwd)/$(basename "$chosen")" "$view/manifest.json"
  echo "info $d: the record of this check is ${chosen##*/} ($h)$([ "$ORIGIN_DB" = 1 ] && echo ', the version of the manifest the database recorded')$([ "$ORIGIN_SIG" = 1 ] && echo ', signed by a pinned key'); any other version is an incident"
  local day_in_manifest
  day_in_manifest=$(jq -r '.day // empty' "$chosen" 2>/dev/null || true)
  if [ -n "$RECORDED" ] && ! grep -Fxq "$day_in_manifest $h" "$RECORDED"; then
    bad manifest "$d" "the recorded hash $h is not recorded for day $day_in_manifest"
  fi
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    want=$(jq -r --arg n "$name" '.files[] | select(.name == $n) | .sha256' "$chosen")
    found=""
    for f in "$d/$name" "$d/$name".v-*; do
      [ -f "$f" ] || continue
      hh=$(sha_file "$f")
      if [ "$hh" = "$want" ]; then found=$f; break; fi
    done
    [ -z "$found" ] || ln -s "$(cd "$(dirname "$found")" && pwd)/$(basename "$found")" "$view/$name"
  done < <(jq -r '.files[]?.name' "$chosen")
  for f in "$d"/lock-*.json "$d"/manifest.*.sig "$d"/manifest.*.sig.v-*; do [ -f "$f" ] && ln -s "$(cd "$d" && pwd)/${f##*/}" "$view/${f##*/}"; done
  # every other version is an incident
  n=0
  for f in "$d"/manifest.json "$d"/manifest.json.v-*; do
    [ -f "$f" ] || continue
    [ "$f" = "$chosen" ] || [ "$(sha_file "$f")" = "$h" ] || { bad version_differs "$d" "${f##*/} is a version of manifest.json that is not the recorded one"; n=$((n + 1)); }
  done
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    want=$(jq -r --arg n "$name" '.files[] | select(.name == $n) | .sha256' "$chosen")
    for f in "$d/$name" "$d/$name".v-*; do
      [ -f "$f" ] || continue
      [ "$(sha_file "$f")" = "$want" ] || bad version_differs "$d" "${f##*/} is a version of $name that is not the one the manifest names"
    done
  done < <(jq -r '.files[]?.name' "$chosen")
  verify_day_dir "$view" "$d"
}
# recorded_ok HASH: is this a hash the database recorded (for --manifest-sha256 the one given, for --recorded any line)
recorded_ok() {
  if [ -n "$EXPECT_SHA" ]; then [ "$1" = "$EXPECT_SHA" ]; else grep -Eq "^[0-9]{4}-[0-9]{2}-[0-9]{2} $1\$" "$RECORDED"; fi
}

verify_day_dir() {
  local d="$1" m="$1/manifest.json" label="${2:-$1}"
  if [ ! -f "$m" ]; then
    bad manifest "$label" "manifest.json is missing: the day is incomplete (or the directory is the wrong one)"
    return
  fi
  if ! jq -e . "$m" >/dev/null 2>&1; then
    bad manifest "$label" "manifest.json is not valid JSON"
    return
  fi
  local schema day kind first_day seal_count first_seq last_seq chain_in chain_out row_count start_ns end_ns covers ev_min ev_max prev_day_day prev_day_out prev_day_sha prev_day_cov
  IFS=$'\t' read -r schema day kind first_day seal_count first_seq last_seq chain_in chain_out row_count start_ns end_ns covers ev_min ev_max prev_day_day prev_day_out prev_day_sha prev_day_cov < <(
    jq -r '[.schema, .day, .kind, (.first_day // false), .seal_count, (.first_seal_seq // "null"), (.last_seal_seq // "null"),
            .chain_in, .chain_out, .row_count, .day_start_ns, .day_end_ns, (.covers_until_ns // "absent"), (.event_time_min_ns // "null"), (.event_time_max_ns // "null"),
            (.previous_day.day // "none"), (.previous_day.chain_out // "none"), (.previous_day.manifest_sha256 // "none"), (.previous_day.covers_until_ns // "absent")] | map(tostring) | @tsv' "$m") || true
  label="$day"
  if [ "$schema" != "krateo-audit-export/v1" ]; then bad manifest "$label" "unknown schema '$schema'"; return; fi
  [[ "$day" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { bad manifest "$d" "day '$day' is not YYYY-MM-DD"; return; }
  case "$kind" in windows | no_window) ;; *) bad manifest "$label" "kind '$kind' is not windows or no_window"; return ;; esac
  [[ "$chain_in" =~ $HEX64 ]] || bad manifest "$label" "chain_in is not a sha256"
  [[ "$chain_out" =~ $HEX64 ]] || bad manifest "$label" "chain_out is not a sha256"
  [[ "$start_ns" =~ ^[0-9]+$ && "$end_ns" =~ ^[0-9]+$ ]] || { bad manifest "$label" "day_start_ns or day_end_ns is not a number"; return; }
  if [ $((end_ns - start_ns)) -ne "$NS_DAY" ]; then bad manifest "$label" "the day is not 24 hours long"; fi
  # the day name against its start (GNU date, else BSD date; skipped when neither works)
  local want
  want=$(date -u -d "${day} 00:00:00 UTC" +%s 2>/dev/null || date -u -j -f '%Y-%m-%d %H:%M:%S' "${day} 00:00:00" +%s 2>/dev/null || true)
  if [ -n "$want" ] && [ "${want}000000000" != "$start_ns" ]; then bad manifest "$label" "day_start_ns does not belong to day $day"; fi
  if ! [[ "$covers" =~ ^[0-9]+$ ]]; then bad manifest "$label" "covers_until_ns is missing or not a number"; covers=$end_ns
  elif [ "$covers" -lt "$end_ns" ] || [ $((covers % NS_DAY)) -ne 0 ]; then bad manifest "$label" "covers_until_ns is not a UTC midnight at or after the day's end"; fi
  if [ "$row_count" = 0 ]; then
    { [ "$ev_min" = null ] && [ "$ev_max" = null ]; } || bad manifest "$label" "a day without rows has event times"
  else
    if ! [[ "$ev_min" =~ ^-?[0-9]+$ && "$ev_max" =~ ^-?[0-9]+$ ]]; then bad manifest "$label" "a day with rows has no event_time_min_ns/event_time_max_ns"
    elif [ "$ev_min" -gt "$ev_max" ]; then bad manifest "$label" "event_time_min_ns is after event_time_max_ns"; fi
  fi
  local expect_dir="${d%/}"; expect_dir="${expect_dir##*/}"
  DAYS=$((DAYS + 1))
  if [ -z "$FIRST_GIVEN" ]; then FIRST_GIVEN=$day; FIRST_GIVEN_FIRSTDAY=$first_day; fi

  # 1. files: listed ones exist with their size and sha256; nothing unlisted
  declare -A listed=()
  local name bytes sha
  while IFS=$'\t' read -r name bytes sha; do
    [ -n "$name" ] || continue
    if ! [[ "$name" =~ ^(seals\.jsonl|checkpoints\.jsonl|rows-[0-9]{4}\.jsonl\.(gz|zst))$ ]]; then bad file "$label" "listed name '$name' is not an object of the export"; continue; fi
    listed[$name]=1
    if [ ! -f "$d/$name" ]; then bad file "$label" "$name is listed in the manifest and is missing"; continue; fi
    local got_bytes got_sha
    got_bytes=$(size_of "$d/$name"); got_sha=$(sha_file "$d/$name")
    [ "$got_bytes" = "$bytes" ] || bad file "$label" "$name has $got_bytes bytes, the manifest says $bytes"
    [ "$got_sha" = "$sha" ] || bad file "$label" "$name has sha256 $got_sha, the manifest says $sha"
  done < <(jq -r '.files[]? | [.name, .bytes, .sha256] | map(tostring) | @tsv' "$m")
  local f
  local locks=() base
  for f in "$d"/*; do
    [ -e "$f" ] || continue
    f="${f##*/}"
    [ "$f" = manifest.json ] && continue
    if [[ "$f" =~ ^lock-[0-9]{8}T[0-9]{6}Z\.json$ ]]; then locks+=("$f"); continue; fi
    # a signature object (and another version of one): it names its manifest by sha256, and is checked against the pinned key when one is given
    if [[ "$f" =~ ^manifest\.[0-9a-f]{64}\.[0-9a-f]{16}\.sig(\.v-[A-Za-z0-9._~-]+)?$ ]]; then continue; fi
    if [[ "$f" =~ ^(.+)\.v-[A-Za-z0-9._~-]+$ ]]; then
      # another VERSION of a file: it must be the same bytes as the file it is a version of
      base="${BASH_REMATCH[1]}"
      if [ -f "$d/$base" ] && { [ "$base" = manifest.json ] || [ -n "${listed[$base]:-}" ]; }; then
        [ "$(sha_file "$d/$f")" = "$(sha_file "$d/$base")" ] || bad version_differs "$label" "$f is another version of $base with different content"
        continue
      fi
    fi
    [ -n "${listed[$f]:-}" ] || bad file "$label" "$f is in the directory and not in the manifest"
  done
  check_locks "$d" "$label" "$covers" "${locks[@]}"

  if [ "$kind" = no_window ]; then
    [ "$seal_count" = 0 ] || bad count "$label" "a no_window day has seal_count $seal_count"
    [ "$row_count" = 0 ] || bad count "$label" "a no_window day has row_count $row_count"
    [ "$chain_in" = "$chain_out" ] || bad chain_link "$label" "a no_window day must have chain_in equal to chain_out"
    [ "${#listed[@]}" = 0 ] || bad file "$label" "a no_window day lists files"
    chain_across "$d" "$day" "$start_ns" "$chain_in" "$chain_out" "$prev_day_day" "$prev_day_out" "$prev_day_sha" "$prev_day_cov" "$covers"
    return
  fi

  # 2. seals: contiguous, hashed, chained
  if [ -z "${listed[seals.jsonl]:-}" ] || [ ! -f "$d/seals.jsonl" ]; then
    bad seal "$label" "seals.jsonl is missing"
    chain_across "$d" "$day" "$start_ns" "$chain_in" "$chain_out" "$prev_day_day" "$prev_day_out" "$prev_day_sha" "$prev_day_cov" "$covers"
    return
  fi
  declare -A s_rows=() s_seg=() s_prv=() s_sh=()
  SEAL1_HASH=""
  local n=0 sum_rows=0 prev_seq="" prev_end="" prev_hash="" seq ws we rc seg prv sh_ fo nw pd ed want
  while IFS=$'\t' read -r seq ws we rc seg prv sh_ fo nw pd ed; do
    n=$((n + 1))
    if ! [[ "$seq" =~ ^[0-9]+$ && "$ws" =~ ^-?[0-9]+$ && "$we" =~ ^[0-9]+$ && "$rc" =~ ^[0-9]+$ && "$seg" =~ $HEX64 && "$prv" =~ $HEX64 && "$sh_" =~ $HEX64 && "$fo" =~ ^[12]$ && "$nw" =~ ^-?[0-9]+$ && "$pd" =~ ^[0-9]+$ && ( "$ed" = none || "$ed" =~ $HEX64 ) ]]; then
      bad seal "$label" "seals.jsonl line $n is not well formed"
      continue
    fi
    s_rows[$seq]=$rc; s_seg[$seq]=$seg; s_prv[$seq]=$prv; s_sh[$seq]=$sh_
    if [ "$seq" = 1 ]; then SEAL1_HASH=$sh_; fi
    sum_rows=$((sum_rows + rc))
    # each form of a seal has its own definition of the hash; these files hold the second form's digest of earlier figures, not the figures, so it is hashed as given
    if [ "$fo" = 2 ]; then
      want=$ed; [ "$ed" != none ] || want=""
      if [ "$(sha_text "krateo-audit-seal/2|$seq|$ws|$we|$rc|$nw|$pd|$seg|$prv|$want")" != "$sh_" ]; then bad seal "$label" "seal $seq: seal_hash is not the hash of its fields (second form)"; fi
      if [ "$ed" != none ] && { [ "$SEEN2" = 1 ] || [ "$seq" = 1 ]; }; then bad seal "$label" "seal $seq: a digest of earlier seals in a seal that is not the first of the second form, or has none before it"; fi
      # only when the seal just before it was read and is of the first form is this certainly the first one of the second form
      if [ "$ed" = none ] && [ "$SEEN2" = 0 ] && [ "$CARRY_FORM" = 1 ] && [ "$CARRY_SEQ" = $((seq - 1)) ]; then bad seal "$label" "seal $seq: the first seal of the second form, without a digest of the seals before it"; fi
      SEEN2=1
    else
      if [ "$SEEN2" = 1 ]; then bad seal "$label" "seal $seq: a seal of the first form after one of the second"; fi
      if [ "$(sha_text "$seg$prv")" != "$sh_" ]; then bad seal "$label" "seal $seq: seal_hash is not sha256(segment_hash || prev_seal_hash)"; fi
    fi
    if [ "$n" = 1 ]; then
      first_seq_seen=$seq
      [ "$prv" = "$chain_in" ] || bad chain_link "$label" "seal $seq: prev_seal_hash is not the manifest's chain_in"
      if [ "$seq" = 1 ] && [ "$prv" != "$GENESIS" ]; then bad seal "$label" "seal 1: prev_seal_hash is not the genesis hash"; fi
    else
      [ "$seq" = $((prev_seq + 1)) ] || bad seal "$label" "seal $seq follows seal $prev_seq: a seal is missing or out of order"
      [ "$prv" = "$prev_hash" ] || bad seal "$label" "seal $seq: prev_seal_hash is not the seal_hash of seal $prev_seq"
      [ "$ws" = "$prev_end" ] || bad seal "$label" "seal $seq: its window does not start where seal $prev_seq ended"
    fi
    if [ "$we" -lt "$ws" ]; then bad seal "$label" "seal $seq: the window ends before it starts"; fi
    if [ "$seq" != 1 ] && { [ "$ws" -lt "$start_ns" ] || [ "$ws" -ge "$end_ns" ]; }; then bad seal "$label" "seal $seq: window_start is outside the day"; fi
    prev_seq=$seq; prev_end=$we; prev_hash=$sh_
    CARRY_SEQ=$seq; CARRY_FORM=$fo
  done < <(jq -r '[.seal_seq, .window_start_ns, .window_end_ns, .row_count, .segment_hash, .prev_seal_hash, .seal_hash, (.form // 1), (.newest_ns // 0), (.period_days // 0), (if (.earlier_digest // "") == "" then "none" else .earlier_digest end)] | map(tostring) | @tsv' "$d/seals.jsonl" 2>/dev/null)
  [ "$n" = "$seal_count" ] || bad count "$label" "seals.jsonl has $n seals, the manifest says $seal_count"
  [ "$n" -gt 0 ] || bad seal "$label" "a windows day with no seal"
  [ "${first_seq_seen:-}" = "$first_seq" ] || bad manifest "$label" "first_seal_seq $first_seq is not the first seal's number"
  [ "$prev_seq" = "$last_seq" ] || bad manifest "$label" "last_seal_seq $last_seq is not the last seal's number"
  [ "$prev_hash" = "$chain_out" ] || bad chain_link "$label" "the last seal's seal_hash is not the manifest's chain_out"
  [ "$sum_rows" = "$row_count" ] || bad count "$label" "the seals hold $sum_rows rows, the manifest says $row_count"
  unset first_seq_seen
  [ "${prev_seq:-0}" -le "$LAST_SEQ_ALL" ] || LAST_SEQ_ALL=$prev_seq
  # the chain origin a signature names is the seal_hash of seal 1: on the day that holds seal 1 the two must agree
  if [ -n "$SEAL1_HASH" ] && [ -n "$SIG_ORIGIN" ] && [ "$SEAL1_HASH" != "$SIG_ORIGIN" ]; then bad signature "$label" "the signed chain origin is not the seal_hash of seal 1 in seals.jsonl"; fi
  if [ -n "${listed[checkpoints.jsonl]:-}" ] && [ -f "$d/checkpoints.jsonl" ]; then check_heads "$d" "$label"; fi
  local want_cov=$(((${prev_end:-0} + NS_DAY - 1) / NS_DAY * NS_DAY))
  [ "$want_cov" -ge "$end_ns" ] || want_cov=$end_ns
  [ "$covers" = "$want_cov" ] || bad manifest "$label" "covers_until_ns $covers is not the end of the UTC day holding the last window ($want_cov)"
  if [ "$first_seq" = 1 ] && [ "$first_day" != true ]; then bad manifest "$label" "it starts at seal 1 and does not say first_day"; fi
  if [ "$first_seq" != 1 ] && [ "$first_day" = true ]; then bad manifest "$label" "it says first_day and does not start at seal 1"; fi

  # 3. rows: per seal sorted, counted and hashed to segment_hash; per sampled row sha256(preimage) = row_hash
  declare -A s_seen=()
  local part cur="" cnt=0 last_rh="" rows_seen=0 segfile="$WORK/seg" q rh
  : >"$segfile"
  finish_seal() {
    [ -n "$cur" ] || return 0
    local want_rows="${s_rows[$cur]:-}"
    if [ -z "$want_rows" ]; then bad row "$label" "rows of seal $cur, which seals.jsonl does not list"; else
      [ "$cnt" = "$want_rows" ] || bad count "$label" "seal $cur: $cnt rows in the files, the seal says $want_rows"
      [ "$(sha_file "$segfile")" = "${s_seg[$cur]}" ] || bad segment "$label" "seal $cur: sha256 of its row_hashes is not its segment_hash"
    fi
    s_seen[$cur]=1
    : >"$segfile"; cnt=0; last_rh=""; cur=""
  }
  local parts_list
  parts_list=$(jq -r '.files[]? | select(.name | startswith("rows-")) | .name' "$m")
  for part in $parts_list; do
    [ -f "$d/$part" ] || continue
    while IFS=$'\t' read -r q rh; do
      if [ "$q" != "$cur" ]; then
        finish_seal
        if [ -n "${s_seen[$q]:-}" ]; then bad row "$label" "seal $q has rows in two places"; fi
        cur=$q
      fi
      if ! [[ "$rh" =~ $HEX64 ]]; then bad row "$label" "seal $q: a row_hash is not a sha256"; fi
      if [ -n "$last_rh" ] && [[ "$rh" < "$last_rh" ]]; then bad row "$label" "seal $q: rows are not sorted by row_hash"; fi
      last_rh=$rh
      printf '%s' "$rh" >>"$segfile"
      cnt=$((cnt + 1)); rows_seen=$((rows_seen + 1))
    done < <(decompress "$part" "$d/$part" | jq -r '[.seal_seq, .row_hash] | map(tostring) | @tsv')
  done
  finish_seal
  # seals with no rows at all: their segment hash is the hash of nothing
  for q in "${!s_rows[@]}"; do
    [ -z "${s_seen[$q]:-}" ] || continue
    [ "${s_rows[$q]}" = 0 ] || bad count "$label" "seal $q: no rows in the files, the seal says ${s_rows[$q]}"
    [ "${s_seg[$q]}" = "$EMPTY_SHA" ] || bad segment "$label" "seal $q: it has no rows but its segment_hash is not the hash of nothing"
  done
  [ "$rows_seen" = "$row_count" ] || bad count "$label" "the files hold $rows_seen rows, the manifest says $row_count"
  TOTAL_ROWS=$((TOTAL_ROWS + rows_seen))

  if [ "$SAMPLE" != 0 ]; then
    local i=0 line want_h got_h
    for part in $parts_list; do
      [ -f "$d/$part" ] || continue
      while IFS= read -r line; do
        i=$((i + 1))
        [ $(((i - 1) % SAMPLE)) = 0 ] || continue
        want_h=$(jq -r '.row_hash' <<<"$line")
        if [ "$(jq -r 'has("preimage")' <<<"$line")" = true ]; then
          got_h=$(jq -j '.preimage' <<<"$line" | sha256sum); got_h=${got_h%% *}
        else
          got_h=$(jq -r '.preimage_b64' <<<"$line" | base64 -d | sha256sum); got_h=${got_h%% *}
        fi
        [ "$got_h" = "$want_h" ] || bad row "$label" "row $i (seal $(jq -r '.seal_seq' <<<"$line")): sha256 of its pre-image is not its row_hash ($want_h)"
      done < <(decompress "$part" "$d/$part")
    done
  fi
  chain_across "$d" "$day" "$start_ns" "$chain_in" "$chain_out" "$prev_day_day" "$prev_day_out" "$prev_day_sha" "$prev_day_cov" "$covers"
}

# check_heads DIR LABEL: the signed heads of checkpoints.jsonl, against the pinned head keys and the seals of this day (s_sh, s_seg, s_prv and s_rows of the caller)
check_heads() {
  local d="$1" label="$2" n=0 ok=0 seq b64 sig mseq mfp pem
  if [ "${#HPUBKEYS[@]}" = 0 ]; then
    n=$(wc -l <"$d/checkpoints.jsonl" | tr -d '[:space:]')
    echo "info $label: checkpoints.jsonl lists $n signed head(s), not checked (no --head-pubkey given)"
    return
  fi
  while IFS=$'\t' read -r seq _ _ b64 sig; do
    n=$((n + 1))
    if ! printf '%s' "$b64" | base64 -d >"$WORK/h.txt" 2>/dev/null || [ "$(sed -n 1p "$WORK/h.txt")" != krateo-audit-head/v1 ]; then bad signature "$label" "head $n of checkpoints.jsonl is not a signed head message"; continue; fi
    mseq=$(msg_field "$WORK/h.txt" seq); mfp=$(msg_field "$WORK/h.txt" key_fp)
    if [ "$mseq" != "$seq" ]; then bad signature "$label" "head $n: the seal_seq of the line is not the seq of its message"; continue; fi
    if ! pem=$(pem_for_fp "$mfp" "${HPUBKEYS[@]}"); then bad signature "$label" "head of seal $seq: no pinned head key has the fingerprint $mfp"; continue; fi
    if ! sig_verifies "$WORK/h.txt" "$sig" "$pem"; then bad signature "$label" "head of seal $seq: the signature does not verify against the pinned head key"; continue; fi
    if [ "$(msg_field "$WORK/h.txt" seal_hash)" != "${s_sh[$seq]:-none}" ] || [ "$(msg_field "$WORK/h.txt" segment_hash)" != "${s_seg[$seq]:-none}" ] \
      || [ "$(msg_field "$WORK/h.txt" prev_seal_hash)" != "${s_prv[$seq]:-none}" ] || [ "$(msg_field "$WORK/h.txt" row_count)" != "${s_rows[$seq]:-none}" ]; then
      bad signature "$label" "head of seal $seq: it is signed, and the seal it names is not the seal of seals.jsonl"
      continue
    fi
    ok=$((ok + 1))
    [ "$seq" -le "$HEAD_MAX_SEQ" ] || HEAD_MAX_SEQ=$seq
  done < <(jq -r '[.seal_seq, .kind, .key_id, .message_b64, .signature] | map(tostring) | @tsv' "$d/checkpoints.jsonl")
  echo "info $label: $ok of $n signed head(s) verified against the pinned head key(s) and the seals of the day"
}

# check_locks DIR LABEL COVERS FILES...: the lock records of a day. They document what was asked and when; the store's own answer
# (get-object-retention with the reader's key) stays the authority. The manifest holds no time (so a rerun is byte-identical), so when the
# day was WRITTEN is the store's LastModified of its objects, not something in these files.
check_locks() {
  local d="$1" label="$2" cov="$3" f n=0 first_at="" last_until="" msha
  shift 3
  msha=$(sha_file "$d/manifest.json")
  for f in "$@"; do
    if ! jq -e '.schema == "krateo-audit-export-lock/v1"' "$d/$f" >/dev/null 2>&1; then bad lock "$label" "$f is not a lock record of this export"; continue; fi
    local rday mode until_ns rcov rdays at ms
    IFS=$'\t' read -r rday mode until_ns rcov rdays at ms < <(jq -r '[.day, .mode, .retain_until_ns, .covers_until_ns, .retention_days, .applied_at, .manifest_sha256] | map(tostring) | @tsv' "$d/$f")
    [ "$rday" = "$label" ] || bad lock "$label" "$f is for day $rday"
    [[ "$rdays" =~ ^[0-9]+$ ]] || bad lock "$label" "$f: retention_days is not a number"
    case "$mode" in COMPLIANCE | GOVERNANCE) ;; *) bad lock "$label" "$f: mode '$mode' is neither COMPLIANCE nor GOVERNANCE" ;; esac
    [ "$ms" = "$msha" ] || bad lock "$label" "$f: manifest_sha256 is not the sha256 of this day's manifest.json"
    if ! [[ "$until_ns" =~ ^[0-9]+$ && "$rcov" =~ ^[0-9]+$ ]]; then bad lock "$label" "$f: retain_until_ns or covers_until_ns is not a number"; continue; fi
    [ "$rcov" = "$cov" ] || bad lock "$label" "$f: covers_until_ns is not the manifest's"
    if [ "$until_ns" -le "$cov" ]; then bad lock "$label" "$f: the retain-until is not after the covered instant"
    elif [ -n "$RETENTION" ] && [ "$until_ns" -lt $((cov + (RETENTION - 1) * NS_DAY)) ]; then bad lock "$label" "$f: the retention is shorter than the configured $RETENTION days"; fi
    if [ -n "$RETENTION" ] && [ "$until_ns" -gt $((cov + (RETENTION + 2) * NS_DAY)) ]; then bad lock "$label" "$f: the retention is longer than the configured $RETENTION days"; fi
    n=$((n + 1))
    if [ -z "$first_at" ] || [[ "$at" < "$first_at" ]]; then first_at=$at; fi
    if [ -z "$last_until" ] || [ "$until_ns" -gt "$last_until" ]; then last_until=$until_ns; fi
  done
  if [ "$n" = 0 ]; then echo "info $label: no lock record: never locked by this export"
  else echo "info $label: locked since $first_at, retained until ns $last_until ($n record(s)); written-at is the store's LastModified, not in the files"; fi
}

# chain_across DIR DAY START_NS CHAIN_IN CHAIN_OUT PREV_DAY PREV_OUT PREV_MANIFEST_SHA: the link to the directory checked before
chain_across() {
  local d="$1" day="$2" start="$3" cin="$4" cout="$5" pday="$6" pout="$7" psha="$8" pcov="${9:-absent}" mycov="${10:-0}"
  if [ -n "$PREV_DAY" ]; then
    local gap
    if [[ "$start" =~ ^[0-9]+$ && "$PREV_START" =~ ^[0-9]+$ ]]; then
      gap=$(((start - PREV_START) / NS_DAY - 1))
      if [ "$gap" -gt 0 ]; then bad missing_day "$day" "$gap day(s) between $PREV_DAY and $day are not here"; fi
      if [ "$gap" -lt 0 ]; then bad missing_day "$day" "$day does not come after $PREV_DAY"; fi
    fi
    [ "$cin" = "$PREV_OUT" ] || bad chain_link "$day" "chain_in is not the chain_out of $PREV_DAY"
    if [ "$pday" != none ]; then
      [ "$pday" = "$PREV_DAY" ] || bad chain_link "$day" "the manifest names $pday as the day before, the directory before it is $PREV_DAY"
      [ "$pout" = "$PREV_OUT" ] || bad chain_link "$day" "previous_day.chain_out is not the chain_out of $PREV_DAY"
      if [ "$pcov" != absent ] && [ "$pcov" != "$PREV_COVERS" ]; then bad chain_link "$day" "previous_day.covers_until_ns is not the covers_until_ns of $PREV_DAY"; fi
      [ "$psha" = "$PREV_MANIFEST_SHA" ] || bad chain_link "$day" "previous_day.manifest_sha256 is not the sha256 of $PREV_DAY's manifest.json"
    fi
  elif [ "$pday" != none ]; then
    if [ -n "$RETENTION" ]; then
      # the retention of the day before ran from ITS covers_until (the manifest names it), not from this day's start
      local basis=$start
      [[ "$pcov" =~ ^[0-9]+$ ]] && basis=$pcov
      if [ "$basis" -ge 0 ] && [ $((basis / 1000000000 + RETENTION * 86400)) -le "$NOW" ]; then
        echo "expired $pday: older than $RETENTION days, removed by policy, not missing; chain verified from $day"
      else
        bad missing_day "$pday" "the day before $day is not here and its retention of $RETENTION days has not passed"
      fi
    else
      echo "note $day: the day before ($pday, chain_out $pout) was not given, so the link to it is not checked"
    fi
  fi
  PREV_DAY=$day; PREV_START=$start; PREV_OUT=$cout; PREV_COVERS=$mycov
  PREV_MANIFEST_SHA=$(sha_file "$d/manifest.json")
}

for dir in "$@"; do
  if [ ! -d "$dir" ]; then bad file "$dir" "not a directory"; continue; fi
  verify_day "$dir"
done

if [ "$PROBLEMS" = 0 ]; then
  if [ "$SEEN2" = 1 ]; then
    echo "info: seals of the second form also name the time of their newest row and a number of days; both are covered by the seal's hash and are not compared with the rows here"
  fi
  if [ "${#HPUBKEYS[@]}" -gt 0 ] && [ "$LAST_SEQ_ALL" -gt 0 ]; then
    echo "info: the signed heads cover the seals up to number $HEAD_MAX_SEQ; the newest seal given is $LAST_SEQ_ALL (a head for the newest seals is in the file of a later day)"
  fi
  if [ -n "$FIRST_GIVEN" ]; then
    if [ "$FIRST_GIVEN_FIRSTDAY" = true ]; then echo "chain verified from genesis (day $FIRST_GIVEN)"; else echo "chain verified from $FIRST_GIVEN"; fi
  fi
  if [ "$ORIGIN_DB" = 1 ] && [ "$ORIGIN_SIG" = 1 ]; then echo "ok: $DAYS day(s), $TOTAL_ROWS rows; the manifest of each is the one the database recorded and is signed by a pinned key"
  elif [ "$ORIGIN_SIG" = 1 ]; then echo "ok: $DAYS day(s), $TOTAL_ROWS rows; the manifest of each is signed by a pinned key, with no database"
  elif [ "$ORIGIN_DB" = 1 ]; then echo "ok: $DAYS day(s), $TOTAL_ROWS rows; the manifest of each is the one the database recorded"
  else echo "ok: $DAYS day(s), $TOTAL_ROWS rows; internally consistent, origin not proven (no --manifest-sha256, --recorded or --manifest-pubkey given)"; fi
  exit 0
fi
echo "FAILED: $PROBLEMS problem(s) in $DAYS day(s)"
exit 1
