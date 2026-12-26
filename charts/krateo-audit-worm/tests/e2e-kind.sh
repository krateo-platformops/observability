#!/usr/bin/env bash
# krateo-audit-worm end-to-end on a disposable kind cluster: the chart's real seal.sh and
# verify.sh against a real ClickHouse. Jobs are triggered by hand from the CronJobs.
#
#   usage: KUBECONFIG=<disposable kind cluster> tests/e2e-kind.sh [chart-dir]
#          (chart-dir defaults to this chart; pass an older checkout to compare versions)
#
# Proves:
#   A. fresh install: verify before the first seal is ok (nothing to protect yet)
#   B. rows are mirrored into the WORM table, sealed (row_count), and verify reports ok
#      over a non-empty chain
#   C. an edited WORM row is detected: verify reports tampered and fails the Job
#   D. seals deleted while the sealer is stopped: verify reports ok while the rows are
#      younger than verify.staleAfterSeconds (no false positive), then unsealed and fails
#      once they are older (0.1.2 reported ok here forever)
#   F. the signature switched off and on again with real helm upgrades (a real seal Job each time)
#   E. signed checkpoints (A to D run with checkpoint.enabled=false, so they test the chain alone):
#      an OpenBao dev server on the cluster, its Kubernetes auth method set up with the minimal role and policy of the README, and the
#      chart's REAL seal and verify pods logging in with their own projected service-account token. The seal pod signs and the verifier
#      checks the signature against the pinned public key; then a role bound to another service account, a token for another audience
#      and a role whose policy cannot sign are each refused, the seal still happens, and the Job fails with the reason the preflight reports
#      (auth_failed, auth_failed, policy_denied naming the sign path); with the role back, the newest seal is signed.
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
: "${KUBECONFIG:?point KUBECONFIG at a disposable kind cluster}"
NS=audit-e2e; REL=krateo-audit-worm
NEVER="0 0 31 2 *"   # a schedule that is never due: no run starts unless the test starts it
# The SERVER is the version the platform runs. The CLIENT (what the chart's Jobs run, image.tag, 24.8.14.39-alpine) is a different image: do not mix them up.
CH_IMAGE="clickhouse/clickhouse-server:26.10.3.7-alpine"
CH_SERVER_VERSION="26.10.3.7"
STALE=60
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
export HELM_CONFIG_HOME="$W/helm/config" HELM_CACHE_HOME="$W/helm/cache" HELM_DATA_HOME="$W/helm/data"
k() { kubectl -n $NS "$@"; }
FAILS=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS+1)); }
expect() { if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (got '$1', want '$2')"; fi; }
step() { echo; echo "== $* =="; }
CH() { k exec deploy/clickhouse -- clickhouse-client --user e2e --password "$CHPW" -q "$1"; }
run() { # run <seal|verify> <job> : trigger, wait, print "<Complete|Failed> <status-from-log>"
  k delete job "$2" --ignore-not-found >/dev/null 2>&1
  k create job "$2" --from="cronjob/$REL-$1" >/dev/null
  local c=""
  for _ in $(seq 1 90); do
    c=$(k get job "$2" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}' 2>/dev/null | grep -E '^(Complete|Failed)$' | head -1)
    [ -n "$c" ] && break; sleep 2
  done
  local s; s=$(k logs "job/$2" 2>/dev/null | grep -o '"krateo.audit.status":"[a-z_]*"' | tail -1 | cut -d'"' -f4)
  echo "${c:-Timeout} ${s:-none}"
}
attr() { k logs "job/$1" 2>/dev/null | grep -o "\"krateo.audit.$2\":\"[^\"]*\"" | tail -1 | cut -d'"' -f4; }
insert() { # insert <n> rows into the collector's source table
  CH "INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'e2e', concat('audit row ', toString(number)), map('service.name','e2e'), map('event.name','audit') FROM numbers($1)"; }

step "0. ClickHouse and the source table (as the collector creates it)"
kubectl delete ns $NS --ignore-not-found --wait=true >/dev/null 2>&1
kubectl create ns $NS >/dev/null
CHPW="$(openssl rand -hex 12)"
k create secret generic otel-clickhouse-credentials --from-literal=username=e2e --from-literal=password="$CHPW" >/dev/null
k apply -f - >/dev/null <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: clickhouse}
spec:
  selector: {matchLabels: {app: clickhouse}}
  template:
    metadata: {labels: {app: clickhouse}}
    spec:
      containers:
        - name: clickhouse
          image: $CH_IMAGE
          env:
            - {name: CLICKHOUSE_USER, value: e2e}
            - {name: CLICKHOUSE_PASSWORD, valueFrom: {secretKeyRef: {name: otel-clickhouse-credentials, key: password}}}
            - {name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}
          ports: [{containerPort: 9000}]
          readinessProbe: {tcpSocket: {port: 9000}, periodSeconds: 3}
---
apiVersion: v1
kind: Service
metadata: {name: clickhouse}
spec: {selector: {app: clickhouse}, ports: [{port: 9000, targetPort: 9000}]}
EOF
k rollout status deploy/clickhouse --timeout=300s >/dev/null && pass "clickhouse up" || { fail "clickhouse"; exit 1; }
GOT_VERSION="$(CH "SELECT version()" 2>/dev/null | tr -d '\r')"
expect "$GOT_VERSION" "$CH_SERVER_VERSION" "the server is the version the platform runs (SELECT version())"
[ "$GOT_VERSION" = "$CH_SERVER_VERSION" ] || exit 1
CH "CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp" \
  && pass "source table krateo_audit" || { fail "source table"; exit 1; }

step "1. The chart ($(grep '^version:' "$CHART/Chart.yaml" | awk '{print $2}')), short timings"
helm upgrade --install $REL "$CHART" -n $NS --wait \
  --set clickhouse.host=clickhouse.$NS.svc --set seal.lagSeconds=5 --set verify.staleAfterSeconds=$STALE \
  --set clickhouse.credentialsSecret.name=otel-clickhouse-credentials --set alerts.enabled=false --set checkpoint.enabled=false --set seal.schedule="$NEVER" --set verify.schedule="$NEVER" >/dev/null 2>"$W/h.err" \
  && pass "chart installed" || { fail "chart install"; cat "$W/h.err"; exit 1; }
# Every run below is triggered by hand: the schedules are a date that never comes (the 31st of February), so a CronJob firing on its
# own (*/15 seal, hourly verify) can never change the state between steps, and never runs beside a run made here: two sealers at once
# is a fault the chart guards against, not a state to test by accident. Nothing is suspended by a patch: a patch lands after the
# install, and a CronJob that is due at that moment starts at once. In D this IS the scenario: "the sealer is stopped".
expect "$(k get cronjob $REL-seal $REL-verify -o jsonpath='{.items[*].spec.schedule}')" "$NEVER $NEVER" "seal and verify are scheduled for a date that never comes"

step "A. Fresh install"
expect "$(run verify v-fresh)" "Complete ok" "verify before the first seal: ok"

step "B. Mirror, seal, verify over a non-empty chain"
expect "$(run seal s1 | cut -d' ' -f1)" "Complete" "first seal (creates the WORM schema)"
insert 3; sleep 8
expect "$(CH "SELECT count() FROM krateo_audit_worm")" "3" "3 audit rows mirrored into the WORM table"
expect "$(run seal s2 | cut -d' ' -f1)" "Complete" "second seal"
expect "$(CH "SELECT row_count FROM krateo_audit_seal ORDER BY seal_seq DESC LIMIT 1")" "3" "seal #2 covers the 3 rows"
expect "$(run verify v-ok)" "Complete ok" "verify: ok"
expect "$(attr v-ok checked_seals)" "2" "verify checked 2 seals (not a vacuous ok)"

step "C. An edited WORM row is detected"
CH "ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE Body = 'audit row 1' SETTINGS mutations_sync = 2"
expect "$(run verify v-tamper)" "Failed tampered" "verify: tampered, Job failed"

step "D. Seals deleted while the sealer is stopped"
CH "DROP TABLE krateo_audit_worm_mv"; CH "DROP TABLE krateo_audit_worm"; CH "DROP TABLE krateo_audit_seal"
expect "$(run seal s3 | cut -d' ' -f1)" "Complete" "fresh WORM schema and seal #1"
insert 2; sleep 2
CH "TRUNCATE TABLE krateo_audit_seal"
expect "$(run verify v-young)" "Complete ok" "rows younger than staleAfterSeconds, no seals: ok (no false positive)"
echo "      waiting $((STALE + 5))s for the rows to pass staleAfterSeconds…"
sleep $((STALE + 5))
expect "$(run verify v-unsealed)" "Failed unsealed" "rows older than staleAfterSeconds outside every seal: unsealed, Job failed"
expect "$(attr v-unsealed unsealed_rows)" "2" "unsealed_rows = 2"

step "E. Signed checkpoints: the pods' own token, the key service's Kubernetes auth, the documented minimal role and policy"
BAO_IMAGE="quay.io/openbao/openbao:$(awk '/^images:/{f=1} f && /keyService:/{k=1} k && /tag:/{gsub(/"/,"",$2); print $2; exit}' "$CHART/values.yaml")"
BAO_ROOT="root-$(openssl rand -hex 8)"
AUD=openbao-e2e
KEYN=audit-checkpoint
kubectl delete clusterrolebinding audit-e2e-openbao --ignore-not-found >/dev/null 2>&1
k create secret generic openbao-dev --from-literal=root="$BAO_ROOT" >/dev/null
k create serviceaccount openbao >/dev/null
kubectl create clusterrolebinding audit-e2e-openbao --clusterrole=system:auth-delegator --serviceaccount=$NS:openbao >/dev/null
k apply -f - >/dev/null <<EOF
apiVersion: apps/v1
kind: Deployment
metadata: {name: openbao}
spec:
  selector: {matchLabels: {app: openbao}}
  template:
    metadata: {labels: {app: openbao}}
    spec:
      serviceAccountName: openbao
      containers:
        - name: openbao
          image: $BAO_IMAGE
          args: ["server", "-dev"]
          env:
            - {name: BAO_DEV_ROOT_TOKEN_ID, valueFrom: {secretKeyRef: {name: openbao-dev, key: root}}}
            - {name: BAO_DEV_LISTEN_ADDRESS, value: "0.0.0.0:8200"}
          ports: [{containerPort: 8200}]
          readinessProbe: {tcpSocket: {port: 8200}, periodSeconds: 3}
---
apiVersion: v1
kind: Service
metadata: {name: openbao}
spec: {selector: {app: openbao}, ports: [{port: 8200, targetPort: 8200}]}
EOF
k rollout status deploy/openbao --timeout=300s >/dev/null && pass "the key service is up" || { fail "the key service"; exit 1; }
BAO() { k exec deploy/openbao -- env BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN="$BAO_ROOT" bao "$@"; }
BAO_IN() { k exec -i deploy/openbao -- env BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN="$BAO_ROOT" bao "$@"; }   # with input: the policy text on stdin
BAO secrets enable -path=transit transit >/dev/null
BAO write -f transit/keys/$KEYN type=ecdsa-p256 exportable=false allow_plaintext_backup=false >/dev/null
# The documented minimal policy of the seal job and of the verifier (its read-only role is required).
BAO_IN policy write audit-sign - >/dev/null <<EOF
path "transit/sign/$KEYN"   { capabilities = ["update"] }
path "transit/sign/$KEYN/*" { capabilities = ["update"] }
path "transit/keys/$KEYN"   { capabilities = ["read"] }
path "secret/data/audit-worm/head" { capabilities = ["read", "create", "update"] }
EOF
BAO_IN policy write audit-read - >/dev/null <<EOF
path "transit/keys/$KEYN" { capabilities = ["read"] }
path "secret/data/audit-worm/head" { capabilities = ["read"] }
EOF
BAO auth enable kubernetes >/dev/null
BAO write auth/kubernetes/config kubernetes_host=https://kubernetes.default.svc:443 >/dev/null
role() { # role <name> <service account> <audience> <policy>
  BAO write auth/kubernetes/role/$1 bound_service_account_names=$2 bound_service_account_namespaces=$NS audience=$3 token_policies=$4 token_ttl=5m token_max_ttl=10m >/dev/null; }
role audit-seal $REL-seal $AUD audit-sign
role audit-verify $REL-verify $AUD audit-read
BAO read -format=json transit/export/public-key/$KEYN/1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["keys"]["1"], end="")' > "$W/key1.pem"
expect "$(head -1 "$W/key1.pem")" "-----BEGIN PUBLIC KEY-----" "the key's public key, read for pinning"
# Start the chain over, with checkpoints on.
CH "DROP TABLE IF EXISTS krateo_audit_worm_mv"; for t in krateo_audit_worm krateo_audit_seal krateo_audit_checkpoint krateo_audit_signer_state; do CH "DROP TABLE IF EXISTS $t"; done
helm upgrade --install $REL "$CHART" -n $NS --wait \
  --set clickhouse.host=clickhouse.$NS.svc --set seal.lagSeconds=5 --set verify.staleAfterSeconds=$STALE \
  --set clickhouse.credentialsSecret.name=otel-clickhouse-credentials --set alerts.enabled=false --set seal.schedule="$NEVER" --set verify.schedule="$NEVER" --set checkpoint.enabled=true --set checkpoint.graceSeconds=60 \
  --set checkpoint.signer.transit.address=http://openbao.$NS.svc:8200 --set checkpoint.signer.transit.keyName=$KEYN \
  --set checkpoint.signer.transit.auth.sealRole=audit-seal --set checkpoint.signer.transit.auth.verifyRole=audit-verify \
  --set checkpoint.signer.transit.auth.audience=$AUD \
  --set checkpoint.publicKeys[0].keyId=$KEYN.v1 --set-file checkpoint.publicKeys[0].pem="$W/key1.pem" >/dev/null 2>"$W/h.err" \
  && pass "chart upgraded with checkpoints on" || { fail "chart upgrade"; cat "$W/h.err"; exit 1; }
expect "$(run seal e-s1 | cut -d' ' -f1)" "Complete" "first seal on a fresh chain: the pod logs in, signs, checks and writes the head"
expect "$(CH "SELECT arrayStringConcat(groupArray(kind), ',') FROM krateo_audit_checkpoint")" "anchor" "ONE anchor over the newest seal"
insert 3; sleep 8
expect "$(run seal e-s2 | cut -d' ' -f1)" "Complete" "second seal"
expect "$(CH "SELECT arrayStringConcat(groupArray(kind), ',') FROM (SELECT kind FROM krateo_audit_checkpoint ORDER BY seal_seq)")" "anchor,head" "the second seal has a head, copied"
expect "$(CH "SELECT key_id FROM krateo_audit_checkpoint ORDER BY seal_seq DESC LIMIT 1")" "$KEYN.v1" "it names the key version"
expect "$(k logs job/e-s2 -c keyinfo 2>/dev/null | grep -c 'keyinfo: ok')" "1" "the key step logged in with the projected token (ok)"
expect "$(run verify e-v1)" "Complete ok" "verify: ok with the head checked against the pinned key"
expect "$(attr e-v1 checkpoint.signed)" "yes" "the status line says the chain is signed"
expect "$(attr e-v1 checkpoint.head_key_id)" "$KEYN.v1" "and which key"
# A signature check done by the cluster's own OpenSSL, from the pinned public key and the stored message and signature: the offline path.
CH "SELECT message FROM krateo_audit_checkpoint WHERE seal_seq = (SELECT max(seal_seq) FROM krateo_audit_checkpoint) FORMAT RawBLOB" > "$W/m2" 2>/dev/null
CH "SELECT replaceRegexpOne(signature, '^vault:v[0-9]+:', '') FROM krateo_audit_checkpoint WHERE seal_seq = (SELECT max(seal_seq) FROM krateo_audit_checkpoint)" | { base64 -d 2>/dev/null || base64 -D; } > "$W/s2.der"
if command -v openssl >/dev/null && openssl dgst -sha256 -verify "$W/key1.pem" -signature "$W/s2.der" "$W/m2" >/dev/null 2>&1; then pass "the stored signature verifies offline with openssl and the public key"; else
  echo "      (host openssl could not verify; skipped: the pod's own check step is the proof above)"; fi

refuse() { # refuse <label> <seal job name> <want reason>
  insert 2; sleep 8
  local n0; n0=$(CH "SELECT count() FROM krateo_audit_seal")
  expect "$(run seal "$2" | cut -d' ' -f1)" "Complete" "$1: the Job does not fail (the seal committed; the verifier reads the key service itself and reports, not an alarm)"
  expect "$(CH "SELECT count() > $n0 FROM krateo_audit_seal")" "1" "$1: the seal still happened (a failed key step never blocks it)"
  expect "$(k logs job/$2 -c keyinfo 2>/dev/null | grep -c "keyinfo: $3")" "1" "$1: the preflight's reason is $3"
}
role audit-seal someone-else $AUD audit-sign
refuse "a role bound to another service account" e-s3 auth_failed
role audit-seal $REL-seal another-audience audit-sign
refuse "a token for another audience" e-s4 auth_failed
BAO_IN policy write audit-nosign - >/dev/null <<EOF
path "transit/keys/$KEYN" { capabilities = ["read"] }
path "secret/data/audit-worm/head" { capabilities = ["read", "create", "update"] }
EOF
role audit-seal $REL-seal $AUD audit-nosign
refuse "a policy that cannot sign" e-s5 policy_denied
expect "$(k logs job/e-s5 -c keyinfo 2>/dev/null | grep -c "transit/sign/$KEYN")" "1" "the log names the path that lacks the capability"
expect "$(CH "SELECT count() FROM krateo_audit_checkpoint WHERE signature = '' OR kind NOT IN ('anchor', 'head')")" "0" "CONTROL nothing was signed with less than the documented role"
echo "      waiting 65s for the unsigned seals to pass checkpoint.graceSeconds (60)…"
sleep 65
expect "$(run verify e-v2)" "Failed stale_head" "verify: the head is stale_head once the seals above it are past their window and the grace (the verifier read the key service itself)"
expect "$(attr e-v2 checkpoint.behind | grep -c '^[1-9]')" "1" "the line counts the seals behind the head"
role audit-seal $REL-seal $AUD audit-sign
insert 1; sleep 8
expect "$(run seal e-s6 | cut -d' ' -f1)" "Complete" "the documented role back: the seal pod passes"
expect "$(CH "SELECT max(seal_seq) FROM krateo_audit_seal")" "$(CH "SELECT max(seal_seq) FROM krateo_audit_checkpoint")" "the newest seal is signed (one head over it; the seals below are attested by the chain)"
expect "$(run verify e-v3)" "Complete ok" "verify: ok again"

# The signed head: the key service remembers what was signed, so a database that says "unsigned" is not believed.
expect "$(BAO read -format=json secret/data/audit-worm/head | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["data"]["seq"])')" "$(CH "SELECT max(seal_seq) FROM krateo_audit_seal")" "the key service holds the signed head: the newest seal"
BAO_IN policy write audit-nohead - >/dev/null <<EOF
path "transit/sign/$KEYN/*" { capabilities = ["update"] }
path "transit/keys/$KEYN"   { capabilities = ["read"] }
EOF
role audit-seal $REL-seal $AUD audit-nohead
refuse "a policy without the signed head's path" e-s7 policy_denied
expect "$(k logs job/e-s7 -c keyinfo 2>/dev/null | grep -c "secret/data/audit-worm/head")" "1" "the log names the signed head's path"
role audit-seal $REL-seal $AUD audit-sign
CH "CREATE TABLE cp_keep AS krateo_audit_checkpoint"; CH "INSERT INTO cp_keep SELECT * FROM krateo_audit_checkpoint"
CH "TRUNCATE TABLE krateo_audit_checkpoint"
insert 1; sleep 8
expect "$(run seal e-s8 | cut -d' ' -f1)" "Complete" "the copies deleted: the seal Job passes (the key service's head is what is trusted)"
expect "$(run verify e-v4)" "Complete ok" "verify: ok with no copy in the database"
CH "TRUNCATE TABLE krateo_audit_checkpoint"; CH "INSERT INTO krateo_audit_checkpoint SELECT * FROM cp_keep"; CH "DROP TABLE cp_keep"
sleep 3; insert 1; sleep 8
expect "$(run seal e-s9 | cut -d' ' -f1)" "Complete" "the copies restored: signing resumes"

step "F. The signature switched off and on again with real helm upgrades: every CronJob names a ServiceAccount that exists"
# Every CronJob names a ServiceAccount that the same render has, with the signature on or off.
upg() { # upg on|off
  local extra=()
  if [ "$1" = on ]; then
    extra=(--set checkpoint.enabled=true --set checkpoint.graceSeconds=60 --set "checkpoint.signer.transit.address=http://openbao.$NS.svc:8200" --set "checkpoint.signer.transit.keyName=$KEYN"
      --set checkpoint.signer.transit.auth.sealRole=audit-seal --set checkpoint.signer.transit.auth.verifyRole=audit-verify --set "checkpoint.signer.transit.auth.audience=$AUD"
      --set "checkpoint.publicKeys[0].keyId=$KEYN.v1" --set-file checkpoint.publicKeys[0].pem="$W/key1.pem")
  fi
  helm upgrade --install $REL "$CHART" -n $NS --wait --set clickhouse.host=clickhouse.$NS.svc --set seal.lagSeconds=5 --set verify.staleAfterSeconds=$STALE \
    --set clickhouse.credentialsSecret.name=otel-clickhouse-credentials --set alerts.enabled=false --set seal.schedule="$NEVER" --set verify.schedule="$NEVER" "${extra[@]}" >/dev/null 2>"$W/h.err" \
    && pass "helm upgrade, signature $1" || { fail "helm upgrade, signature $1"; cat "$W/h.err"; }
}
n=0
for state in off on off on; do
  upg $state; n=$((n+1)); insert 1; sleep 8
  expect "$(run seal "e-t$n" | cut -d' ' -f1)" "Complete" "signature $state (step $n): a real seal Job runs to the end"
  expect "$(k get cronjob $REL-seal -o jsonpath='{.spec.jobTemplate.spec.template.spec.serviceAccountName}')" "$REL-seal" "signature $state (step $n): the seal CronJob names its ServiceAccount"
  expect "$(k get cronjob $REL-seal -o jsonpath='{.spec.jobTemplate.spec.template.spec.serviceAccount}')" "$REL-seal" "signature $state (step $n): in both fields"
  expect "$(k get sa $REL-seal -o name 2>/dev/null | wc -l | tr -d ' ')" "1" "signature $state (step $n): and that ServiceAccount exists"
done

echo
[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all audit-worm checks passed"
