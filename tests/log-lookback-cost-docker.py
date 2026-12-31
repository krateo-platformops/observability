#!/usr/bin/env python3
"""The look-back log alerts read a whole day of otel_logs every 15 minutes: what do they cost, with and without the text index?

sre-gateway-config-rejected, sre-gateway-config-skipped, sre-alert-refused and sre-audit-export-failing (its authn lines and its
24-hour dropped-records line) hold a look-back over otel_logs. Each one puts a cheap hasAllTokens(lower(Body), [...]) condition in
front of its exact JSON condition, so ClickHouse's text index idx_lower_body (the real table has it:
charts/krateo-observability/files/clickhouse-schema.yaml) skips the granules that cannot hold the line.

1. Table: the real otel_logs DDL from the schema file, filled with --rows (default 5,000,000) log rows of about 350 bytes over the
   last 24 hours, 40 services, with a few dozen rows of each wanted message and some near-misses.
2. For each of the four alerts: the rendered where, and the same where with the token conditions taken out ("before"). Both are
   run as SELECT <where>; read_rows, read_bytes, duration and memory come from system.query_log. EXPECTED: the same answer, and
   the "after" run reads less than 5 percent of the "before" bytes.
3. EXPLAIN indexes = 1 on the three single-message alerts names idx_lower_body (printed in full).
4. The rule the CI check hack/check-alert-thresholds.py keeps: every default alert with INTERVAL 86400 on otel_logs carries a
   hasAllTokens or hasToken condition.

Run: python3 tests/log-lookback-cost-docker.py [repo-root] [--rows N]
Needs docker and helm. Exit 0 = every expectation held. The numbers are printed so they can be quoted.
"""
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
CHART = "charts/krateo-observability"
NAMES = ["sre-gateway-config-rejected", "sre-gateway-config-skipped", "sre-alert-refused", "sre-audit-export-failing"]
TOK = re.compile(r"\(hasAllTokens\(lower\(Body\), \[[^\]]*\]\)(?: OR hasAllTokens\(lower\(Body\), \[[^\]]*\]\))*\) AND ")
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    FAILS += not ok


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None, params=None):
    p = dict(params or {})
    if data is not None:
        p["query"] = sql
    req = urllib.request.Request(f"http://127.0.0.1:{port}/?{urllib.parse.urlencode(p)}", data=(data if data is not None else sql).encode())
    try:
        return urllib.request.urlopen(req, timeout=1800).read().decode()
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode()[:600])


def rendered(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", "krateo-system"], check=True, capture_output=True, text=True).stdout
    return {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert"}


def ddl(root):
    # the statement the schema Job runs: rendered from the chart (the file holds Go placeholders for the TTL and the dedup window)
    from chart_schema import collector_schema
    data = collector_schema(root)
    q = next(v for k, v in data.items() if k.endswith("-table-otel_logs.sql"))
    gauge = next(v for k, v in data.items() if k.endswith("-table-otel_metrics_gauge.sql"))   # sre-audit-export-failing asks it which pods are gone; empty here
    return [x.replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE") for x in (q, gauge)]


def fill(port, rows):
    msgs = ["Reconciling object", "Observed generation unchanged", "Starting EventSource", "Successfully reconciled", "requeue after 30s",
            "Starting workers", "Resolved reference", "sync finished", "watch re-established", "applying patch", "cache synced",
            "leader lease renewed", "rendering template", "composition ready", "waiting for dependencies", "status updated",
            "Reconciler error", "retrying after backoff", "listing resources", "garbage collection finished"]
    arr = "[" + ",".join("'" + m + "'" for m in msgs) + "]"
    ch(port, f"""INSERT INTO otel_logs (Timestamp, SeverityText, SeverityNumber, ServiceName, Body, ResourceAttributes)
SELECT ts, 'INFO', 9, concat('svc-', toString(number % 40)),
  concat('{{"timestamp":"', toString(ts), '","level":"info","msg":"', msg, '","controller":"compositiondefinition","namespace":"ns-',
    toString(number % 50), '","name":"obj-', hex(cityHash64(number)), '","reconcileID":"', lower(hex(cityHash64(number, 1))),
    '","duration_ms":', toString(number % 977), ',"detail":"', lower(hex(cityHash64(number, 2))), lower(hex(cityHash64(number, 3))),
    lower(hex(cityHash64(number, 4))), lower(hex(cityHash64(number, 5))), lower(hex(cityHash64(number, 6))), '","pod":"pod-', toString(number % 200), '"}}'),
  map('k8s.namespace.name', concat('ns-', toString(number % 50)), 'telemetry.source', '', 'k8s.pod.name', concat('pod-', toString(number % 200)))
FROM (SELECT number, now64(9) - toIntervalMillisecond(intDiv(number * 86000000, {rows})) AS ts,
        {arr}[(number % {len(msgs)}) + 1] AS msg FROM numbers({rows}))
SETTINGS max_insert_threads = 4, max_block_size = 100000""")
    wanted = [("ADS: ACK ERROR", "svc-1", {}), ("ADS: CONFIG WARNING", "svc-2", {"message": [{"key": "policy/krateo-system/x", "warn": "skipped: not supported"}]}),
              ("[reconciler] Alert krateo-system/x refused: threshold 0 above is true for every window", "alert-provider-1a2b3c", {}),
              ("audit records are not reaching the OTLP endpoint", "core-provider-9z", {}),
              ("OTLP export failed", "authn", {"signal": "audit", "recordsLost": 5}),
              ("audit records dropped: the export queue was full", "authn", {"recordsDropped": 3}),
              ("otel export/sdk error", "svc-4", {"err": 'Post "http://collector.example:4318/v1/logs": connection refused'}),
              ("audit records were not delivered before the process exited", "core-provider", {"notDelivered": 3})]
    plain = json.loads((pathlib.Path(__file__).resolve().parent / "fixtures/rest-controller-export-lines.jsonl").read_text().splitlines()[0])
    # "ADS: CONFIG WARNING" without a policy, backend or route key is a near miss too (0.1.117: a listener whose certificate is not there yet does not count).
    near = ["ADS: CONFIG WARNING", "ADS: ACK", "ADS: CONFIG", "[reconciler] synced Alert krateo-system/x -> hyperdx 1 (OK)", "audit records written",
            "OTLP export started", "queue was full for traces"]
    out = []
    for k in range(3):
        for msg, svc, f in wanted + [(n, "svc-3", {}) for n in near]:
            body = json.dumps({"timestamp": "2026-01-01T00:00:00Z", "level": "info", "msg": msg, **f})
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 60 * (len(out) % 600 + 1))) + ".000000"
            out.append({"Timestamp": ts, "ServiceName": svc, "Body": body,
                        "ResourceAttributes": {"telemetry.source": "", "k8s.namespace.name": "krateo-system", "k8s.container.name": svc}, "SeverityText": ""})
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 60 * (len(out) % 600 + 1))) + ".000000"
        out.append({"Timestamp": ts, "ServiceName": "svc-5", "Body": plain["line"], "SeverityText": "",
                    "ResourceAttributes": {"telemetry.source": "", "k8s.namespace.name": "krateo-system", "k8s.container.name": "svc-5", "container.image.name": plain["image"]}})
    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in out))
    ch(port, "OPTIMIZE TABLE otel_logs FINAL")


def measure(port, label, sql):
    qid = f"cost-{label}-{time.time_ns()}"
    ans = ch(port, f"SELECT ({sql}) AS v FORMAT TSV", params={"query_id": qid}).strip()
    ch(port, "SYSTEM FLUSH LOGS")
    r = ch(port, f"SELECT read_rows, read_bytes, query_duration_ms, memory_usage FROM system.query_log "
                 f"WHERE query_id = '{qid}' AND type = 'QueryFinish' FORMAT TSV").strip().split("\t")
    return ans, [int(x) for x in r]


def main():
    argv = sys.argv[1:]
    rows = 5_000_000
    if "--rows" in argv:
        i = argv.index("--rows")
        rows = int(argv[i + 1])
        del argv[i:i + 2]
    root = pathlib.Path(argv[0] if argv else ".").resolve()
    specs = rendered(root)
    for n in NAMES:
        check(n in specs, f"{n} renders in the default set")
        if n in specs:
            check(len(TOK.findall(specs[n]["where"])) >= 1, f"{n}: the where carries a hasAllTokens condition in front of the JSON one")
    for n, sp in specs.items():
        w = sp.get("where", "")
        if "otel_logs" in w and "INTERVAL 86400" in w:
            check("hasAllTokens" in w or "hasToken" in w, f"{n}: reads a day of otel_logs and uses the text index")
    port = free_port()
    name = f"lookback-cost-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE],
                   check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if ch(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        time.sleep(3)
        for statement in ddl(root):
            ch(port, statement)
        t0 = time.time()
        fill(port, rows)
        total = int(ch(port, "SELECT count() FROM otel_logs").strip())
        size = ch(port, "SELECT formatReadableSize(sum(bytes_on_disk)), formatReadableSize(sum(data_uncompressed_bytes)) FROM system.parts "
                        "WHERE table = 'otel_logs' AND active FORMAT TSV").strip()
        print(f"table: {total} rows, on disk / uncompressed: {size}, built in {time.time() - t0:.0f} s")
        check(total >= rows, f"the table holds {total} rows")
        print(f"\n{'alert':30} {'':6} {'read_rows':>10} {'read_bytes':>12} {'ms':>6} {'memory':>11}  answer")
        for n in NAMES:
            if n not in specs:
                continue
            after_sql = specs[n]["where"]
            before_sql = TOK.sub("", after_sql)
            check(before_sql != after_sql, f"{n}: the 'before' where differs (the token conditions were taken out)")
            for _ in range(2):  # the second run is the one that counts (page cache warm)
                b_ans, b = measure(port, n + "-before", before_sql)
                a_ans, a = measure(port, n + "-after", after_sql)
            for lab, ans, m in (("before", b_ans, b), ("after", a_ans, a)):
                print(f"{n:30} {lab:6} {m[0]:>10} {m[1]:>12} {m[2]:>6} {m[3]:>11}  {ans}")
            check(a_ans == b_ans == "1", f"{n}: the same answer with and without the tokens (fires: {a_ans} / {b_ans})")
            check(b[0] > rows * 0.5, f"{n}: the 'before' run really reads the day ({b[0]} rows)")
            ratio = a[1] / max(b[1], 1)
            check(ratio < 0.05, f"{n}: the 'after' run reads {a[1]} of {b[1]} bytes = {ratio * 100:.2f} percent (limit 5)")
        for n in NAMES[:3]:
            if n not in specs:
                continue
            m = re.match(r"^\(SELECT count\(\) FROM otel_logs WHERE (.*) AND Timestamp >= now\(\) - INTERVAL 86400 SECOND\) > 0$", specs[n]["where"])
            if not m:
                check(False, f"{n}: the where has the expected shape for EXPLAIN")
                continue
            ex = ch(port, f"EXPLAIN indexes = 1 SELECT count() FROM otel_logs WHERE {m.group(1)} AND Timestamp >= now() - INTERVAL 86400 SECOND")
            print(f"--- EXPLAIN indexes = 1, {n}\n{ex}")
            g = re.search(r"idx_lower_body.*?Granules: (\d+)/(\d+)", ex, re.S)
            print(f"{n}: EXPLAIN idx_lower_body granules {g.group(1) + '/' + g.group(2) if g else 'not used'}")
            # The text index is read directly (the matching rows come from the index, not from a granule scan), so what EXPLAIN calls
            # granules may stay whole while the rows read fall: the index must be named, and the rows read must be a small part.
            check("idx_lower_body" in ex, f"{n}: EXPLAIN names idx_lower_body")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
