#!/usr/bin/env bash
# Runs inside the probe image (probe-docker.py starts it; discover.sh runs there too, against the same fake kubectl). Builds a CA, certificates of every kind and TLS servers on
# 127.0.0.1, a fake kubectl that serves hand-written Gateways and routes, runs files/probe.sh against them and asserts the lines.
# Environment from the wrapper: FILES (the chart's files/ directory), END5, END30, END400, EXPIRED_END, START, OLD_START (openssl dates, YYYYMMDDHHMMSSZ).
set -uo pipefail
T=/tmp/t; rm -rf "$T"; mkdir -p "$T/newcerts"; cd "$T"
FAILS=0
bad() { echo "FAIL: $*"; FAILS=$((FAILS + 1)); }
for tool in openssl jq timeout getent socat bash awk sed grep; do
  command -v "$tool" >/dev/null || { echo "FAIL: the image has no $tool"; exit 2; }
done

# --- certificates -------------------------------------------------------------------------------------------------
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -subj "/CN=Test CA" -days 30 \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=keyCertSign 2>/dev/null
: >index.txt; echo 01 >serial
cat >ca.cnf <<CNF
[ca]
default_ca=D
[D]
dir=$T
database=$T/index.txt
new_certs_dir=$T/newcerts
serial=$T/serial
default_md=sha256
policy=P
unique_subject=no
copy_extensions=copy
[P]
commonName=supplied
CNF
leaf() { # <file> <san> <enddate> [startdate]
  openssl req -newkey rsa:2048 -nodes -keyout "$1.key" -out "$1.csr" -subj "/CN=$2" -addext "subjectAltName=DNS:$2" 2>/dev/null
  openssl ca -batch -config ca.cnf -keyfile ca.key -cert ca.crt -in "$1.csr" -out "$1.crt" -notext \
    -startdate "${4:-$START}" -enddate "$3" 2>/dev/null || { echo "FAIL: could not issue $1"; exit 2; }
}
leaf ok5 ok5.example.test "$END5"
leaf wrong other.example.test "$END5"
leaf expired expired.example.test "$EXPIRED_END" "$OLD_START"
leaf wild '*.wild.example.test' "$END5"
leaf shared shared.example.test "$END5"
leaf static static.example.test "$END5"
openssl req -x509 -newkey rsa:2048 -nodes -keyout self.key -out self.crt -subj "/CN=selfsigned.example.test" -days 5 \
  -addext "subjectAltName=DNS:selfsigned.example.test" 2>/dev/null

# --- servers ------------------------------------------------------------------------------------------------------
PIDS=()
serve() { openssl s_server -accept "127.0.0.1:$1" -cert "$2.crt" -key "$2.key" -www -quiet >/dev/null 2>&1 & PIDS+=($!); }
serve 9101 ok5; serve 9102 wrong; serve 9103 self; serve 9104 expired; serve 9105 wild; serve 9109 static; serve 9110 shared
socat TCP-LISTEN:9107,bind=127.0.0.1,fork,reuseaddr SYSTEM:"sleep 30" >/dev/null 2>&1 & PIDS+=($!)   # accepts and says nothing
socat TCP-LISTEN:9108,bind=127.0.0.1,fork,reuseaddr SYSTEM:"printf 'HTTP/1.1 400 Bad Request\r\n\r\n'" >/dev/null 2>&1 & PIDS+=($!)   # answers, but not TLS
trap 'kill "${PIDS[@]}" 2>/dev/null' EXIT
for p in 9101 9102 9103 9104 9105 9107 9108 9109 9110; do
  for _ in $(seq 1 50); do (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null && break; sleep 0.2; done
done
echo "127.0.0.1 static.example.test" >>/etc/hosts

# --- the cluster, as the fake kubectl serves it -------------------------------------------------------------------
L() { # <name> <port> <hostname or ""> <secret or ""> [protocol]
  jq -nc --arg n "$1" --argjson p "$2" --arg h "$3" --arg s "$4" --arg proto "${5:-HTTPS}" \
    '{name:$n,port:$p,protocol:$proto} + (if $h != "" then {hostname:$h} else {} end)
     + (if $s != "" then {tls:{mode:"Terminate",certificateRefs:[{name:$s}]}} else {} end)'
}
GW() { # <ns> <name> <address or ""> <listener json>...
  local ns="$1" name="$2" addr="$3"; shift 3
  jq -nc --arg ns "$ns" --arg name "$name" --arg addr "$addr" --slurpfile ls <(printf '%s\n' "$@") \
    '{metadata:{namespace:$ns,name:$name},spec:{listeners:$ls},status:(if $addr != "" then {addresses:[{value:$addr}]} else {} end)}'
}
RT() { # <ns> <name> <gateway ns> <gateway name> <hostname>
  jq -nc --arg ns "$1" --arg n "$2" --arg gns "$3" --arg g "$4" --arg h "$5" \
    '{metadata:{namespace:$ns,name:$n},spec:{parentRefs:[{name:$g,namespace:$gns}],hostnames:[$h]}}'
}
{
  GW ns1 gw1 127.0.0.1 "$(L a 9101 ok5.example.test s-ok5)"
  GW ns1 gw-wrong 127.0.0.1 "$(L a 9102 wrong.example.test s-wrong)"
  GW ns1 gw-self 127.0.0.1 "$(L a 9103 selfsigned.example.test s-self)"
  GW ns1 gw-expired 127.0.0.1 "$(L a 9104 expired.example.test s-exp)"
  GW ns2 gw-wild 127.0.0.1 "$(L w 9105 '*.wild.example.test' s-wild)"
  GW ns1 gw-refused 127.0.0.1 "$(L a 9106 refused.example.test s-r)"
  GW ns1 gw-silent 127.0.0.1 "$(L a 9107 silent.example.test s-s)"
  GW ns1 gw-plain 127.0.0.1 "$(L a 9108 plain.example.test s-p)"
  GW ns1 gw-dns "" "$(L a 9111 nxdomain.example.invalid s-d)"
  GW ns3 gw-shared 127.0.0.1 "$(L h 9110 shared.example.test s-shared)" "$(L w 9110 '*.shared.example.test' s-shared)"
  GW ns3 gw-nohost 127.0.0.1 "$(L w 9112 '*.nohost.example.test' s-n)"
  GW ns3 gw-http 127.0.0.1 "$(L h 80 http.example.test '' HTTP)"
} | jq -sc '{items:.}' >gateways.json
{
  RT ns2 r1 ns2 gw-wild app.wild.example.test
  RT ns2 r2 ns2 gw-wild '*.wild.example.test'
  RT ns2 other ns2 gw-elsewhere aaa.wild.example.test
} | jq -sc '{items:.}' >routes.json
cat >kubectl <<'K'
#!/bin/sh
# api-resources answers with a COMPLETE list and still exits 1, as kubectl does when an unrelated aggregated API is down: the
# discovery must not use it. The documents it does use are --raw /apis and --raw /apis/gateway.networking.k8s.io/v1.
case "$1" in
  api-resources)
    printf 'gateways.gateway.networking.k8s.io\nhttproutes.gateway.networking.k8s.io\nnodes.metrics.k8s.io\n'
    echo 'error: unable to retrieve the complete list of server APIs: metrics.k8s.io/v1beta1: the server is currently unable to handle the request' >&2
    exit 1 ;;
  get)
    if [ "$2" = --raw ]; then
      [ -n "${FAKE_FAIL:-}" ] && exit 1
      case "$3" in
        /apis)
          if [ -n "${FAKE_NONE:-}" ]; then echo '{"groups":[{"name":"metrics.k8s.io","preferredVersion":{"version":"v1beta1"}}]}'
          else echo '{"groups":[{"name":"metrics.k8s.io","preferredVersion":{"version":"v1beta1"}},{"name":"gateway.networking.k8s.io","preferredVersion":{"version":"v1"}}]}'; fi ;;
        /apis/gateway.networking.k8s.io/v1)
          echo '{"resources":[{"name":"gateways"},{"name":"gateways/status"},{"name":"httproutes"},{"name":"httproutes/status"}]}' ;;
        *) exit 1 ;;
      esac
      # A read that prints a complete, valid document and still exits 1: only the exit status says it did not work.
      [ -n "${FAKE_RAWFAIL_GROUPS:-}" ] && [ "$3" = /apis ] && exit 1
      [ -n "${FAKE_RAWFAIL_KINDS:-}" ] && [ "$3" = /apis/gateway.networking.k8s.io/v1 ] && exit 1
      exit 0
    fi
    [ -n "${FAKE_BROKEN:-}" ] && { echo 'not json {'; exit 0; }
    # A listing that fails after printing a complete, valid answer: only the exit status says it did not work.
    [ -n "${FAKE_GETFAIL:-}" ] && { echo '{"items":[]}'; exit 1; }
    case "$2" in
      gateways.*) cat "$FAKE_DIR/gateways.json" ;;
      httproutes.*) cat "$FAKE_DIR/routes.json" ;;
    esac ;;
esac
K
chmod +x kubectl

run() { # <outfile> <env assignments>... ; the probe's exit code is left in $RC, discover.sh's in $DRC
  local out="$1"; shift
  local w; w="$(mktemp -d)"
  env KUBECTL="$T/kubectl" FAKE_DIR="$T" WORK_DIR="$w" "$@" sh "$FILES/discover.sh" >/dev/null; DRC=$?
  env WORK_DIR="$w" CONNECT_TIMEOUT=2 CONNECT_VIA=gateway-status CA_FILE="$T/ca.crt" TARGETS_JQ="$FILES/targets.jq" "$@" \
    bash "$FILES/probe.sh" >"$out"; RC=$?
  [ "$DRC" = 0 ] || bad "discover.sh exited $DRC: it must always exit 0, or the pod never reaches the probe"
}
q() { jq -e "$2" "$1" >/dev/null 2>&1; } # <file> <jq filter>
line() { jq -c "select(.address == \"$2\")" "$1"; }
expect() { # <label> <file> <jq filter over the whole stream, as a slurped array>
  jq -es "$3" "$2" >/dev/null 2>&1 && echo "ok   $1" || { bad "$1"; jq -c . "$2" | sed 's/^/       /'; }
}

echo "== the main run"
run main.jsonl
[ "$RC" = 0 ] || bad "exit code $RC, want 0"
expect "every line is JSON, exactly one run line, and it is last" main.jsonl \
  '([.[] | select(.event=="krateo.certificate.probe.run")] | length) == 1 and (.[-1].event == "krateo.certificate.probe.run")'
expect "5 days left, name matches, chain valid, issuer named, fields exactly these" main.jsonl \
  '.[] | select(.address=="ok5.example.test:9101") | (.result=="ok" and .days_left==5 and .name_match==true and .chain_valid==true
     and (.issuer|test("CN=Test CA")) and (.not_after|test("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z$")) and .gateway=="ns1/gw1"
     and ((keys|sort)==["address","chain_valid","days_left","event","gateway","issuer","name_match","not_after","result"]))'
expect "wrong name: name_match false, chain still valid, certificate still read" main.jsonl \
  '.[] | select(.address=="wrong.example.test:9102") | (.result=="ok" and .name_match==false and .chain_valid==true and .days_left==5)'
expect "self-signed: chain_valid false, name matches, certificate still read" main.jsonl \
  '.[] | select(.address=="selfsigned.example.test:9103") | (.result=="ok" and .chain_valid==false and .name_match==true)'
expect "expired: days_left negative, chain judged without the clock" main.jsonl \
  '.[] | select(.address=="expired.example.test:9104") | (.result=="ok" and .days_left < 0 and .chain_valid==true)'
expect "wildcard: one concrete attached name is asked for, the wildcard route is not" main.jsonl \
  '.[] | select(.address=="app.wild.example.test:9105") | (.result=="ok" and .name_match==true and .gateway=="ns2/gw-wild")'
expect "connection refused: its own line, reason connect, no certificate fields" main.jsonl \
  '.[] | select(.address=="refused.example.test:9106") | (.result=="failed" and .reason=="connect" and ((keys|sort)==["address","event","gateway","reason","result"]))'
expect "accepts and stays silent: reason timeout" main.jsonl \
  '.[] | select(.address=="silent.example.test:9107") | (.result=="failed" and .reason=="timeout")'
expect "answers but is not TLS: reason tls_handshake" main.jsonl \
  '.[] | select(.address=="plain.example.test:9108") | (.result=="failed" and .reason=="tls_handshake")'
expect "no DNS record: reason dns" main.jsonl \
  '.[] | select(.address=="nxdomain.example.invalid:9111") | (.result=="failed" and .reason=="dns")'
expect "a host and a wildcard listener on one certificate are one connection" main.jsonl \
  '[.[] | select(.gateway=="ns3/gw-shared")] | length == 1'
expect "a wildcard with no attached route is skipped, counted, and not left out silently" main.jsonl \
  '(.[-1].skipped == 1) and ([.[] | select(.gateway=="ns3/gw-nohost")] | length == 0)'
expect "a plain HTTP listener and a route of another gateway are not probed" main.jsonl \
  '([.[] | select(.address|tostring|test("http.example.test|aaa.wild"))] | length) == 0'
expect "the run line counts what the lines say" main.jsonl \
  '(.[-1].result=="success") and (.[-1].checked == ([.[:-1][]]|length)) and (.[-1].failed == ([.[:-1][] | select(.result=="failed")]|length))'

echo "== the cap"
run cap.jsonl MAX_ADDRESSES=2
expect "two probed, the rest counted as skipped" cap.jsonl \
  '(.[-1].checked == 2) and ([.[:-1][]]|length == 2) and (.[-1].skipped == 10 - 2 + 1)'

echo "== an extra address by name, resolved by DNS"
run static.jsonl CONNECT_VIA=dns STATIC_ADDRESSES=static.example.test:9109 FAKE_NONE=1
expect "probed, with no gateway field" static.jsonl \
  '.[] | select(.address=="static.example.test:9109") | (.result=="ok" and (has("gateway")|not) and .name_match==true)'

echo "== api-resources fails on an unrelated API, as the main run's fake kubectl makes it (RED on the api-resources discovery)"
expect "the main run still checked certificates" main.jsonl '(.[-1].result == "success") and (.[-1].checked >= 10)'

echo "== no Gateway API at all"
run none.jsonl FAKE_NONE=1
[ "$RC" = 0 ] || bad "no gateway: exit $RC, want 0"
expect "one run line, success, nothing checked" none.jsonl \
  'length == 1 and .[0] == {"event":"krateo.certificate.probe.run","result":"success","checked":0,"failed":0,"skipped":0}'

echo "== the program itself cannot do its job: it is not silent"
run fail.jsonl FAKE_FAIL=1
[ "$RC" = 1 ] || bad "api failure: exit $RC, want 1"
expect "the discovery read fails: exactly one line, result failed" fail.jsonl \
  'length == 1 and .[0].event == "krateo.certificate.probe.run" and .[0].result == "failed"'
run broken.jsonl FAKE_BROKEN=1
[ "$RC" = 1 ] || bad "unreadable listing: exit $RC, want 1"
expect "a listing that is not JSON: exactly one line, result failed" broken.jsonl \
  'length == 1 and .[0].result == "failed"'

run getfail.jsonl FAKE_GETFAIL=1
[ "$RC" = 1 ] || bad "kubectl get fails: exit $RC, want 1"
expect "kubectl get exits non-zero after a complete answer: still one failed line, nothing probed" getfail.jsonl \
  'length == 1 and .[0].result == "failed"'

run rawgroups.jsonl FAKE_RAWFAIL_GROUPS=1
[ "$RC" = 1 ] || bad "the group read exits 1 after a full document: exit $RC, want 1"
expect "the group read prints a full document and exits 1: one failed line, nothing probed" rawgroups.jsonl \
  'length == 1 and .[0].result == "failed"'
run rawkinds.jsonl FAKE_RAWFAIL_KINDS=1
[ "$RC" = 1 ] || bad "the kinds read exits 1 after a full document: exit $RC, want 1"
expect "the kinds read prints a full document and exits 1: one failed line, nothing probed" rawkinds.jsonl \
  'length == 1 and .[0].result == "failed"'

# ====================================================================================================================
# The platform's own servers and the CA files (0.1.3). Extra environment from the wrapper: END30, END400 (openssl dates).
# ====================================================================================================================
echo "== authorities and servers: certificates"
cat >>ca.cnf <<'CNF'
[v3ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign
subjectKeyIdentifier=hash
CNF
mkroot() { # <name> <startdate> <enddate>   a self-signed CA
  openssl req -newkey rsa:2048 -nodes -keyout "$1.key" -out "$1.csr" -subj "/CN=$1 CA" 2>/dev/null
  openssl ca -batch -selfsign -config ca.cnf -keyfile "$1.key" -in "$1.csr" -out "$1.crt" -notext -extensions v3ca \
    -startdate "$2" -enddate "$3" 2>/dev/null || { echo "FAIL: could not issue CA $1"; exit 2; }
}
issue() { # <issuer> <file> <cn> <san or ""> <enddate> [startdate] [ca]   a certificate signed by <issuer> (a CA of this test)
  local san=(); [ -n "$4" ] && san=(-addext "subjectAltName=DNS:$4")
  local ext=(); [ "${7:-}" = ca ] && ext=(-extensions v3ca)
  openssl req -newkey rsa:2048 -nodes -keyout "$2.key" -out "$2.csr" -subj "/CN=$3" "${san[@]}" 2>/dev/null
  openssl ca -batch -config ca.cnf -keyfile "$1.key" -cert "$1.crt" -in "$2.csr" -out "$2.crt" -notext "${ext[@]}" \
    -startdate "${6:-$START}" -enddate "$5" 2>/dev/null || { echo "FAIL: could not issue $2"; exit 2; }
}
mkroot ca400 "$START" "$END400"
mkroot ca30 "$START" "$END30"
mkroot ca5 "$START" "$END5"
mkroot caexp "$OLD_START" "$EXPIRED_END"
mkroot caother "$START" "$END400"
mkroot root "$START" "$END400"
issue root inter inter "" "$END30" "$START" ca        # the intermediate ends in 30 days, before the leaf below
issue inter chainleaf chain.example.test chain.example.test "$END400"
issue ca400 srv400 srv400.example.test srv400.example.test "$END400"
issue ca5 srv5 srv5.example.test srv5.example.test "$END5"
issue caexp srvexp srvexp.example.test srvexp.example.test "$END5" "$OLD_START"
mkdir -p auth
cat ca30.crt ca400.crt >auth/two.pem       # two certificates in one file: the normal state during a change
cp ca5.crt auth/five.pem
cp caexp.crt auth/expired.pem
cp root.crt auth/root.pem
cp inter.crt auth/inter.pem
cp caother.crt auth/other.pem
echo "this is not a certificate" >auth/garbage.pem
: >auth/empty.pem
# servers: the leaf of each, and for the chain the intermediate that the server sends with it
serve2() { openssl s_server -accept "127.0.0.1:$1" -cert "$2.crt" -key "$2.key" ${3:+-cert_chain "$3"} -www -quiet >/dev/null 2>&1 & PIDS+=($!); }
serve2 9201 srv400; serve2 9202 chainleaf inter.crt; serve2 9204 srv5; serve2 9205 srvexp
for p in 9201 9202 9204 9205; do
  for _ in $(seq 1 50); do (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null && break; sleep 0.2; done
done
printf '127.0.0.1 srv400.example.test chain.example.test srv5.example.test srvexp.example.test\n' >>/etc/hosts
NL='
'
auth() { # <configmap>|<key>|<file>... joined by newlines
  local out="" a; for a in "$@"; do out="${out}${out:+$NL}$a"; done; printf '%s' "$out"
}
SERVERS="srv400.example.test:9201${NL}chain.example.test:9202${NL}srv5.example.test:9204${NL}srvexp.example.test:9205"
ALL="$(auth "cm-two|ca.crt|$T/auth/two.pem" "cm-five|ca.crt|$T/auth/five.pem" "cm-exp|ca.crt|$T/auth/expired.pem" "cm-root|ca.crt|$T/auth/root.pem" \
        "cm-other|ca.crt|$T/auth/other.pem" "cm-garbage|ca.crt|$T/auth/garbage.pem" "cm-empty|ca.crt|$T/auth/empty.pem" "cm-missing|ca.crt|$T/auth/none.pem")"

echo "== the servers and the CA files in one run"
run srv.jsonl FAKE_NONE=1 SERVER_ADDRESSES="$SERVERS" AUTHORITIES="$ALL"
[ "$RC" = 0 ] || bad "servers run: exit $RC, want 0"
expect "a server line: kind server, no gateway, name matches, chain valid against the CA files, about 400 days" srv.jsonl \
  '.[] | select(.address=="srv400.example.test:9201") | (.result=="ok" and .kind=="server" and (has("gateway")|not) and .name_match==true and .chain_valid==true and .days_left>=399 and (has("limited_by")|not))'
expect "a chain of three: the intermediate (30 days) is the shortest, the line says so, chain valid with only the root in a file" srv.jsonl \
  '.[] | select(.address=="chain.example.test:9202") | (.result=="ok" and .days_left==30 and .limited_by=="intermediate" and .chain_valid==true)'
expect "the run line counts the servers and the CA files: 4 servers, 6 CA certificates read, 3 files failed" srv.jsonl \
  '.[-1] | (.checked==4 and .failed==0 and .authorities==6 and .authorities_failed==3)'
expect "the run line is last" srv.jsonl '.[-1].event=="krateo.certificate.probe.run"'
echo "== the CA files"
expect "two in one file: 30 days and used false (left over), about 400 days and used true" srv.jsonl \
  '[.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-two")] | (length==2 and (map(select(.days_left==30))[0].used==false) and (map(select(.days_left>=399))[0].used==true))'
expect "a CA with 5 days left that a server uses: days_left 5, used true, the fields exactly these" srv.jsonl \
  '.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-five") | (.days_left==5 and .used==true and .result=="ok" and ((keys|sort)==["configmap","days_left","event","fingerprint","key","not_after","result","subject","used"]) and (.fingerprint|test("^[0-9a-f]{12}$")))'
expect "an expired CA that a server uses: days_left below zero, used true, still a line" srv.jsonl \
  '.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-exp") | (.days_left < 0 and .used==true and .result=="ok")'
expect "only the root in the file, the intermediate comes from the server: used true" srv.jsonl \
  '.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-root") | (.used==true)'
expect "a CA that no server uses: used false, and it is a line, nothing more" srv.jsonl \
  '.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-other") | (.used==false and .result=="ok")'
expect "a file that is not a certificate: one failed line, reason unreadable" srv.jsonl \
  '[.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-garbage")] | (length==1 and .[0].result=="failed" and .[0].reason=="unreadable")'
expect "an empty file: reason empty" srv.jsonl \
  '[.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-empty")] | (length==1 and .[0].reason=="empty")'
expect "a ConfigMap that is not there although it is configured: reason missing, not silence" srv.jsonl \
  '[.[] | select(.event=="krateo.certificate.probe.authority" and .configmap=="cm-missing")] | (length==1 and .[0].result=="failed" and .[0].reason=="missing")'
echo "== an intermediate alone as the anchor"
run inter.jsonl FAKE_NONE=1 SERVER_ADDRESSES="chain.example.test:9202" AUTHORITIES="$(auth "cm-inter|ca.crt|$T/auth/inter.pem")"
expect "an intermediate in the file, nothing else: used true (the file's certificate is the anchor)" inter.jsonl \
  '.[] | select(.event=="krateo.certificate.probe.authority") | (.used==true)'
echo "== unknown is not false"
run unk.jsonl FAKE_NONE=1 AUTHORITIES="$(auth "cm-five|ca.crt|$T/auth/five.pem")"
expect "no server probed: the CA line has no used field (unknown), and the run line counts it" unk.jsonl \
  '([.[] | select(.event=="krateo.certificate.probe.authority")] | (length==1 and (.[0]|has("used")|not))) and (.[-1].authorities==1)'
run unk2.jsonl FAKE_NONE=1 SERVER_ADDRESSES="srv400.example.test:9299" AUTHORITIES="$(auth "cm-five|ca.crt|$T/auth/five.pem")"
expect "every server failed: used is still left out" unk2.jsonl \
  '([.[] | select(.event=="krateo.certificate.probe.authority")] | (.[0]|has("used")|not)) and ([.[] | select(.kind=="server" and .result=="failed")] | length==1)'
echo "== a server judged against the wrong CA"
run wrongca.jsonl FAKE_NONE=1 SERVER_ADDRESSES="srv400.example.test:9201" AUTHORITIES="$(auth "cm-other|ca.crt|$T/auth/other.pem")"
expect "the CA files do not hold the server's CA: chain_valid false, and the CA is used false" wrongca.jsonl \
  '(.[] | select(.address=="srv400.example.test:9201") | .chain_valid==false) and ([.[] | select(.event=="krateo.certificate.probe.authority")][0].used==false)'
echo "== a LISTENER whose chain has an intermediate, with neither list set"
issue inter chainshort chainshort.example.test chainshort.example.test "$END5"   # the leaf ends in 5 days, the intermediate in 30
serve2 9206 chainshort inter.crt
for _ in $(seq 1 50); do (exec 3<>"/dev/tcp/127.0.0.1/9206") 2>/dev/null && break; sleep 0.2; done
{
  GW nsl gw-inter 127.0.0.1 "$(L a 9202 chain.example.test s-chain)"
  GW nsl gw-leaf 127.0.0.1 "$(L a 9206 chainshort.example.test s-short)"
} | jq -sc '{items:.}' >gateways.json
echo '{"items":[]}' >routes.json
run listener.jsonl
[ "$RC" = 0 ] || bad "listener run: exit $RC, want 0"
expect "a listener whose intermediate (30 days) ends before its leaf (400 days): days_left is the intermediate's, the line says limited_by intermediate, with gateway and no kind" listener.jsonl \
  '.[] | select(.address=="chain.example.test:9202") | (.result=="ok" and .days_left==30 and .limited_by=="intermediate" and .gateway=="nsl/gw-inter" and (has("kind")|not))'
expect "control: a listener whose leaf (5 days) ends before its intermediate (30 days): days_left is the leaf's and there is no limited_by" listener.jsonl \
  '.[] | select(.address=="chainshort.example.test:9206") | (.result=="ok" and .days_left==5 and (has("limited_by")|not) and .gateway=="nsl/gw-leaf")'
expect "the run line of that run has no authorities field (neither list set)" listener.jsonl '(.[-1] | has("authorities")|not)'

echo "== without the lists the run line is the one of 0.1.2"
expect "no authorities field and no authority lines when AUTHORITIES is not set" main.jsonl \
  '(.[-1] | has("authorities")|not) and ([.[] | select(.event=="krateo.certificate.probe.authority")] | length==0)'

echo
if [ "$FAILS" -gt 0 ]; then echo "$FAILS FAILURE(S)"; exit 1; fi
echo "all cases behave"
