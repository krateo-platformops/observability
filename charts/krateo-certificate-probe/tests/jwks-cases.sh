#!/usr/bin/env bash
# Runs inside the probe image (jwks-docker.py starts it). Builds a CA, one certificate for *.example.test, HTTPS servers on 127.0.0.1 that
# each answer the signing-key request in one way (a good document, 404, a redirect, not JSON, no RSA key, a byte that is not ASCII, a body
# over the cap, silence, a wrong certificate), a fake kubectl that serves hand-written Gateways, routes and Services, runs
# files/jwks-duplicates.sh against them and asserts the lines. Environment from the wrapper: FILES (the chart's files/ directory).
set -uo pipefail
T=/tmp/j; rm -rf "$T"; mkdir -p "$T/srv"; cd "$T"
FAILS=0
bad() { echo "FAIL: $*"; FAILS=$((FAILS + 1)); }
for tool in openssl jq timeout getent socat curl bash awk sed grep sort cut wc; do
  command -v "$tool" >/dev/null || { echo "FAIL: the image has no $tool"; exit 2; }
done

# --- certificates: one for every name below, one for another name (a wrong certificate) -----------------------------------
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -subj "/CN=Test CA" -days 30 \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=keyCertSign 2>/dev/null
mkcert() { # <file> <san>[,<san>...]
  openssl req -newkey rsa:2048 -nodes -keyout "$1.key" -out "$1.csr" -subj "/CN=${2%%,*}" -addext "subjectAltName=DNS:${2//,/,DNS:}" 2>/dev/null
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -out "$1.crt" -days 5 -copy_extensions copy 2>/dev/null \
    || { echo "FAIL: could not issue $1"; exit 2; }
}
mkcert good '*.example.test,*.tn.example.test'
mkcert wrong 'unrelated.invalid'

# --- documents --------------------------------------------------------------------------------------------------------
rsa() { # <seed> -> an n of 256 bytes (every byte the seed), base64url without padding, as authn writes it
  head -c 256 /dev/zero | tr '\0' "$(printf '\\%03o' "$1")" | openssl base64 -A | tr '+/' '-_' | tr -d '='
}
doc() { # <seed>... -> a JWKS document with one RSA key per seed
  local keys="" s
  for s in "$@"; do keys="${keys:+$keys,}{\"kty\":\"RSA\",\"kid\":\"k$s\",\"use\":\"sig\",\"alg\":\"RS256\",\"n\":\"$(rsa "$s")\",\"e\":\"AQAB\"}"; done
  printf '{"keys":[%s]}' "$keys"
}
resp() { # <port> <status line> <extra header> <body file>   -> srv/<port>.resp, the whole HTTP answer
  { printf 'HTTP/1.1 %s\r\n%sContent-Type: application/json\r\nContent-Length: %s\r\nConnection: close\r\n\r\n' "$2" "$3" "$(wc -c <"$4" | tr -d ' ')"; cat "$4"; } >"srv/$1.resp"
}
good() { doc "$2" >"srv/$1.body"; resp "$1" "200 OK" "" "srv/$1.body"; }
good 9301 1                                    # a, c, p, q1, q2, s, main: one key
good 9302 2                                    # b
doc 3 2 >srv/9311.body; resp 9311 "200 OK" "" srv/9311.body   # k: two keys, one of them b's
printf 'not found' >srv/9304.body; resp 9304 "404 Not Found" "" srv/9304.body
printf '' >srv/9305.body; resp 9305 "301 Moved Permanently" "Location: https://elsewhere.example.test/.well-known/jwks.json"$'\r\n' srv/9305.body
printf '<html>sign in</html>' >srv/9306.body; resp 9306 "200 OK" "" srv/9306.body
printf '{"keys":[{"kty":"EC","crv":"P-256","x":"AAAA","y":"BBBB"}]}' >srv/9307.body; resp 9307 "200 OK" "" srv/9307.body
{ printf '{"keys":[{"kty":"RSA","kid":"k'; printf '\377\376'; printf '","n":"%s","e":"AQAB"}]}' "$(rsa 9)"; } >srv/9308.body; resp 9308 "200 OK" "" srv/9308.body
head -c 70000 /dev/zero | tr '\0' 'a' >srv/9309.body; resp 9309 "200 OK" "" srv/9309.body
good 9316 6                                    # tn: a platform as a blueprint renders it
good 9314 4                                    # t: its own key
doc 5 5 >srv/9315.body; resp 9315 "200 OK" "" srv/9315.body   # u: the same key twice in ONE document: not shared with itself
cat >srv.sh <<'S'
#!/bin/sh
# one request, one canned answer: read the request head, then write the file (or stay silent)
while IFS= read -r l; do [ "$l" = "$(printf '\r')" ] && break; done
[ "$1" = 9310 ] && sleep 30
cat "/tmp/j/srv/$1.resp" 2>/dev/null
S
PIDS=()
for p in 9301 9302 9304 9305 9306 9307 9308 9309 9310 9311 9314 9315 9316; do
  socat "OPENSSL-LISTEN:$p,bind=127.0.0.1,reuseaddr,fork,cert=good.crt,key=good.key,cafile=ca.crt,verify=0" "SYSTEM:sh /tmp/j/srv.sh $p" >/dev/null 2>&1 & PIDS+=($!)
done
socat "OPENSSL-LISTEN:9312,bind=127.0.0.1,reuseaddr,fork,cert=wrong.crt,key=wrong.key,cafile=ca.crt,verify=0" "SYSTEM:sh /tmp/j/srv.sh 9301" >/dev/null 2>&1 & PIDS+=($!)
trap 'kill "${PIDS[@]}" 2>/dev/null' EXIT
for p in 9301 9302 9304 9305 9306 9307 9308 9309 9311 9312 9314 9315 9316; do
  for _ in $(seq 1 50); do (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null && break; sleep 0.2; done
done
for h in a b c d e f g h i j k l m p q r s u main x; do echo "127.0.0.1 $h-authn.example.test" >>/etc/hosts; done
echo "127.0.0.1 authn.tn.example.test tn.example.test" >>/etc/hosts
echo "127.0.0.1 main.example.test x.example.test" >>/etc/hosts

# --- the cluster, as the fake kubectl serves it -------------------------------------------------------------------------
L() { jq -nc --arg n "$1" --argjson p "$2" --arg proto "${3:-HTTPS}" '{name:$n,port:$p,protocol:$proto} + (if $proto == "HTTPS" then {tls:{mode:"Terminate",certificateRefs:[{name:"s"}]}} else {} end)'; }
GW() { jq -nc --arg ns "$1" --arg name "$2" --arg addr "$3" --slurpfile ls <(printf '%s\n' "${@:4}") \
  '{metadata:{namespace:$ns,name:$name},spec:{listeners:$ls},status:(if $addr != "" then {addresses:[{value:$addr}]} else {} end)}'; }
RT() { # <ns> <name> <gateway ns> <gateway name> <hostname> <service>
  jq -nc --arg ns "$1" --arg n "$2" --arg gns "$3" --arg g "$4" --arg h "$5" --arg svc "$6" \
    '{metadata:{namespace:$ns,name:$n},spec:{parentRefs:[{name:$g,namespace:$gns}],hostnames:[$h],rules:[{backendRefs:[{name:$svc,port:8082}]}]}}'; }
SVC() { # <ns> <name> <labels json> <selector json>   (and fields a Service has that the check must not keep)
  jq -nc --arg ns "$1" --arg n "$2" --argjson l "$3" --argjson s "$4" \
    '{metadata:{namespace:$ns,name:$n,labels:$l,annotations:{secret:"x"}},spec:{selector:$s,clusterIP:"10.9.9.9",ports:[{port:8082}]}}'; }
SELA='{"app.kubernetes.io/name":"authn","vcluster.loft.sh/managed-by":"t"}'
{
  GW ns-a gw-a 127.0.0.1 "$(L h 9301)"
  GW ns-b gw-b 127.0.0.1 "$(L h 9302)"
  GW ns-c gw-c 127.0.0.1 "$(L h 9301)"
  GW ns-d gw-d 127.0.0.1 "$(L h 9304)"
  GW ns-e gw-e 127.0.0.1 "$(L h 9305)"
  GW ns-f gw-f 127.0.0.1 "$(L h 9306)"
  GW ns-g gw-g 127.0.0.1 "$(L h 9307)"
  GW ns-h gw-h 127.0.0.1 "$(L h 9308)"
  GW ns-i gw-i 127.0.0.1 "$(L h 9309)"
  GW ns-j gw-j 127.0.0.1 "$(L h 9310)"
  GW ns-k gw-k 127.0.0.1 "$(L h 9311)"
  GW ns-l gw-l 127.0.0.1 "$(L h 9312)"
  GW ns-m gw-m 127.0.0.1 "$(L h 9313)"
  GW ns-n gw-n "" "$(L h 9301)"
  GW ns-o gw-o 127.0.0.1 "$(L h 9301)"
  GW ns-p gw-p 127.0.0.1 "$(L h 9301)"
  GW ns-q gw-q1 127.0.0.1 "$(L h 9301)"
  GW ns-q gw-q2 127.0.0.1 "$(L h 9301)"
  GW ns-r gw-r 127.0.0.1 "$(L h 80 HTTP)"
  GW ns-s gw-s 127.0.0.1 "$(L h 9301)"
  GW ns-t gw-t 127.0.0.1 "$(L h 9314)"
  GW ns-u gw-u 127.0.0.1 "$(L h 9315)"
  # a platform as a blueprint renders it: its own edge Gateway with a host listener and a wildcard listener on one port and one
  # certificate, a route in the Gateway's namespace whose parentRef names the Gateway only (no namespace, no section), and the alias Service
  # `<name>-authn` that carries the chart's common labels and the authn name only in its selector
  GW tn-ns tn-edge 127.0.0.1 "$(jq -nc '{name:"h",port:9316,protocol:"HTTPS",hostname:"tn.example.test",tls:{mode:"Terminate",certificateRefs:[{name:"tn-ingress"}]}}')" "$(jq -nc '{name:"w",port:9316,protocol:"HTTPS",hostname:"*.tn.example.test",tls:{mode:"Terminate",certificateRefs:[{name:"tn-ingress"}]}}')"
} | jq -sc '{items:.}' >gateways.json
{
  RT ns-a r ns-a gw-a a-authn.example.test svc-sel
  RT ns-b r ns-b gw-b b-authn.example.test svc-sel
  RT ns-c r ns-c gw-c c-authn.example.test svc-lab
  RT ns-d r ns-d gw-d d-authn.example.test svc-sel
  RT ns-e r ns-e gw-e e-authn.example.test svc-sel
  RT ns-f r ns-f gw-f f-authn.example.test svc-sel
  RT ns-g r ns-g gw-g g-authn.example.test svc-sel
  RT ns-h r ns-h gw-h h-authn.example.test svc-sel
  RT ns-i r ns-i gw-i i-authn.example.test svc-sel
  RT ns-j r ns-j gw-j j-authn.example.test svc-sel
  RT ns-k r ns-k gw-k k-authn.example.test svc-sel
  RT ns-l r ns-l gw-l l-authn.example.test svc-sel
  RT ns-m r ns-m gw-m m-authn.example.test svc-sel
  RT ns-n r ns-n gw-n nxdomain-authn.example.invalid svc-sel
  RT ns-p r ns-p gw-p p-authn.example.test svc-front
  RT ns-q r1 ns-q gw-q1 q-authn.example.test svc-sel
  RT ns-q r2 ns-q gw-q2 q-authn.example.test svc-sel
  RT ns-s r ns-s gw-s '*.s.example.test' svc-sel
  RT ns-t r ns-t gw-t t-authn.example.test svc-sel
  RT ns-u r ns-u gw-u u-authn.example.test svc-sel
  jq -nc '{metadata:{namespace:"tn-ns",name:"tn-authn"},spec:{parentRefs:[{name:"tn-edge"}],hostnames:["authn.tn.example.test"],rules:[{backendRefs:[{name:"tn-authn",port:8082}]}]}}'
  jq -nc '{metadata:{namespace:"tn-ns",name:"tn-frontend"},spec:{parentRefs:[{name:"tn-edge"}],hostnames:["tn.example.test"],rules:[{backendRefs:[{name:"tn-frontend",port:80}]}]}}'
  jq -nc '{metadata:{namespace:"tn-ns",name:"tn-snowplow"},spec:{parentRefs:[{name:"tn-edge"}],hostnames:["snowplow.tn.example.test"],rules:[{backendRefs:[{name:"tn-snowplow",port:8081}]}]}}'
  RT ns-o other ns-o gw-elsewhere o-authn.example.test svc-sel
} | jq -sc '{items:.}' >routes.json
{
  for ns in a b d e f g h i j k l m n q s t u o; do SVC ns-$ns svc-sel '{"app":"x"}' "$SELA"; done
  for c in authn:authn frontend:frontend snowplow:snowplow; do
    SVC tn-ns "tn-${c%%:*}" '{"app.kubernetes.io/managed-by":"Helm","app.kubernetes.io/part-of":"blueprint"}' "$(jq -nc --arg a "${c##*:}" '{"app.kubernetes.io/name":$a,"vcluster.loft.sh/managed-by":"tn","vcluster.loft.sh/namespace":"krateo-system"}')"
  done
  SVC ns-c svc-lab '{"app.kubernetes.io/name":"authn"}' '{"app":"y"}'
  SVC ns-p svc-front '{"app":"x"}' '{"app.kubernetes.io/name":"frontend"}'
} | jq -sc '{items:.}' >services.json
cat >kubectl <<'K'
#!/bin/sh
case "$1" in
  get)
    if [ "$2" = --raw ]; then
      [ -n "${FAKE_FAIL:-}" ] && exit 1
      case "$3" in
        /apis) echo '{"groups":[{"name":"gateway.networking.k8s.io","preferredVersion":{"version":"v1"}}]}' ;;
        /apis/gateway.networking.k8s.io/v1) echo '{"resources":[{"name":"gateways"},{"name":"httproutes"}]}' ;;
        *) exit 1 ;;
      esac
      exit 0
    fi
    case "$2" in
      gateways.*) cat "$FAKE_DIR/gateways.json" ;;
      httproutes.*) cat "$FAKE_DIR/routes.json" ;;
      services) [ -n "${FAKE_SVCFAIL:-}" ] && { cat "$FAKE_DIR/services.json"; exit 1; }; cat "$FAKE_DIR/services.json" ;;
    esac ;;
esac
K
chmod +x kubectl

run() { # <outfile> <env assignments>... ; the program's exit code is left in $RC, discover.sh's in $DRC
  local out="$1"; shift
  local w; w="$(mktemp -d)"; WORKD="$w"
  env KUBECTL="$T/kubectl" FAKE_DIR="$T" WORK_DIR="$w" WITH_SERVICES=1 "$@" sh "$FILES/discover.sh" >/dev/null; DRC=$?
  env WORK_DIR="$w" CONNECT_TIMEOUT=2 TOTAL_TIMEOUT=3 CA_FILE="$T/ca.crt" TARGETS_JQ="$FILES/jwks-targets.jq" \
    EXTRA_URLS=$'main https://main.example.test:9301/.well-known/jwks.json\ndupx https://x.example.test:9302/.well-known/jwks.json\ndupx https://x.example.test:9302/.well-known/jwks.json\nplainx http://plain.example.test:9301/.well-known/jwks.json' \
    "$@" bash "$FILES/jwks-duplicates.sh" >"$out"; RC=$?
  [ "$DRC" = 0 ] || bad "discover.sh exited $DRC: it must always exit 0, or the pod never reaches the program"
}
expect() { # <label> <file> <jq filter over the whole stream, as a slurped array>
  jq -es "$3" "$2" >/dev/null 2>&1 && echo "ok   $1" || { bad "$1"; jq -c . "$2" | sed 's/^/       /'; }
}
UNK='.[] | select(.event=="krateo.jwks.duplicates.unknown")'
reason() { echo "[.[] | select(.event==\"krateo.jwks.duplicates.unknown\" and .id==\"$1\")] | length == 1 and .[0].reason == \"$2\""; }

echo "== the main run"
run main.jsonl
[ "$RC" = 0 ] || bad "exit code $RC, want 0"
expect "every line is JSON, exactly one run line, and it is last" main.jsonl \
  '([.[] | select(.event=="krateo.jwks.duplicates.run")] | length) == 1 and (.[-1].event == "krateo.jwks.duplicates.run")'
expect "the run line counts: 26 platforms, 7 read, 19 unknown, 2 shared; read + unknown = platforms" main.jsonl \
  '.[-1] == {"event":"krateo.jwks.duplicates.run","result":"success","platforms":26,"read":7,"unknown":19,"shared":2}'
expect "the key of a, c and main is shared: one line, 16 characters, three platforms (selector, label and extra address)" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.shared" and .platforms==3)] | length == 1 and (.[0].ids == ["main","ns-a/gw-a","ns-c/gw-c"]) and (.[0].fingerprint|test("^[0-9a-f]{16}$"))'
expect "b and k share a key through k's second key" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.shared" and .platforms==2)] | length == 1 and (.[0].ids == ["ns-b/gw-b","ns-k/gw-k"])'
expect "no other shared line (a Gateway and an alias with no authn are not read, so cannot match)" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.shared")] | length == 2'
for c in "ns-d/gw-d status" "ns-e/gw-e status" "ns-f/gw-f not_json" "ns-g/gw-g no_rsa_key" "ns-h/gw-h not_ascii" "ns-i/gw-i too_large" \
         "ns-j/gw-j timeout" "ns-l/gw-l tls" "ns-m/gw-m connect" "ns-n/gw-n dns" "ns-t/gw-t dns" "ns-o/gw-o no_authn_route" "ns-p/gw-p no_authn_route" \
         "ns-s/gw-s no_authn_route" "ns-q/gw-q1 same_hostname" "ns-q/gw-q2 same_hostname"; do
  set -- $c
  expect "$1 is unknown, reason $2, and no key line for it" main.jsonl "$(reason "$1" "$2")"
done
expect "an extra address listed twice is refused twice, as unknown (same_name), and never read" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.unknown" and .id=="dupx")] | length == 2 and all(.reason=="same_name")'
expect "a plain HTTP listener is not a platform" main.jsonl '[.[] | select(.id? == "ns-r/gw-r")] | length == 0'
expect "no key, no document and no hostname in any line, and no field outside the three line shapes" main.jsonl \
  '[.[] | tostring | test("AQAB|RS256|example.test|BEGIN")] | any | not'
expect "unknown lines have exactly event, id, reason" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.unknown") | (keys|sort)] | all(. == ["event","id","reason"])'
expect "shared lines have exactly event, fingerprint, platforms, ids" main.jsonl \
  '[.[] | select(.event=="krateo.jwks.duplicates.shared") | (keys|sort)] | all(. == ["event","fingerprint","ids","platforms"])'

expect "an extra address that is not https is unknown (connect), never fetched" main.jsonl "$(reason plainx connect)"
expect "u lists one key twice: it is read, and it is not shared with itself" main.jsonl \
  '([.[] | select(.event=="krateo.jwks.duplicates.shared" and (.ids|index("ns-u/gw-u")))] | length == 0) and ([.[] | select(.event=="krateo.jwks.duplicates.unknown" and .id=="ns-u/gw-u")] | length == 0)'

expect "a platform as a blueprint renders it is read: the host and wildcard listeners are one platform, the authn route is found through the Service's selector, and the portal and snowplow routes of the same Gateway are not taken for it" main.jsonl \
  '([.[] | select(.event=="krateo.jwks.duplicates.unknown" and (.id|test("tn-ns")))] | length == 0) and ([.[] | select(.event=="krateo.jwks.duplicates.shared" and (.ids|index("tn-ns/tn-edge")))] | length == 0)'

echo "== through the Gateway's address, not DNS (gateway-status)"
run gs.jsonl CONNECT_VIA=gateway-status
expect "t is read at the address in its status (its name does not resolve); n has no address and stays unknown" gs.jsonl \
  '(.[-1].read == 8) and ([.[] | select(.event=="krateo.jwks.duplicates.unknown" and .id=="ns-t/gw-t")] | length == 0) and ([.[] | select(.event=="krateo.jwks.duplicates.unknown" and .id=="ns-n/gw-n" and .reason=="dns")] | length == 1)'

echo "== the cap"
run cap.jsonl MAX_PLATFORMS=3
expect "three read at most, the rest over_cap, and all are counted" cap.jsonl \
  '(.[-1].platforms == 26) and ([.[] | select(.event=="krateo.jwks.duplicates.unknown" and .reason=="over_cap")] | length == 19) and (.[-1].read + .[-1].unknown == 26)'

echo "== what the check keeps of a Service"
run keep.jsonl
expect "services.json holds namespace, name, labels and selector of each Service, nothing else" "$WORKD/services.json" \
  '.[0].items | length > 0 and all(((.metadata|keys|sort) == ["labels","name","namespace"]) and ((.spec|keys) == ["selector"]))'

echo "== the program itself cannot do its job: it is not silent"
run fail.jsonl FAKE_FAIL=1
[ "$RC" = 1 ] || bad "api failure: exit $RC, want 1"
expect "the discovery read fails: exactly one line, result failed" fail.jsonl 'length == 1 and .[0].event == "krateo.jwks.duplicates.run" and .[0].result == "failed"'
run svcfail.jsonl FAKE_SVCFAIL=1
[ "$RC" = 1 ] || bad "services listing fails: exit $RC, want 1"
expect "the Services listing exits non-zero after a full answer: one failed line, nothing read" svcfail.jsonl 'length == 1 and .[0].result == "failed"'

echo
if [ "$FAILS" -gt 0 ]; then echo "$FAILS FAILURE(S)"; exit 1; fi
echo "all cases behave"
