#!/usr/bin/env bash
# What the verifier's full pass costs as the table grows. Generated rows (about 500 bytes each) in the WORM table with a consistent chain of seals, 1000 rows a seal,
# then the two table-wide statements verify.sh runs every time (verify-chain.sql, and the row-hash recomputation) with the server's query log read for each:
# rows read, bytes read, duration and peak memory. It prints a table and asserts only that every size produced a log line; the numbers are for the person
# who chooses the batch size, not a pass criterion. Run in CI only.
#
#   usage: tests/verifier-cost.sh [chart-dir] [sizes, default "1000000 2000000 4000000"]
set -uo pipefail
CHART="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
SIZES="${2:-1000000 2000000 4000000}"
IMAGE="$(awk '/^image:/{f=1} f&&/repository:/{r=$2} f&&/tag:/{gsub(/"/,"",$2); print r":"$2; exit}' "$CHART/values.yaml")"
NAME="audit-cost-$$"
PER_SEAL=1000
W="$(mktemp -d)"
trap 'docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$W"' EXIT
FAILS=0

mkdir -p "$W/scripts"
helm template t "$CHART" --set seal.lagSeconds=0 --show-only templates/configmap-scripts.yaml > "$W/cm.yaml"
python3 - "$W" <<'PY'
import re, sys, yaml
w = sys.argv[1]
data = yaml.safe_load(open(f"{w}/cm.yaml"))["data"]
for name, body in data.items():
    open(f"{w}/scripts/{name}", "w").write(body)
m = re.search(r"(lower\(hex\(SHA256\(concat\(.*?\)\)\)\)) AS row_hash", data["schema.sql"], re.S)
open(f"{w}/rowhash.sql", "w").write(re.sub(r"\s+", " ", m.group(1)))
PY
docker run -d --name "$NAME" -e CLICKHOUSE_USER=e2e -e CLICKHOUSE_PASSWORD=e2e -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 -v "$W/scripts:/scripts:ro" "$IMAGE" >/dev/null
CH() { docker exec -i "$NAME" clickhouse-client --user e2e --password e2e "$@"; }
for _ in $(seq 1 60); do CH -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
CH -q "SELECT 1" >/dev/null || { echo "FAIL  the server did not answer"; docker logs --tail 20 "$NAME"; exit 1; }

echo "== the machine and the server's limits =="
free -m | head -2
CH -q "SELECT name, value FROM system.settings WHERE name IN ('max_memory_usage', 'max_threads', 'max_bytes_before_external_group_by') FORMAT TSV"
CH -q "SELECT formatReadableSize(value) FROM system.asynchronous_metrics WHERE metric = 'OSMemoryTotal'"
nproc

CH -q "CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp"
docker exec -e CH_HOST=127.0.0.1 -e CH_PORT=9000 -e CH_DB=default -e CH_USER=e2e -e CH_PASSWORD=e2e -e LAG_SECONDS=0 "$NAME" sh /scripts/seal.sh >/dev/null 2>&1 || { echo "FAIL  seal.sh (creating the schema)"; FAILS=1; }
ROWHASH=$(cat "$W/rowhash.sql")
BASE=1767225600000000000   # 2026-01-01STARTED0:00:00Z in ns

for N in $SIZES; do
  echo "== $N rows =="
  CH -q "TRUNCATE TABLE krateo_audit_worm"; CH -q "TRUNCATE TABLE krateo_audit_seal"
  STARTED=$(date +%s)
  # one row a millisecond; row i belongs to window i/PER_SEAL, whose bounds are (start, end] in whole milliseconds
  for part in $(seq 0 $(( (N / 1000000) + (N % 1000000 > 0 ? 1 : 0) - 1 ))); do
    CH -q "INSERT INTO krateo_audit_worm SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, $ROWHASH AS row_hash FROM (
             SELECT fromUnixTimestamp64Nano(toInt64($BASE + (number + 1) * 1000000)) AS ingested_at, fromUnixTimestamp64Nano(toInt64($BASE + (number + 1) * 1000000)) AS Timestamp,
                    lower(hex(rand64())) AS TraceId, lower(hex(rand64())) AS SpanId, 'INFO' AS SeverityText, 'audit' AS ServiceName,
                    concat('audit event ', toString(number), ' ', lower(hex(rand64())), ' ', lower(hex(rand64())), ' ', lower(hex(rand64())), ' payload ', repeat('x', 120)) AS Body,
                    map('k8s.namespace.name', 'ns-a', 'service.name', 'audit', 'k8s.pod.name', concat('pod-', toString(number % 50)), 'host.name', 'node-1', 'cloud.region', 'region-1') AS ResourceAttributes,
                    map('user', concat('user-', toString(number % 200)), 'verb', 'get', 'resource', 'pods', 'code', '200', 'trace', lower(hex(rand64()))) AS LogAttributes
             FROM numbers($((part * 1000000)), $(( N - part * 1000000 < 1000000 ? N - part * 1000000 : 1000000 ))))"
  done
  SEALS=$(( N / PER_SEAL ))
  CH -q "SELECT intDiv(i, $PER_SEAL) + 1 AS k, lower(hex(SHA256(arrayStringConcat(arraySort(groupArray(row_hash)), '')))) FROM (SELECT row_hash, toInt64(intDiv(toUnixTimestamp64Nano(ingested_at) - $BASE, 1000000)) - 1 AS i FROM krateo_audit_worm) GROUP BY k ORDER BY k FORMAT TSV" > "$W/segs.tsv"
  python3 - "$W" "$BASE" "$PER_SEAL" <<'PY'
import hashlib, sys
w, base, per = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
prev = hashlib.sha256(b"krateo-audit-genesis").hexdigest()
out = open(f"{w}/seals.tsv", "w")
for line in open(f"{w}/segs.tsv"):
    k, seg = line.split()
    k = int(k)
    seal = hashlib.sha256((seg + prev).encode()).hexdigest()
    ws, we = base + (k - 1) * per * 1000000, base + k * per * 1000000
    out.write(f"{k}\t{ws}\t{we}\t{per}\t{seg}\t{prev}\t{seal}\n")
    prev = seal
PY
  CH -q "INSERT INTO krateo_audit_seal SELECT seq, fromUnixTimestamp64Nano(ws), fromUnixTimestamp64Nano(we), rc, seg, prev, seal, fromUnixTimestamp64Nano(we) FROM input('seq UInt64, ws Int64, we Int64, rc UInt64, seg String, prev String, seal String') FORMAT TSV" < "$W/seals.tsv"
  echo "generated $N rows and $(CH -q 'SELECT count() FROM krateo_audit_seal') seals in $(( $(date +%s) - STARTED )) s; table $(CH -q "SELECT formatReadableSize(sum(data_uncompressed_bytes)) FROM system.columns WHERE table = 'krateo_audit_worm'") uncompressed"
  CHAIN=$(CH --log_comment="vcost-$N-chain" --queries-file "$W/scripts/verify-chain.sql" 2>&1); echo "verify-chain.sql: $(echo "$CHAIN" | cut -c1-200)"
  MM=$(CH --log_comment="vcost-$N-rowhash" -q "SELECT countIf(row_hash != $ROWHASH) FROM krateo_audit_worm" 2>&1); echo "row-hash mismatches: $(echo "$MM" | cut -c1-200)"
  # the chain must be clean, or the measurement is of a failing path
  case "$CHAIN" in "$SEALS|$SEALS|"*"|0|"*) ;; *) echo "FAIL  the generated chain does not verify at $N rows"; FAILS=$((FAILS + 1)) ;; esac
done

CH -q "SYSTEM FLUSH LOGS"
echo "== the server's own account of each statement (system.query_log) =="
CH -q "SELECT replaceRegexpOne(log_comment, '^vcost-', '') AS statement, type, read_rows, formatReadableSize(read_bytes) AS bytes_read, query_duration_ms AS ms, formatReadableSize(memory_usage) AS peak_memory, memory_usage AS peak_bytes, exception_code
       FROM system.query_log WHERE log_comment LIKE 'vcost-%' AND type != 'QueryStart' ORDER BY event_time FORMAT PrettyCompactMonoBlock" | tee "$W/table.txt"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then { echo '### verifier cost'; echo '```'; cat "$W/table.txt"; echo '```'; } >> "$GITHUB_STEP_SUMMARY"; fi
for N in $SIZES; do
  c=$(CH -q "SELECT count() FROM system.query_log WHERE log_comment IN ('vcost-$N-chain', 'vcost-$N-rowhash') AND type != 'QueryStart'")
  [ "$c" = "2" ] || { echo "FAIL  $N rows: $c statements in the query log, wanted 2"; FAILS=$((FAILS + 1)); }
done
echo "$FAILS failed"
exit $((FAILS > 0))
