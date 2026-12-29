#!/usr/bin/env bash
# krateo-store-backup end-to-end on a disposable kind cluster: the chart's real CronJob (its three containers, as the kubelet
# starts them: unprivileged, read-only root, the Secrets by secretKeyRef, the scripts from the ConfigMap) against a real
# ClickHouse and a real S3 server (MinIO). Jobs are triggered by hand from the CronJob.
#
#   usage: KUBECONFIG=<disposable kind cluster> tests/e2e-kind.sh [chart-dir]
#          (the current context must be kind-*; nothing is written otherwise)
#
# Proves:
#   A. install with the Alerts and the NetworkPolicy off (the cluster has neither the Alert CRD nor a policy engine to prove it)
#   B. a Job runs to Complete, logs one krateo.backup.run line with result success, and leaves <prefix>/<set>/<chain>/<id>/metadata.json
#   C. a second Job is an incremental of the first; both are in one chain
#   D. RESTORE of the incremental into a scratch database gives the counts metadata.json holds
#   E. a Job with the wrong object-store keys fails (the Job, not only the line) and logs result failed, and the store is unchanged
#   F. the pod specs that ran carry no key in an argument and the keys are read from the Secrets
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
: "${KUBECONFIG:?point KUBECONFIG at a disposable kind cluster}"
CTX="$(kubectl config current-context 2>/dev/null)"
case "$CTX" in
  kind-*) ;;
  *) echo "refusing: current context '$CTX' is not kind-*"; exit 1 ;;
esac
NS=store-backup-e2e; REL=krateo-store-backup
CH_IMAGE="clickhouse/clickhouse-server:26.10.3.7"
# MinIO upstream no longer publishes images; the same server, built by Chainguard, pinned by digest.
MINIO_IMAGE="cgr.dev/chainguard/minio@sha256:c20251e189233dc49ed79646784d8ffa01ce5571f9a77754d2a53af0447ab904"
# The chart's own two images come from its values (never written down a second time); the ones below are the test's.
CHART_IMAGES=$(python3 - "$CHART" <<'PY'
import sys, yaml
v = yaml.safe_load(open(sys.argv[1] + "/values.yaml"))["image"]
print(" ".join(f"{v[k]['repository']}:{v[k]['tag']}" for k in ("s3cli", "clickhouse")))
PY
)
S3CLI_IMAGE=$(echo "$CHART_IMAGES" | cut -d' ' -f1)
BUCKET=backups
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
export HELM_CONFIG_HOME="$W/helm/config" HELM_CACHE_HOME="$W/helm/cache" HELM_DATA_HOME="$W/helm/data"
k() { kubectl --context "$CTX" -n $NS "$@"; }
FAILS=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; FAILS=$((FAILS+1)); }
# A command's whole output is read into a variable first and judged then: a reader at the end of a pipe that stops at its first match (grep -q) can end the
# command before it, and with pipefail the pipe's result is then the command's, not the reader's.
# seek TEXT ERE: 0 = it is there, 1 = it is not, 2 = there is nothing to judge (an empty output) or grep refused the expression.
seek() { [ -n "$1" ] || return 2; grep -qE -e "$2" <<<"$1"; }
# absent TEXT ERE GOOD BAD: passes only for an output that was read and does not hold the text. planted TEXT ERE WHAT: its control, the same search finds the text where it is.
absent() { seek "$1" "$2"; case $? in 1) pass "$3" ;; 0) fail "$4" ;; *) fail "$3: NOT JUDGED, the output is empty or the expression is wrong" ;; esac; }
planted() { if seek "$1" "$2"; then pass "CONTROL the same search finds $3"; else fail "CONTROL the same search does not find $3"; fi; }
expect() { if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (got '$1', want '$2')"; fi; }
step() { echo; echo "== $* =="; }
CH() { k exec deploy/clickhouse -- clickhouse-client --user admin --password "$CHPW" -q "$1"; }
# preload <image>...: every image the test and the chart use is pulled on the runner (a few tries) and loaded into the node, so a
# slow or refusing registry fails HERE, with its own message, and not as a pod that waits for an image inside the cluster.
preload() {
  local i n plat
  for i in "$@"; do
    for n in 1 2 3 4; do docker image inspect "$i" >/dev/null 2>&1 && break; docker pull -q "$i" >/dev/null && break; echo "pull of $i failed (try $n of 4)"; sleep $((5*n)); done
    docker image inspect "$i" >/dev/null 2>&1 || { echo "FAIL  cannot pull $i"; exit 1; }
    plat=$(docker image inspect -f '{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}' "$i")
    docker save --platform "$plat" -o "$W/img.tar" "$i" && kind load image-archive --name "${CTX#kind-}" "$W/img.tar" >/dev/null || { echo "FAIL  cannot load $i into the cluster"; exit 1; }
    rm -f "$W/img.tar"
  done
}
# diag <job>: what a job that did not end was waiting for (pod phase, container waiting/terminated reason and message, the last 20
# events, the last 40 log lines of every container). Test values only; the generated ones are redacted anyway. To stderr.
diag() {
  {
    echo "--- diagnostics for job $1 ---"
    k get pods -l job-name="$1" -o jsonpath='{range .items[*]}{.metadata.name}{" phase="}{.status.phase}{" reason="}{.status.reason}{" "}{.status.message}{"\n"}{range .status.initContainerStatuses[*]}{"  init "}{.name}{" image="}{.image}{" waiting="}{.state.waiting.reason}{": "}{.state.waiting.message}{" terminated="}{.state.terminated.reason}{" exit="}{.state.terminated.exitCode}{"\n"}{end}{range .status.containerStatuses[*]}{"  "}{.name}{" image="}{.image}{" waiting="}{.state.waiting.reason}{": "}{.state.waiting.message}{" terminated="}{.state.terminated.reason}{" exit="}{.state.terminated.exitCode}{"\n"}{end}{end}' 2>&1
    echo "--- last 20 events ---"; k get events --sort-by=.lastTimestamp 2>&1 | tail -20
    for p in $(k get pods -l job-name="$1" -o name 2>/dev/null); do
      for c in $(k get "$p" -o jsonpath='{.spec.initContainers[*].name} {.spec.containers[*].name}' 2>/dev/null); do
        echo "--- last 40 lines of $p/$c ---"; k logs "$p" -c "$c" --tail=40 2>&1
      done
    done
  } 2>&1 | sed -e "s/$CHPW/***/g" -e "s/$BKPW/***/g" -e "s/$S3KEY/***/g" -e "s/$S3SECRET/***/g" >&2
}
# run <job>: trigger from the CronJob, wait for Complete or Failed, print it. The pod's logs go to $W/<job>.log.
run() {
  k delete job "$1" --ignore-not-found >/dev/null 2>&1
  k create job "$1" --from="cronjob/$REL-audit" >/dev/null
  local c=""
  for _ in $(seq 1 150); do
    c=$(k get job "$1" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\n"}{end}' 2>/dev/null | grep -E '^(Complete|Failed)$' | head -1)
    [ -n "$c" ] && break; sleep 2
  done
  k logs "job/$1" --all-containers --prefix >"$W/$1.log" 2>&1 || true
  { [ -z "$c" ] || [ -n "${SHOW_DIAG:-}" ]; } && diag "$1"
  echo "${c:-Timeout}"
}
line() { grep -o '{"event":"krateo.backup.run".*}' "$W/$1.log" | tail -1; }
field() { line "$1" | sed -n "s/.*\"$2\":\"\{0,1\}\([^\",}]*\).*/\1/p"; }
S3() { k exec pod/s3cli -- aws --endpoint-url http://minio:9000 "$@"; }

step "0. ClickHouse, MinIO and a bucket"
echo "images loaded into the cluster beforehand: $CH_IMAGE $MINIO_IMAGE $CHART_IMAGES"
# The AWS CLI image first, through the one function of these tests that knows its registry's anonymous data limit (lab.py): for that
# refusal only, the same image (same digest) comes from Docker Hub. preload finds it on the runner then and pulls nothing.
python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import lab; lab.ensure_s3cli()' "$(cd "$(dirname "$0")" && pwd)" || { echo "FAIL  cannot get the AWS CLI image"; exit 1; }
preload "$CH_IMAGE" "$MINIO_IMAGE" $CHART_IMAGES
kubectl --context "$CTX" delete ns $NS --ignore-not-found --wait=true >/dev/null 2>&1
kubectl --context "$CTX" create ns $NS >/dev/null
CHPW="$(openssl rand -hex 12)"; BKPW="$(openssl rand -hex 12)"; S3KEY="e2e$(openssl rand -hex 4)"; S3SECRET="$(openssl rand -hex 16)"
k create secret generic admin-credentials --from-literal=password="$CHPW" >/dev/null
k create secret generic minio-root --from-literal=user="$S3KEY" --from-literal=password="$S3SECRET" >/dev/null
k create secret generic backup-s3-keys --from-literal=accessKeyId="$S3KEY" --from-literal=secretAccessKey="$S3SECRET" >/dev/null
k create secret generic backup-clickhouse --from-literal=username=backup_user --from-literal=password="$BKPW" >/dev/null
k apply -f - >/dev/null <<YAML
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
            - {name: CLICKHOUSE_USER, value: admin}
            - {name: CLICKHOUSE_PASSWORD, valueFrom: {secretKeyRef: {name: admin-credentials, key: password}}}
            - {name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}
          ports: [{containerPort: 9000}]
          readinessProbe: {tcpSocket: {port: 9000}, periodSeconds: 3}
---
apiVersion: v1
kind: Service
metadata: {name: clickhouse}
spec: {selector: {app: clickhouse}, ports: [{port: 9000, targetPort: 9000}]}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: minio}
spec:
  selector: {matchLabels: {app: minio}}
  template:
    metadata: {labels: {app: minio}}
    spec:
      containers:
        - name: minio
          image: $MINIO_IMAGE
          args: [server, /data]
          env:
            - {name: MINIO_BROWSER, value: "off"}  # its web console takes a random port, which can be in use
            - {name: MINIO_ROOT_USER, valueFrom: {secretKeyRef: {name: minio-root, key: user}}}
            - {name: MINIO_ROOT_PASSWORD, valueFrom: {secretKeyRef: {name: minio-root, key: password}}}
          ports: [{containerPort: 9000}]
          readinessProbe: {httpGet: {path: /minio/health/ready, port: 9000}, periodSeconds: 3}
          volumeMounts: [{name: data, mountPath: /data}]
      volumes: [{name: data, emptyDir: {}}]
---
apiVersion: v1
kind: Service
metadata: {name: minio}
spec: {selector: {app: minio}, ports: [{port: 9000, targetPort: 9000}]}
---
apiVersion: v1
kind: Pod
metadata: {name: s3cli}
spec:
  containers:
    - name: aws
      image: $S3CLI_IMAGE
      command: [sleep, "3600"]
      env:
        - {name: AWS_ACCESS_KEY_ID, valueFrom: {secretKeyRef: {name: backup-s3-keys, key: accessKeyId}}}
        - {name: AWS_SECRET_ACCESS_KEY, valueFrom: {secretKeyRef: {name: backup-s3-keys, key: secretAccessKey}}}
        - {name: AWS_DEFAULT_REGION, value: us-east-1}
YAML
k rollout status deploy/clickhouse --timeout=300s >/dev/null && k rollout status deploy/minio --timeout=300s >/dev/null && k wait --for=condition=Ready pod/s3cli --timeout=300s >/dev/null \
  && pass "clickhouse, minio and the CLI pod are up" || { fail "services"; exit 1; }
# A ready pod is not a programmed Service address: wait (60 s) until the store answers THROUGH ITS SERVICE NAME, from the CLI pod, and print the last error if it never does.
last=""; up=""
for _ in $(seq 1 30); do
  if last=$(S3 s3api list-buckets 2>&1 >/dev/null); then up=1; break; fi
  sleep 2
done
[ -n "$up" ] || { echo "the object store did not answer through its Service within 60 s: $last" >&2; fail "store service"; exit 1; }
last=""; up=""
for _ in $(seq 1 30); do
  if last=$(CH "SELECT 1" 2>&1 >/dev/null); then up=1; break; fi
  sleep 2
done
[ -n "$up" ] || { echo "ClickHouse did not answer within 60 s: $last" >&2; fail "clickhouse service"; exit 1; }
S3 s3api create-bucket --bucket $BUCKET >/dev/null && pass "bucket created" || { fail "bucket"; exit 1; }
CH "CREATE DATABASE appdb" && CH "CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts" \
  && CH "INSERT INTO appdb.events SELECT now(), number FROM numbers(1000)" && pass "fixture: appdb.events, 1000 rows"
CH "CREATE USER backup_user IDENTIFIED WITH sha256_password BY '$BKPW'" \
  && CH "GRANT BACKUP, SELECT ON appdb.*, READ, WRITE ON S3, SELECT ON system.backups TO backup_user" && pass "the backup user, with the README's grants"

step "A. The chart ($(grep '^version:' "$CHART/Chart.yaml" | awk '{print $2}'))"
helm upgrade --install $REL "$CHART" -n $NS --wait \
  --set s3.endpoint=http://minio:9000 --set s3.bucket=$BUCKET --set s3.prefix=e2e \
  --set credentials.existingSecret.name=backup-s3-keys \
  --set clickhouse.host=clickhouse.$NS.svc --set clickhouse.credentialsSecret.name=backup-clickhouse --set clickhouse.user= \
  --set alerting.enabled=false --set networkPolicy.enabled=false --set pollSeconds=2 \
  --set 'sets[0].name=audit' --set 'sets[0].databases[0]=appdb' --set 'sets[0].schedule=0 3 * * *' \
  --set 'sets[0].mode=incremental' --set 'sets[0].retentionDays=30' >/dev/null 2>"$W/h.err" \
  && pass "chart installed" || { fail "chart install"; cat "$W/h.err"; exit 1; }
k patch cronjob "$REL-audit" -p '{"spec":{"suspend":true}}' >/dev/null
expect "$(k get cronjob $REL-audit -o jsonpath='{.spec.concurrencyPolicy}')" "Forbid" "concurrencyPolicy Forbid"

step "B. A first run: a full backup"
expect "$(run b1)" "Complete" "the Job completes"
expect "$(field b1 result)" "success" "the line says success"
expect "$(field b1 kind)" "full" "and kind full"
ID1="$(field b1 backup_id)"
expect "$(S3 s3api list-objects-v2 --bucket $BUCKET --prefix "e2e/audit/$ID1/$ID1/metadata.json" --query 'length(Contents)' --output text)" "1" "metadata.json is at <prefix>/<set>/<chain>/<id>/"

step "C. A second run: an incremental on the full"
CH "INSERT INTO appdb.events SELECT now(), number FROM numbers(500)"
expect "$(run b2)" "Complete" "the Job completes"
expect "$(field b2 kind)" "incremental" "kind incremental"
ID2="$(field b2 backup_id)"
expect "$(S3 s3 cp "s3://$BUCKET/e2e/audit/$ID1/$ID2/metadata.json" - | sed -n 's/.*"base": *"\([^"]*\)".*/\1/p')" "$ID1" "its base is the full, in the full's chain"

step "D. RESTORE of the incremental into a scratch database"
CH "CREATE DATABASE scratch"
CH "RESTORE DATABASE appdb AS scratch FROM S3('http://minio:9000/$BUCKET/e2e/audit/$ID1/$ID2', '$S3KEY', '$S3SECRET')" >/dev/null && pass "RESTORE ran"
expect "$(CH "SELECT count() FROM scratch.events")" "1500" "the restored count equals metadata.json's rows_after (1500)"

step "E. The wrong object-store keys"
k create secret generic wrong-s3-keys --from-literal=accessKeyId=wrong --from-literal=secretAccessKey=wrongwrongwrongwrong >/dev/null
BEFORE="$(S3 s3api list-objects-v2 --bucket $BUCKET --query 'length(Contents)' --output text)"
helm upgrade $REL "$CHART" -n $NS --reuse-values --set credentials.existingSecret.name=wrong-s3-keys >/dev/null 2>&1
k patch cronjob "$REL-audit" -p '{"spec":{"suspend":true}}' >/dev/null
expect "$(run b3)" "Failed" "the Job FAILS (not only the line)"
expect "$(field b3 result)" "failed" "the line says failed"
expect "$(field b3 reason)" "store_credentials" "with the reason store_credentials"
expect "$(S3 s3api list-objects-v2 --bucket $BUCKET --query 'length(Contents)' --output text)" "$BEFORE" "and the store is unchanged"

step "F. No key in an argument"
# Both keys of the runs above: the right one, and the wrong one of step E, which is what the CronJob points to now. An object that was read names its secretKeyRef: a list with
# no pod in it is an output too, and says nothing about a pod.
KEYS="$S3SECRET|wrongwrongwrongwrong"
no_key() { # NAME GOOD BAD GET-ARGUMENTS...
  local name="$1" good="$2" bad="$3" json; shift 3
  json=$(k get "$@" -o json) || { fail "$good: NOT JUDGED, $name could not be read"; return; }
  seek "$json" '"secretKeyRef"' || { fail "$good: NOT JUDGED, $name has no secretKeyRef"; return; }
  absent "$json" "$KEYS" "$good" "$bad"
  planted "${json/\"secretKeyRef\"/\"$S3SECRET\"}" "$KEYS" "a key written into $name"
}
no_key "the CronJob" "the CronJob object holds no secret key (by secretKeyRef only)" "the CronJob holds the secret key" cronjob "$REL-audit"
no_key "the pods" "no pod spec holds the secret key" "a pod holds the secret key in its spec" pod -l krateo.io/backup-set=audit

echo
[ "$FAILS" -gt 0 ] && { echo "$FAILS check(s) failed"; exit 1; }
echo "all store-backup checks passed"
