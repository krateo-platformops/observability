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
if [ "$RC" = 0 ] && [[ "$OUT" == ok:* ]]; then pass "five good days, in order: $OUT"; else fail "five good days: rc=$RC $OUT"; fi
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
variant "first_day dropped from the first day" manifest "jq '.first_day = false' 2026-12-01/manifest.json > m && mv m 2026-12-01/manifest.json"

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
