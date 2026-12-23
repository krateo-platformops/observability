#!/usr/bin/env bash
# Runs inside the probe image (probe-docker.py starts it; discover.sh runs there too, against the same fake kubectl). Builds a CA, certificates of every kind and TLS servers on
# 127.0.0.1, a fake kubectl that serves hand-written Gateways and routes, runs files/probe.sh against them and asserts the lines.
# Environment from the wrapper: FILES (the chart's files/ directory), END5, EXPIRED_END, START (openssl dates, YYYYMMDDHHMMSSZ).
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

echo
if [ "$FAILS" -gt 0 ]; then echo "$FAILS FAILURE(S)"; exit 1; fi
echo "all cases behave"
