#!/usr/bin/env bash
# files/audit-verify-day.sh on good days and on tampered ones, with no store and no database (tests/gen-day.py makes the days).
#
#   usage: tests/export-auditor.sh [path-to-audit-verify-day.sh]
#
# Every variant starts from the same good copy, changes ONE thing, and must be refused with the class named. A variant the script
# calls ok is a gap in the script. The script may be the rendered copy (what the cluster serves) or the file in files/.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
V="${1:-$HERE/../files/audit-verify-day.sh}"
W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT
FAILS=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS+1)); }

GOOD="$W/good"; mkdir -p "$GOOD"
python3 "$HERE/gen-day.py" "$GOOD" >/dev/null
DAYS=(2026-12-01 2026-12-02 2026-12-03 2026-12-04 2026-12-05)

OUT=$(bash "$V" "${DAYS[@]/#/$GOOD/}" 2>&1); RC=$?
if [ "$RC" = 0 ] && [[ "$(tail -1 <<<"$OUT")" == ok:* ]]; then pass "five good days, in order: $OUT"; else fail "five good days: rc=$RC $OUT"; fi
OUT=$(bash "$V" "$GOOD/2026-12-02" 2>&1); RC=$?
if [ "$RC" = 0 ] && [[ "$OUT" == *"was not given"* ]]; then pass "one day alone: ok, and says the link to the day before was not checked"; else fail "one day alone: rc=$RC $OUT"; fi
OUT=$(bash "$V" --sample 3 "$GOOD/2026-12-01" 2>&1); RC=$?
if [ "$RC" = 0 ]; then pass "--sample 3 on a good day"; else fail "--sample 3: $OUT"; fi
OUT=$(bash "$V" --sample 0 "${DAYS[@]/#/$GOOD/}" 2>&1); RC=$?
if [ "$RC" = 0 ]; then pass "--sample 0 on good days"; else fail "--sample 0: $OUT"; fi
bash "$V" >/dev/null 2>&1; RC=$?
if [ "$RC" = 2 ]; then pass "no argument: exit 2"; else fail "no argument must exit 2"; fi

# variant NAME CLASS 'shell that changes $T' [days...]: copies the good days to $T, applies the change, checks the class appears
variant() {
  local name="$1" class="$2" change="$3"; shift 3
  local days=("${@:-${DAYS[@]}}")
  local T="$W/t"; rm -rf "$T"; cp -R "$GOOD" "$T"
  ( cd "$T" && eval "$change" ) >/dev/null 2>&1 || { fail "$name: the change itself failed"; return; }
  local dirs=(); for d in "${days[@]}"; do [ -d "$T/$d" ] && dirs+=("$T/$d"); done
  local out rc; out=$(bash "$V" "${dirs[@]}" 2>&1); rc=$?
  if [ "$rc" = 1 ] && grep -q "^$class " <<<"$out"; then pass "$name: refused as $class"; else fail "$name: rc=$rc, wanted class $class; got: $(tail -3 <<<"$out" | tr '\n' ' ')"; fi
}
# the second form of a seal: a chain that changes to it at the start of a day (seal 5, Dec 2), in the middle of one (seal 6), and one that has it from seal 1
for N in 1 5 6; do
  mkdir "$W/second$N"; SECOND_FROM=$N python3 "$HERE/gen-day.py" "$W/second$N" >/dev/null
  OUT=$(bash "$V" "${DAYS[@]/#/$W/second$N/}" 2>&1); RC=$?
  if [ "$RC" = 0 ] && [[ "$(tail -1 <<<"$OUT")" == ok:* ]] && [[ "$OUT" == *"are not compared with the rows here"* ]]; then pass "second form from seal $N: ok, and says what is not compared"; else fail "second form from seal $N: rc=$RC $OUT"; fi
done
OUT=$(bash "$V" "$W/second5/2026-12-03" 2>&1); RC=$?
if [ "$RC" = 0 ]; then pass "a later day alone, second form without a digest: ok, its first seal is not the first of the form"; else fail "a later day alone, second form: rc=$RC $OUT"; fi
OUT=$(bash "$V" "$W/second5/2026-12-02" 2>&1); RC=$?
if [ "$RC" = 0 ]; then pass "the day of the change alone: ok"; else fail "the day of the change alone: rc=$RC $OUT"; fi
mkdir "$W/off"; SECOND_FROM=5 SECOND_BAD=newest_off:6 python3 "$HERE/gen-day.py" "$W/off" >/dev/null
OUT=$(bash "$V" "${DAYS[@]/#/$W/off/}" 2>&1); RC=$?
if [ "$RC" = 0 ]; then pass "CONTROL a chain made with newest_off: the expected answer"; else fail "CONTROL newest row: rc=$RC $OUT"; fi

# second_bad NAME TEXT SECOND_FROM SECOND_BAD: a whole chain with one changed seal; refused as `seal`, with TEXT
second_bad() {
  local T="$W/sb" out rc found; rm -rf "$T"; mkdir "$T"
  SECOND_FROM=$3 SECOND_BAD=$4 python3 "$HERE/gen-day.py" "$T" >/dev/null || { fail "$1: the days were not made"; return; }
  out=$(bash "$V" "${DAYS[@]/#/$T/}" 2>&1); rc=$?
  found=$(grep "^seal " <<<"$out")
  if [ "$rc" = 1 ] && grep -qF "$2" <<<"$found"; then pass "$1: refused"; else fail "$1: rc=$rc, wanted '$2'; got: $(tail -3 <<<"$out" | tr '\n' ' ')"; fi
}
second_bad "a first-form seal after the second form, same day" "seal 7: a seal of the first form after one of the second" 5 first_again:7
second_bad "a first-form seal after the second form, on a later day" "seal 8: a seal of the first form after one of the second" 5 first_again:8
second_bad "a second digest, same day" "seal 7: a digest of earlier seals" 5 digest_again:7
second_bad "a second digest, on a later day" "seal 8: a digest of earlier seals" 5 digest_again:8
second_bad "a digest in seal 1" "seal 1: a digest of earlier seals" 1 digest_again:1
second_bad "the change without a digest, same day" "seal 6: the first seal of the second form, without a digest" 6 no_digest:6
second_bad "the change without a digest, the seal before it on the day before" "seal 5: the first seal of the second form, without a digest" 5 no_digest:5

variant "a row's pre-image edited (files re-listed, so only the row check can see it)" row \
  "python3 - <<'PY'
import gzip,io,json,hashlib
d='2026-12-02'; p=d+'/rows-0001.jsonl.gz'
L=gzip.decompress(open(p,'rb').read()).decode().splitlines(keepends=True)
r=json.loads(L[0]); r['preimage']=r.get('preimage','x')+'!'; r.pop('preimage_b64',None)
L[0]=json.dumps(r,separators=(',',':'))+'\n'
b=io.BytesIO()
with gzip.GzipFile(fileobj=b,mode='wb',mtime=0) as f: f.write(''.join(L).encode())
blob=b.getvalue(); open(p,'wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='rows-0001.jsonl.gz': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "a part file changed without the manifest" file \
  "python3 -c \"
import gzip,io
p='2026-12-02/rows-0001.jsonl.gz'
d=gzip.decompress(open(p,'rb').read()).replace(b'row',b'rox',1) if b'row' in gzip.decompress(open(p,'rb').read()) else gzip.decompress(open(p,'rb').read())+b' '
b=io.BytesIO()
with gzip.GzipFile(fileobj=b,mode='wb',mtime=0) as f: f.write(d)
open(p,'wb').write(b.getvalue())\""
variant "a row deleted from a part (re-listed)" count \
  "python3 - <<'PY'
import gzip,io,json,hashlib
d='2026-12-02'; p=d+'/rows-0001.jsonl.gz'
L=gzip.decompress(open(p,'rb').read()).decode().splitlines(keepends=True)
del L[0]
b=io.BytesIO()
with gzip.GzipFile(fileobj=b,mode='wb',mtime=0) as f: f.write(''.join(L).encode())
blob=b.getvalue(); open(p,'wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='rows-0001.jsonl.gz': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "a row's row_hash edited and its pre-image kept (re-listed)" segment \
  "python3 - <<'PY'
import gzip,io,json,hashlib
d='2026-12-02'; p=d+'/rows-0001.jsonl.gz'
L=gzip.decompress(open(p,'rb').read()).decode().splitlines(keepends=True)
r=json.loads(L[-1]); h=r['row_hash']; r['row_hash']=('f' if h[0]!='f' else 'e')+h[1:]
L[-1]=json.dumps(r,separators=(',',':'))+'\n'
b=io.BytesIO()
with gzip.GzipFile(fileobj=b,mode='wb',mtime=0) as f: f.write(''.join(L).encode())
blob=b.getvalue(); open(p,'wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='rows-0001.jsonl.gz': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "two rows swapped (re-listed)" row \
  "python3 - <<'PY'
import gzip,io,json,hashlib
d='2026-12-02'; p=d+'/rows-0001.jsonl.gz'
L=gzip.decompress(open(p,'rb').read()).decode().splitlines(keepends=True)
L[0],L[1]=L[1],L[0]
b=io.BytesIO()
with gzip.GzipFile(fileobj=b,mode='wb',mtime=0) as f: f.write(''.join(L).encode())
blob=b.getvalue(); open(p,'wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='rows-0001.jsonl.gz': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "seals.jsonl: a seal_hash edited (re-listed)" seal \
  "python3 - <<'PY'
import json,hashlib
d='2026-12-02'
L=open(d+'/seals.jsonl').read().splitlines(keepends=True)
r=json.loads(L[1]); r['seal_hash']='0'*64; L[1]=json.dumps(r,separators=(',',':'))+'\n'
blob=''.join(L).encode(); open(d+'/seals.jsonl','wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='seals.jsonl': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "seals.jsonl: a seal removed (re-listed)" seal \
  "python3 - <<'PY'
import json,hashlib
d='2026-12-02'
L=open(d+'/seals.jsonl').read().splitlines(keepends=True)
del L[1]
blob=''.join(L).encode(); open(d+'/seals.jsonl','wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='seals.jsonl': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "seals.jsonl: a segment_hash edited (re-listed)" segment \
  "python3 - <<'PY'
import json,hashlib
d='2026-12-02'
L=open(d+'/seals.jsonl').read().splitlines(keepends=True)
r=json.loads(L[0]); r['segment_hash']='1'*64; L[0]=json.dumps(r,separators=(',',':'))+'\n'
blob=''.join(L).encode(); open(d+'/seals.jsonl','wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='seals.jsonl': f['bytes']=len(blob); f['sha256']=hashlib.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY"
variant "manifest: row_count edited" count "jq '.row_count = 99' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"
variant "manifest: chain_out edited" chain_link "jq '.chain_out = (\"a\" * 64)' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"
variant "manifest: a file's sha256 edited" file "jq '.files[0].sha256 = (\"b\" * 64)' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"
variant "manifest missing (the day is incomplete)" manifest "rm 2026-12-02/manifest.json"
variant "manifest is not JSON" manifest "echo '{' > 2026-12-02/manifest.json"
variant "an unlisted file in the day" file "echo x > 2026-12-02/extra.txt"
variant "a part file removed" file "rm 2026-12-01/rows-0002.jsonl.gz"
variant "a whole day missing from the sequence" missing_day "rm -r 2026-12-03" 2026-12-01 2026-12-02 2026-12-03 2026-12-04 2026-12-05
variant "a day from another chain in its place (links do not fit)" chain_link \
  "CHAIN_SALT=other python3 $HERE/gen-day.py other >/dev/null; rm -r 2026-12-03; cp -R other/2026-12-03 2026-12-03"
variant "a no_window day that claims files" count "jq '.seal_count = 2' 2026-12-04/manifest.json > m && mv m 2026-12-04/manifest.json"
variant "manifest: previous_day.covers_until_ns is not the day before's" chain_link "jq '.previous_day.covers_until_ns = \"1\"' 2026-12-03/manifest.json > m && mv m 2026-12-03/manifest.json"
variant "first_day dropped from the first day" manifest "jq '.first_day = false' 2026-12-01/manifest.json > m && mv m 2026-12-01/manifest.json"

variant "manifest: covers_until_ns is not the end of the day holding the last window" manifest "jq '.covers_until_ns = .day_end_ns' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"
variant "manifest: event_time_min after event_time_max" manifest "jq '.event_time_min_ns = \"1999999999999999999\"' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"
variant "manifest: a day with rows and no event times" manifest "jq '.event_time_min_ns = null | .event_time_max_ns = null' 2026-12-02/manifest.json > m && mv m 2026-12-02/manifest.json"

# lock records, versions, expiry: invocations with their own options
# expect NAME WANT_RC PATTERN -- COMMAND...: the command's output must match
expect() {
  local name="$1" want="$2" pat="$3"; shift 4
  local out rc; out=$("$@" 2>&1); rc=$?
  if [ "$rc" = "$want" ] && grep -Eq "$pat" <<<"$out"; then pass "$name"; else fail "$name: rc=$rc wanted $want / $pat; got: $(tail -4 <<<"$out" | tr '\n' ' ')"; fi
}
mklock() { # DIR RETENTION_DAYS [manifest_sha override] [retain_until_ns offset in days override]
  python3 - "$1" "$2" "${3:-}" "${4:-}" <<'PY'
import hashlib, json, sys
d, n, shaov, offov = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
m = json.load(open(d + "/manifest.json"))
msha = shaov or hashlib.sha256(open(d + "/manifest.json", "rb").read()).hexdigest()
cov = int(m["covers_until_ns"])
until = cov + (int(offov) if offov else n) * 86400 * 10**9
rec = dict(schema="krateo-audit-export-lock/v1", day=m["day"], mode="GOVERNANCE", retain_until="2030-01-01T00:00:00Z", retain_until_ns=str(until),
           covers_until_ns=m["covers_until_ns"], retention_days=n, applied_at="2026-12-22T01:02:03Z", manifest_sha256=msha)
open(d + "/lock-20261222T010203Z.json", "w").write(json.dumps(rec, indent=1) + "\n")
PY
}
NOW_FAR=$(date -u -d "2032-01-01" +%s 2>/dev/null || date -u -j -f '%Y-%m-%d' 2032-01-01 +%s)
NOW_LATE=$(date -u -d "2027-12-01" +%s 2>/dev/null || date -u -j -f '%Y-%m-%d' 2027-12-01 +%s)
NOW_SOON=$(date -u -d "2026-12-03 12:00:00 UTC" +%s 2>/dev/null || date -u -j -f '%Y-%m-%d %H:%M:%S' "2026-12-03 12:00:00" +%s)
T="$W/l"; rm -rf "$T"; cp -R "$GOOD" "$T"; mklock "$T/2026-12-02" 730
expect "a good lock record is reported (locked since, retained until)" 0 "locked since 2026-12-22T01:02:03Z" -- bash "$V" --retention-days 730 --now "$NOW_FAR" "$T/2026-12-02"
expect "a day with no lock record says so (never locked)" 0 "no lock record: never locked" -- bash "$V" "$T/2026-12-03"
rm -rf "$T"; cp -R "$GOOD" "$T"; mklock "$T/2026-12-02" 730 "$(printf '%064d' 7)"
expect "a lock record for another manifest is refused" 1 "^lock " -- bash "$V" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"; mklock "$T/2026-12-02" 30
expect "a lock record shorter than the configured retention is refused" 1 "^lock " -- bash "$V" --retention-days 730 --now "$NOW_FAR" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"; mklock "$T/2026-12-02" 730 "" -3
expect "a lock record that ends before the covered instant is refused" 1 "^lock " -- bash "$V" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"; cp "$T/2026-12-02/manifest.json" "$T/2026-12-02/manifest.json.v-abc"; cp "$T/2026-12-02/seals.jsonl" "$T/2026-12-02/seals.jsonl.v-0001"
expect "identical versions of a file are accepted" 0 "^ok" -- bash "$V" "$T/2026-12-02"
echo x >> "$T/2026-12-02/seals.jsonl.v-0001"
expect "a version that differs is refused as version_differs" 1 "^version_differs " -- bash "$V" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"; mklock "$T/2026-12-02" 730
expect "a lock record LONGER than the configured retention is refused" 1 "longer than the configured" -- bash "$V" --retention-days 30 --now "$NOW_FAR" "$T/2026-12-02"
# which version counts: a squatter's consistent fake of the manifest is the newest version, the real one the older; the recorded hash decides
rm -rf "$T"; cp -R "$GOOD" "$T"
REAL_SHA=$(sha256sum <"$T/2026-12-02/manifest.json" | cut -c1-64)
cp "$T/2026-12-02/manifest.json" "$T/2026-12-02/manifest.json.v-real"
jq -c . "$T/2026-12-02/manifest.json" > "$W/fake.json"; cp "$W/fake.json" "$T/2026-12-02/manifest.json"
expect "without a recorded hash two different manifests are an incident, whichever is newer" 1 "^version_differs " -- bash "$V" "$T/2026-12-02"
expect "without a recorded hash a clean day says origin not proven" 0 "origin not proven" -- bash "$V" "$GOOD/2026-12-03"
expect "with the recorded hash the right version is used and the other is an incident" 1 "^version_differs .*manifest.json is a version" -- bash "$V" --manifest-sha256 "$REAL_SHA" "$T/2026-12-02"
expect "with the recorded hash the record of the check is named" 1 "the record of this check is manifest.json.v-real" -- bash "$V" --manifest-sha256 "$REAL_SHA" "$T/2026-12-02"
expect "a hash that is none of the versions is refused" 1 "no version of manifest.json has a sha256 the database recorded" -- bash "$V" --manifest-sha256 "$(printf '%064d' 5)" "$T/2026-12-02"
printf '2026-12-02 %s\n' "$REAL_SHA" > "$W/rec.txt"
expect "a recorded file picks the version by day and hash" 1 "the record of this check is manifest.json.v-real" -- bash "$V" --recorded "$W/rec.txt" "$T/2026-12-02"
printf '2026-12-03 %s\n' "$REAL_SHA" > "$W/rec.txt"
expect "a hash recorded for another day is refused" 1 "is not recorded for day 2026-12-02" -- bash "$V" --recorded "$W/rec.txt" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"
cp "$T/2026-12-02/seals.jsonl" "$T/2026-12-02/seals.jsonl.v-real"; echo x >> "$T/2026-12-02/seals.jsonl"
expect "a squatted file: the version the manifest names is used, the other flagged" 1 "^version_differs .*seals.jsonl is a version" -- bash "$V" --manifest-sha256 "$REAL_SHA" "$T/2026-12-02"
rm -rf "$T"; cp -R "$GOOD" "$T"
expect "with the recorded hash and nothing foreign the day is ok and proven" 0 "the manifest of each is the one the database recorded" -- bash "$V" --manifest-sha256 "$REAL_SHA" "$T/2026-12-02"
# expiry: the oldest days removed by the lifecycle are not missing; the chain is verified from the oldest day left
expect "days older than the retention are expired, not missing, and the chain starts at the oldest left" 0 "chain verified from 2026-12-03" -- \
  bash "$V" --retention-days 30 --now "$NOW_LATE" "$GOOD/2026-12-03" "$GOOD/2026-12-04" "$GOOD/2026-12-05"
expect "the day before the oldest is reported as expired" 0 "^expired 2026-12-02" -- \
  bash "$V" --retention-days 30 --now "$NOW_LATE" "$GOOD/2026-12-03" "$GOOD/2026-12-04" "$GOOD/2026-12-05"
expect "a day before the retention has passed is missing, not expired" 1 "^missing_day " -- \
  bash "$V" --retention-days 30 --now "$NOW_SOON" "$GOOD/2026-12-03" "$GOOD/2026-12-04" "$GOOD/2026-12-05"
expect "a hole after a present day is missing even when old" 1 "^missing_day " -- \
  bash "$V" --retention-days 30 --now "$NOW_LATE" "$GOOD/2026-12-03" "$GOOD/2026-12-05"
expect "without the retention the oldest day's predecessor is only noted" 0 "was not given" -- bash "$V" "$GOOD/2026-12-03"

# ---- signatures: a pinned public key and the days, no database and no recorded hash (the keys are made now and thrown away)
if command -v openssl >/dev/null 2>&1; then
  KD="$W/keys"; mkdir -p "$KD"
  genkey() { openssl ecparam -name prime256v1 -genkey -noout -out "$KD/$1.key" && openssl ec -in "$KD/$1.key" -pubout -out "$KD/$1.pem" 2>/dev/null; }
  genkey real; genkey other
  ORIGIN=$(jq -r 'select(.seal_seq == 1) | .seal_hash' "$GOOD/2026-12-01/seals.jsonl")
  # sign_dir DIR KEY [INSTALLATION [ORIGIN]]: the signature object of the manifest in DIR, as the export's signing step writes it
  sign_dir() {
    local d="$1" key="$2" inst="${3:-lab}" origin="${4:-$ORIGIN}" h day end fp
    h=$(sha256sum <"$d/manifest.json" | cut -c1-64); day=$(jq -r .day "$d/manifest.json"); end=$(jq -r .day_end_ns "$d/manifest.json")
    fp=$(openssl pkey -pubin -in "$KD/$key.pem" -outform DER | sha256sum | cut -c1-16)
    printf 'krateo-audit-manifest/v1\nalg=ecdsa-p256-sha256\nkey_id=%s.v1\nkey_fp=%s\nday=%s\nmanifest_sha256=%s\nchain_origin=%s\ninstallation=%s\nsigned_at_ns=%s\n' \
      "$key" "$fp" "$day" "$h" "$origin" "$inst" "$((end + 5000000000))" >"$W/msg.txt"
    openssl dgst -sha256 -sign "$KD/$key.key" -out "$W/sig.der" "$W/msg.txt"
    jq -n --arg day "$day" --arg h "$h" --arg kid "$key.v1" --arg m "$(base64 <"$W/msg.txt" | tr -d '\n')" --arg s "vault:v1:$(base64 <"$W/sig.der" | tr -d '\n')" \
      '{schema: "krateo-audit-export-sig/v1", day: $day, manifest_sha256: $h, key_id: $kid, message_b64: $m, signature: $s}' >"$d/manifest.$h.0123456789abcdef.sig"
  }
  SG="$W/signed"; rm -rf "$SG"; cp -R "$GOOD" "$SG"
  for d in "${DAYS[@]}"; do sign_dir "$SG/$d" real; done
  SDIRS=("${DAYS[@]/#/$SG/}")
  expect "signed days: the pinned key and the files prove the origin, with no database" 0 "signed by a pinned key, with no database" -- bash "$V" --manifest-pubkey "$KD/real.pem" --chain-origin "$ORIGIN" --installation lab "${SDIRS[@]}"
  expect "the same unsigned-days check without any key still says origin not proven" 0 "origin not proven" -- bash "$V" "${SDIRS[@]}"
  expect "the recorded hash and the signature together" 0 "recorded and is signed by a pinned key" -- bash "$V" --manifest-sha256 "$(sha256sum <"$SG/2026-12-02/manifest.json" | cut -c1-64)" --manifest-pubkey "$KD/real.pem" "$SG/2026-12-02"
  expect "a recorded hash that is not the signed manifest is refused" 1 "^manifest |^signature " -- bash "$V" --manifest-sha256 "$(printf '%064d' 3)" --manifest-pubkey "$KD/real.pem" "$SG/2026-12-02"
  T="$W/s1"; rm -rf "$T"; cp -R "$SG" "$T"; rm -f "$T"/2026-12-03/manifest.*.sig
  expect "a day without a signature is refused as signature" 1 "^signature .*no signature object" -- bash "$V" --manifest-pubkey "$KD/real.pem" "${DAYS[@]/#/$T/}"
  rm -rf "$T"; cp -R "$GOOD" "$T"; for d in "${DAYS[@]}"; do sign_dir "$T/$d" other; done
  expect "days signed by a key that is not pinned are refused" 1 "no pinned manifest key has the fingerprint" -- bash "$V" --manifest-pubkey "$KD/real.pem" "${DAYS[@]/#/$T/}"
  expect "control: the same days pass with that key pinned" 0 "signed by a pinned key" -- bash "$V" --manifest-pubkey "$KD/other.pem" "${DAYS[@]/#/$T/}"
  rm -rf "$T"; cp -R "$SG" "$T"; jq -c . "$T/2026-12-04/manifest.json" >"$W/fake.json"; cp "$W/fake.json" "$T/2026-12-04/manifest.json"
  expect "a consistent false manifest has no signature of its own: refused with no recorded hash" 1 "^signature " -- bash "$V" --manifest-pubkey "$KD/real.pem" "$T/2026-12-04"
  expect "control: the false day is consistent when no key is given" 0 "origin not proven" -- bash "$V" "$T/2026-12-04"
  expect "another chain's origin is refused" 1 "signed for another chain" -- bash "$V" --manifest-pubkey "$KD/real.pem" --chain-origin "$(printf '%064d' 9)" "${SDIRS[@]}"
  expect "another installation is refused" 1 "signed for installation" -- bash "$V" --manifest-pubkey "$KD/real.pem" --installation elsewhere "${SDIRS[@]}"
  rm -rf "$T"; cp -R "$GOOD" "$T"; for d in "${DAYS[@]}"; do if [ "$d" = 2026-12-03 ]; then sign_dir "$T/$d" real lab "$(printf '%064d' 4)"; else sign_dir "$T/$d" real; fi; done
  expect "one day signed for another chain than the others is refused" 1 "another chain than the days before" -- bash "$V" --manifest-pubkey "$KD/real.pem" "${DAYS[@]/#/$T/}"
  rm -rf "$T"; cp -R "$SG" "$T"; sf=$(ls "$T"/2026-12-02/manifest.*.sig); jq '.message_b64 |= (@base64d | sub("installation=lab"; "installation=zzz") | @base64)' "$sf" >"$W/tampered.sig"; cp "$W/tampered.sig" "$sf"
  expect "a message changed under its signature is refused" 1 "^signature " -- bash "$V" --manifest-pubkey "$KD/real.pem" "$T/2026-12-02"
  # mutation control of this section: without the openssl verification the changed message passes
  SMUT="$W/smut.sh"
  # shellcheck disable=SC2016
  sed 's/openssl dgst -sha256 -verify "\$3" -signature "\$WORK\/sig.der" "\$1" >\/dev\/null 2>&1/true/' "$V" > "$SMUT"
  if cmp -s "$V" "$SMUT"; then fail "mutation: the sed did not change the script (signature check)"; else
    OUT=$(bash "$SMUT" --manifest-pubkey "$KD/real.pem" "$T/2026-12-02" 2>&1)
    if grep -q '^signature ' <<<"$OUT"; then fail "mutation: without the openssl check the changed message is still refused, so the test does not cover it"; else pass "mutation: without the openssl check the changed message passes, so the test covers it"; fi
  fi
else
  fail "openssl is needed for the signature tests"
fi

# Mutation check of this very test: a copy of the script with the segment comparison removed must let the segment variant through.
MUT="$W/mut.sh"
# shellcheck disable=SC2016
sed 's/\[ "\$(sha_file "\$segfile")" = "\${s_seg\[\$cur\]}" \] || bad segment/true || bad segment/' "$V" > "$MUT"
if cmp -s "$V" "$MUT"; then fail "mutation: the sed did not change the script"; else
  T="$W/t"; rm -rf "$T"; cp -R "$GOOD" "$T"
  ( cd "$T" && python3 - <<'PY'
import json,hashlib
d='2026-12-02'
L=open(d+'/seals.jsonl').read().splitlines(keepends=True)
r=json.loads(L[1]); r['segment_hash']='1'*64
import hashlib as h
r['seal_hash']=h.sha256((r['segment_hash']+r['prev_seal_hash']).encode()).hexdigest()
L[1]=json.dumps(r,separators=(',',':'))+'\n'
blob=''.join(L).encode(); open(d+'/seals.jsonl','wb').write(blob)
m=json.load(open(d+'/manifest.json'))
for f in m['files']:
    if f['name']=='seals.jsonl': f['bytes']=len(blob); f['sha256']=h.sha256(blob).hexdigest()
open(d+'/manifest.json','w').write(json.dumps(m,indent=1)+'\n')
PY
  )
  OUT=$(bash "$V" "$T/2026-12-02" 2>&1)
  if grep -q '^segment ' <<<"$OUT"; then pass "mutation control: the unmutated script refuses a wrong segment_hash"; else fail "mutation control: wrong segment_hash not refused"; fi
  OUT=$(bash "$MUT" "$T/2026-12-02" 2>&1)
  if grep -q '^segment ' <<<"$OUT"; then fail "mutation: without the segment check the variant is still refused, so the test does not cover it"; else pass "mutation: without the segment check the variant gets through (the test covers it)"; fi
fi

echo "$FAILS failed"
exit $((FAILS > 0))
