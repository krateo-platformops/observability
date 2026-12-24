#!/usr/bin/env bash
# Tests fetch-release-asset.sh with a stand-in for curl; nothing is downloaded.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
t=$(mktemp -d); trap 'rm -r "$t"' EXIT
mkdir "$t/bin"
# MODE: public-ok | public-403 (the API works) | all-403 | second-round | wrong-bytes
cat > "$t/bin/curl" <<'STUB'
#!/usr/bin/env bash
out=""; url=""; auth=no
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift;; -H) case "$2" in Authorization*) auth=yes;; esac; shift;;
  --connect-timeout|--max-time) shift;; http*) url=$1;; esac; shift; done
echo "$url auth=$auth" >> "$CALLS"
n=$(wc -l < "$CALLS")
case "$url" in
  https://github.com/*)
    [ "$auth" = no ] || exit 99
    case "$MODE" in public-ok) printf good > "$out";; wrong-bytes) printf bad > "$out";;
      second-round) if [ "$n" -gt 1 ]; then printf good > "$out"; else exit 22; fi;; *) exit 22;; esac;;
  */releases/tags/*) [ "$MODE" = public-403 ] || exit 22; echo '{"assets":[{"name":"a.bin","url":"https://api.github.com/x/assets/7"},{"name":"b.bin","url":"https://api.github.com/x/assets/8"}]}';;
  */assets/7) printf good > "$out";;
  *) exit 22;;
esac
STUB
chmod +x "$t/bin/curl"
sha=$(printf good | sha256sum | cut -d' ' -f1)
fail=0
run() { # name mode token want-exit want-text want-calls
  local rc=0; : > "$t/calls"; rm -f "$t/out"
  MODE=$2 GITHUB_TOKEN=$3 CALLS="$t/calls" FETCH_PAUSES="0 0 0 0 0" PATH="$t/bin:$PATH" \
    bash "$here/fetch-release-asset.sh" o/r v1 a.bin "$sha" "$t/out" > "$t/log" 2>&1 || rc=$?
  local calls; calls=$(wc -l < "$t/calls" | tr -d ' ')
  local kept=no; [ -f "$t/out" ] && kept=yes
  if [ "$rc" = "$4" ] && grep -q "$5" "$t/log" && [ "$calls" = "$6" ] && [ "$kept" = "$([ "$4" = 0 ] && echo yes || echo no)" ]; then
    echo "ok   $1"; else echo "FAIL $1 (exit $rc, $calls calls, file kept: $kept)"; cat "$t/log"; fail=1; fi
}
run "the public address answers" public-ok tok 0 "public, sha256 as pinned" 1
run "the public address refuses, the API with the token answers" public-403 tok 0 "with_token, sha256 as pinned" 3
run "refused once, then answered, no token" second-round "" 0 "public, sha256 as pinned" 2
run "wrong bytes are refused at once" wrong-bytes tok 1 "not the pinned one" 1
run "no answer at all ends red after six rounds" all-403 tok 1 "no answer with the file after 6 rounds" 12
exit "$fail"
