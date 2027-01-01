#!/usr/bin/env python3
"""krateo-portal-rollup, end to end in a throwaway ClickHouse of the version a production cluster runs.

What it runs: the chart's own rendered scripts (helm template), its real apply.sh, as the
`portal_rollup` user with the grants krateo-observability ships for it; the collectors' inserts as a user
with exactly `otel_writer`'s grants; the portal's reads as `snowplow_reader` with its grants. The
source tables are created from the exporter's DDL (tests/fixtures/otel_logs.sql,
charts/krateo-slo-rollup/tests/otel-metrics-tables.sql) minus their TTL, in two databases: one with
TimeUnix/StartTimeUnix as DateTime (what the exporter 0.158.0 creates) and one as DateTime64(9).

The timeline (so the cutover seam is exercised, not assumed):
  1. old rows (event time up to now) are inserted, then apply.sh runs: tables, views, cutover C
  2. "late" rows (event time before C) and "live" rows (at or after C), including rows exactly at C-1s,
     C and C+1s, are inserted by the collectors' user, in several blocks
  3. once the server clock has passed C, apply.sh runs again: the backfill
  4. every portal stage is run in its ORIGINAL text (the RESTActions of the portal chart, decoded) and in
     the replacement statement of docs/portal-rollups.md, for every range, for several now() (now() is
     replaced by a fixed instant in both texts, so the two see the same window), and the results are
     compared: identical.
Then: a repeat run changes nothing; a half-done backfill (extra rows, state reset) is repaired; a dropped
view is recreated with a new cutover and the rollup is still exact; the grants are the ones needed.

Negative controls: the "no source arm" variant of docs/portal-rollups.md differs from the original by
exactly the rows between the start of the edge minute and the edge; a replacement with a mutated edge
is caught.

Run: python3 tests/portal-rollups-docker.py [repo-root]     Exit 0 = every expectation held.
"""
import datetime as dt
import json
import pathlib
import random
import re
import socket
import subprocess
import sys
import tempfile
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster
ADMIN, ADMIN_PW = "admin", "admin-pw"
PW = "test-pw"
fails = 0


BULK = {"n": 0, "nonempty": {}}


def check(ok, msg, quiet=False):
    global fails
    if quiet:
        BULK["n"] += 1
    if not quiet or not ok:
        print(("PASS  " if ok else "FAIL  ") + msg)
    if not ok:
        fails += 1
    return ok


# ---------------------------------------------------------------------------------------------
# The ORIGINAL stages: the statements of the portal chart's RESTActions (obs-error-log-digest,
# obs-resource-usage-series, obs-log-stream, obs-reconcile-perf), URL-decoded, with the jq's
# substitutions as {placeholders}.
MSG = "substring(coalesce(nullIf(JSONExtractString(Body,'msg'),''), nullIf(Body,''), 'unlabeled error'),1,160)"
ORIG = {
    "digest": f"SELECT ServiceName AS service, {MSG} AS msg, count() AS occurrences, "
              "formatDateTime(max(Timestamp), '%Y-%m-%dT%H:%i:%SZ') AS last_ts FROM otel_logs "
              "WHERE lower(JSONExtractString(Body,'level'))='error' AND TimestampTime > now() - INTERVAL {iv} "
              "GROUP BY service, msg ORDER BY occurrences DESC LIMIT {digest_limit} FORMAT JSON",
    "tot": f"SELECT count() AS total, uniqExact((ServiceName, {MSG})) AS distinct_problems FROM otel_logs "
           "WHERE lower(JSONExtractString(Body,'level'))='error' AND TimestampTime > now() - INTERVAL {iv} FORMAT JSON",
    "usage": "SELECT toUnixTimestamp(t) AS ts, round(avgIf(v, m='cpu'), 2) AS cpu_cores, "
             "round(avgIf(v, m='mem')/1073741824, 2) AS mem_gib FROM ( SELECT t, s, m, sum(v) AS v FROM ( "
             "SELECT toStartOfInterval(TimeUnix, INTERVAL {bk}) AS t, toStartOfMinute(TimeUnix) AS s, "
             "ResourceAttributes['k8s.namespace.name'] AS ns, ResourceAttributes['k8s.pod.name'] AS pod, "
             "multiIf(MetricName='k8s.pod.cpu.usage','cpu','mem') AS m, avg(Value) AS v FROM otel_metrics_gauge "
             "WHERE MetricName IN ('k8s.pod.cpu.usage','k8s.pod.memory.working_set') "
             "AND TimeUnix >= toStartOfInterval(now() - INTERVAL {iv}, INTERVAL {bk}) GROUP BY t, s, ns, pod, m ) "
             "GROUP BY t, s, m ) GROUP BY ts ORDER BY ts FORMAT JSON",
    "stream": "SELECT formatDateTime(Timestamp,'%Y-%m-%dT%H:%i:%SZ') AS ts, ServiceName AS svc, "
              "upper(JSONExtractString(Body,'level')) AS lvl, substring(JSONExtractString(Body,'msg'),1,120) AS msg "
              "FROM otel_logs WHERE (lower(JSONExtractString(Body,'level'))='error' OR "
              "(lower(JSONExtractString(Body,'level'))='warn' AND ServiceName!='snowplow')) "
              "AND TimestampTime > now()-INTERVAL {iv}{svc_cond} ORDER BY Timestamp DESC LIMIT {lim} FORMAT JSON",
    "phases": "SELECT metric, round(sum(dsum)/nullif(sum(dcount),0)*1000, 0) AS mean_ms, sum(dcount) AS samples FROM ( "
              "SELECT MetricName AS metric, ResourceAttributes['service.instance.id'] AS sid, "
              "ResourceAttributes['krateo.io/composition-gvr'] AS gvr, Attributes['krateo.composition.gvr'] AS pgvr, "
              "StartTimeUnix AS st, max(Sum) - if(any(StartTimeUnix) > now() - INTERVAL {iv}, 0, min(Sum)) AS dsum, "
              "max(Count) - if(any(StartTimeUnix) > now() - INTERVAL {iv}, 0, min(Count)) AS dcount "
              "FROM otel_metrics_histogram WHERE MetricName IN ('unstructured_runtime.reconcile.queue.wait.duration_seconds',"
              "'unstructured_runtime.reconcile.get.duration_seconds','composition_rbac_generation_duration_seconds',"
              "'composition_rbac_apply_duration_seconds') AND TimeUnix > now() - INTERVAL {iv} "
              "GROUP BY metric, sid, gvr, pgvr, st ) GROUP BY metric FORMAT JSON",
}
ORIG_SVC = ("ServiceName IN (SELECT ServiceName FROM otel_logs WHERE ServiceName='{svc}' OR "
            "startsWith('{svc}',concat(ServiceName,'-')) GROUP BY ServiceName ORDER BY length(ServiceName) DESC LIMIT 1)")
NEW_SVC = ORIG_SVC.replace("FROM otel_logs", "FROM krateo_portal_log_services")

# Ranges each stage accepts in the portal's jq (usage: bucket per range; the 6h chip exists on usage and phases).
RANGES = {
    "digest": [("1h", "1 HOUR"), ("24h", "24 HOUR"), ("7d", "7 DAY")],
    "tot": [("1h", "1 HOUR"), ("24h", "24 HOUR"), ("7d", "7 DAY")],
    "stream": [("1h", "1 HOUR"), ("24h", "24 HOUR"), ("7d", "7 DAY")],
    "phases": [("1h", "1 HOUR"), ("6h", "6 HOUR"), ("24h", "24 HOUR"), ("7d", "7 DAY")],
    "usage": [("1h", ("1 HOUR", "2 MINUTE")), ("6h", ("6 HOUR", "15 MINUTE")),
              ("24h", ("24 HOUR", "1 HOUR")), ("7d", ("7 DAY", "6 HOUR"))],
}


def statements(root):
    text = (root / "docs/portal-rollups.md").read_text()
    out = dict(re.findall(r"<!-- stage: (\w+) -->\n```sql\n(.*?)```", text, re.S))
    return out


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


class CH:
    def __init__(self, name):
        self.name = name

    def run(self, sql="", user=ADMIN, pw=ADMIN_PW, db="default", stdin=None, settings=(), check_rc=True):
        cmd = ["docker", "exec", *(["-i"] if stdin is not None else []), self.name, "clickhouse-client", "--user", user, "--password", pw,
               "--database", db, "--history_file=/dev/null", *settings]
        if sql:
            cmd += ["-q", sql]
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
        if check_rc and r.returncode != 0:
            raise RuntimeError(f"clickhouse-client failed ({user}): {r.stderr.strip()[:600]}\n{sql[:300]}")
        return r

    def q(self, sql, **kw):
        return self.run(sql, **kw).stdout.strip()

    def rows(self, table, rows, user=ADMIN, pw=ADMIN_PW, db="default"):
        data = "\n".join(json.dumps(r) for r in rows) + "\n"
        self.run(f"INSERT INTO {table} SETTINGS date_time_input_format='best_effort' FORMAT JSONEachRow",
                 user=user, pw=pw, db=db, stdin=data)


def fmt(ts, nanos=0):
    s = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return f"{s}.{nanos:09d}"


# ---------------------------------------------------------------------------------------------
# Fixture rows. All values that get summed are exactly representable (dyadic), so the order in which
# ClickHouse adds them cannot change a result.
SERVICES = ["snowplow", "installer", "kagent", "core-provider", "cdc", "foo", "foo-bar", "foo-bar-baz", "tiefam"]


def log_row(ts, nanos, svc, body):
    return {"Timestamp": fmt(ts, nanos), "ServiceName": svc, "Body": body}


def jbody(level, msg=None, extra=None):
    d = {"level": level}
    if msg is not None:
        d["msg"] = msg
    if extra:
        d.update(extra)
    return json.dumps(d, ensure_ascii=False)


LONG = "x" * 150
MSGS = {
    "installer": ["pull failed", "reconcile error", "é" * 100, LONG + "abcdefgh-one", LONG + "abcdefgh-two", "tls: bad cert"],
    "kagent": ["agent crashed", "model 400", "ünïcode ✓ message " * 12],
    "core-provider": ["crd conflict", "helm timeout"],
    "cdc": ["observe failed", "apply failed", "get failed"],
    "foo": ["foo broke"],
    "foo-bar": ["bar broke", "bar slow"],
    "foo-bar-baz": ["baz broke"],
    "snowplow": ["jq eval failed", "dial refused"],
}


def gen_logs(rng, t0, span_days=7, scale=1):
    """Random error/warn/info lines over the last span_days up to t0, plus the tie family and odd bodies."""
    rows = []
    n = 14000 * scale
    for _ in range(n):
        ts = t0 - rng.randrange(0, span_days * 86400)
        svc = rng.choice(list(MSGS))
        lvl = rng.choices(["error", "warn", "info", "ERROR", "Warn", "debug"], [30, 30, 25, 3, 3, 9])[0]
        msg = rng.choice(MSGS[svc])
        rows.append(log_row(ts, rng.randrange(0, 10**9), svc, jbody(lvl, msg)))
    # odd bodies: no msg, empty msg, non-JSON, level only in a nested key, level not a string
    for i in range(60):
        ts = t0 - rng.randrange(0, span_days * 86400)
        svc = rng.choice(["installer", "kagent", "foo"])
        rows.append(log_row(ts, rng.randrange(0, 10**9), svc, rng.choice([
            json.dumps({"level": "error"}), json.dumps({"level": "error", "msg": ""}),
            "plain text error line", json.dumps({"x": {"level": "error"}}), json.dumps({"level": 3, "msg": "n"}),
            json.dumps({"level": "error", "msg": "m" * 300})])))
    # services that logged only at info, and a service whose name is a prefix of another that errors
    for i in range(30):
        ts = t0 - rng.randrange(0, 5 * 86400)
        rows.append(log_row(ts, rng.randrange(0, 10**9), "quiet", jbody("info", "hello")))
        rows.append(log_row(ts, rng.randrange(0, 10**9), "installer-core", jbody("info", "x")))
    rows.append(log_row(t0 - 3000, 5, "quiet-pod", jbody("error", "quiet-pod error")))
    # the tie family: 60 groups with the same rows at the same instants, so every window counts them equally
    inst = [t0 - 1800 * j - 11 for j in range(0, 7 * 48 - 2)]
    for g in range(60):
        for j, ts in enumerate(inst):
            rows.append(log_row(ts, 100 + j + 7919 * g, "tiefam", jbody("error", f"tie-{g:02d}")))
    return rows


def edge_logs(now, rng):
    """Rows around the window edge of every range, for a given now(): the edge second, one either side,
    and the edge minute's start and end; errors (digest/tot/stream) and warns (stream)."""
    rows = []
    for iv in (3600, 86400, 7 * 86400):
        edge = now - iv
        m0 = edge - edge % 60
        for k, off in enumerate([-61, -1, 0, 1, 2, m0 - edge - 1, m0 - edge, m0 + 59 - edge, m0 + 60 - edge, m0 + 61 - edge]):
            ts = edge + off
            for lvl in ("error", "warn"):
                lv = 0 if lvl == "error" else 1
                rows.append(log_row(ts, 7000 + 2 * k + lv, "installer", jbody(lvl, f"edge {iv} {off} {lvl}")))
                rows.append(log_row(ts, 7500 + 2 * k + lv, "edgesvc", jbody(lvl, f"edge {iv} {off}")))
    return rows


def gen_gauge(rng, t0, nows, base=True, skip=frozenset()):
    rows = []
    pods = [(f"ns{p % 3}", f"pod-{p}") for p in range(12)]

    def sample(ts, ns, pod, metric, second=0):
        if metric == "cpu":
            v = rng.randrange(1, 64) * 0.125
            name = "k8s.pod.cpu.usage"
        else:
            v = float(rng.randrange(1, 64) * 2**24)
            name = "k8s.pod.memory.working_set"
        rows.append({"ResourceAttributes": {"k8s.namespace.name": ns, "k8s.pod.name": pod},
                     "ServiceName": "kubelet", "MetricName": name, "TimeUnix": fmt(ts + second),
                     "StartTimeUnix": fmt(ts - 99999), "Value": v})

    def pod_at(ns, pod, ts, i):
        # a pod is replaced halfway through: -a before, -b after (the same slot, a different name)
        half = t0 - 3 * 86400
        return (ns, pod + ("-a" if ts < half else "-b"))

    dense = set()
    for now in nows:
        for ts in range(now - 8 * 3600, now + 600, 60):
            dense.add(ts - ts % 60)
    # at most two samples per pod and minute (the grid skips the dense minutes, a late batch adds one): a pod's
    # minute average is then a dyadic number, and no summing order can move a rounded result
    grid = [ts for ts in range(t0 - 7 * 86400 - 6 * 3600, t0, 300) if ts not in dense] if base else []
    for ts in grid:
        for i, (ns, pod) in enumerate(pods):
            n2, p2 = pod_at(ns, pod, ts, i)
            for metric in ("cpu", "mem"):
                sample(ts, n2, p2, metric)
    for ts in sorted(dense - set(skip)):
        for i, (ns, pod) in enumerate(pods):
            if rng.random() < 0.1:
                continue  # a pod missing a minute
            n2, p2 = pod_at(ns, pod, ts, i)
            for metric in ("cpu", "mem"):
                sample(ts, n2, p2, metric, rng.randrange(0, 20) if base else rng.randrange(21, 29))
                if base and rng.random() < 0.15:
                    sample(ts, n2, p2, metric, rng.randrange(30, 59))  # a second scrape round in the minute
    # bucket-boundary rows for every range of every now
    for now in nows:
        for iv, bk in ((3600, 120), (6 * 3600, 900), (86400, 3600), (7 * 86400, 6 * 3600)):
            a = (now - iv) - (now - iv) % bk
            for off in (-61, -60, -1, 0, 1, 59, 60):
                for metric in ("cpu", "mem"):
                    sample(a + off, "edgens", "edge-pod", metric)
    return rows


HIST_METRICS = ["unstructured_runtime.reconcile.queue.wait.duration_seconds", "unstructured_runtime.reconcile.get.duration_seconds",
                "composition_rbac_generation_duration_seconds", "composition_rbac_apply_duration_seconds", "some.other.metric"]


def gen_hist(rng, t0, nows, base=True):
    rows = []

    def hrow(ts, metric, sid, gvr, pgvr, st, total, cnt):
        rows.append({"ResourceAttributes": {"service.instance.id": sid, "krateo.io/composition-gvr": gvr},
                     "Attributes": {"krateo.composition.gvr": pgvr}, "ServiceName": "cdc", "MetricName": metric,
                     "StartTimeUnix": fmt(st), "TimeUnix": fmt(ts), "Count": cnt, "Sum": total,
                     "BucketCounts": [cnt], "ExplicitBounds": [], "AggregationTemporality": 2})

    for mi, metric in enumerate(HIST_METRICS if base else []):
        for si, sid in enumerate(["cdc-a", "cdc-b", "cdc-c"]):
            gvr = f"g{si % 2}.example/v1/things"
            pgvr = "" if si == 0 else f"pool{si}/v1/kinds"
            # series 1 runs from before the 7d window to a restart 2d ago; series 2 starts at the restart
            restart = t0 - 2 * 86400 - si * 777
            st1, st2 = t0 - 9 * 86400, restart
            for st, lo, hi in ((st1, t0 - 8 * 86400, restart), (st2, restart, t0)):
                tot, cnt = 0.0, 0
                for ts in range(max(lo, t0 - 8 * 86400) // 60 * 60, hi, 420 + 60 * ((mi + si) % 3)):
                    inc = rng.randrange(0, 8)
                    cnt += inc
                    tot += inc * 0.25 + rng.randrange(0, 4) * 0.125
                    hrow(ts + rng.randrange(0, 40), metric, sid, gvr, pgvr, st, tot, cnt)
    # series that start inside, or just before, each window of each now
    for now in nows:
        for iv in (3600, 6 * 3600, 86400, 7 * 86400):
            for tag, st in (("in", now - iv + 421), ("out", now - iv - 421), ("edge", now - iv + 1), ("edge0", now - iv)):
                for mi, metric in enumerate(HIST_METRICS[:4]):
                    tot, cnt = 5.5 * (mi + 1), 100 * (mi + 1)  # a series that "started" earlier carries a running total
                    base = 0.0 if tag in ("in", "edge", "edge0") else tot
                    bcnt = 0 if tag in ("in", "edge", "edge0") else cnt
                    for k, off in enumerate([-90, -61, -59, -1, 0, 1, 30, 59, 60, 61, 120, 300]):
                        ts = now - iv + off
                        if ts < st:
                            continue
                        hrow(ts, metric, f"new-{tag}-{iv}", "g/v1/x", "", st, base + k * 0.5, bcnt + k)
    return rows


# ---------------------------------------------------------------------------------------------
def source_ddl(root, dt64):
    logs = (root / "tests/fixtures/otel_logs.sql").read_text()
    metrics = (root / "charts/krateo-slo-rollup/tests/otel-metrics-tables.sql").read_text()
    out = [re.sub(r"^TTL .*\n", "", logs + ";\n", flags=re.M)]
    metrics = re.sub(r"^TTL .*\n", "", metrics, flags=re.M)
    if dt64:
        metrics = metrics.replace("`StartTimeUnix` DateTime CODEC(Delta(4),", "`StartTimeUnix` DateTime64(9) CODEC(Delta(8),") \
                         .replace("`TimeUnix` DateTime CODEC(Delta(4),", "`TimeUnix` DateTime64(9) CODEC(Delta(8),")
    parts = [p for p in metrics.split(";") if "CREATE TABLE" in p]
    hist = [p for p in parts if "CREATE TABLE IF NOT EXISTS otel_metrics_histogram" in p][0]
    sumt = [p for p in parts if "CREATE TABLE IF NOT EXISTS otel_metrics_sum" in p][0]
    gauge = sumt.replace("otel_metrics_sum", "otel_metrics_gauge")
    gauge = "\n".join(l for l in gauge.splitlines() if "AggregationTemporality" not in l and "IsMonotonic" not in l)
    out += [gauge, hist]
    return [s for s in out if s.strip()]


def scale_data(ch, db):
    """Production-shaped volumes, generated server-side: about 1.5M log lines in the last 24 hours (125k errors in 97
    distinct problems over 23 services, 125k warnings), 300 pods x 2 metrics x 1440 minutes of gauge samples with
    12-key resource attributes, and 160 histogram series x 1440 minutes. Not exact copies of a production cluster, whose raw sizes are
    in the stage map; what matters is the ratio between the raw rows a stage parses and the rollup rows it reads."""
    ch.q("""INSERT INTO otel_logs (Timestamp, ServiceName, Body, ResourceAttributes)
        SELECT now64(9) - toIntervalSecond(number % 86400) - toIntervalMicrosecond(number % 1000000),
               concat('svc', toString(number % 23)),
               concat('{"level":"', multiIf(number % 12 = 0, 'error', number % 12 = 1, 'warn', 'info'),
                      '","msg":"problem number ', toString(intDiv(number, 12) % 97), ' ', repeat('m', 20 + intDiv(number, 12) % 40),
                      '","pod":"pod-', toString(number % 300), '","detail":"', repeat('d', 120), '"}'),
               map('k8s.namespace.name', concat('ns', toString(number % 30)), 'k8s.pod.name', concat('pod-', toString(number % 300)),
                   'k8s.node.name', 'node-1', 'k8s.container.name', 'c', 'service.name', 'x', 'cloud.region', 'r', 'host.name', 'h')
        FROM numbers(1500000)""", db=db)
    ch.q("""INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, TimeUnix, StartTimeUnix, Value)
        SELECT map('k8s.namespace.name', concat('ns', toString(p % 30)), 'k8s.pod.name', concat('pod-', toString(p)),
                   'k8s.node.name', concat('node-', toString(p % 10)), 'k8s.pod.uid', concat('uid-', toString(p)),
                   'k8s.cluster.name', 'c', 'cloud.region', 'r', 'cloud.provider', 'p', 'host.name', 'h',
                   'os.type', 'linux', 'k8s.namespace.uid', 'u', 'service.name', 'kubelet', 'k8s.kind', 'pod'),
               'kubelet', if(number % 2 = 0, 'k8s.pod.cpu.usage', 'k8s.pod.memory.working_set'),
               toStartOfMinute(now()) - toIntervalMinute(intDiv(number, 600)) + toIntervalSecond(20), now() - toIntervalDay(2),
               if(number % 2 = 0, (p + 1) * 0.125, (p + 1) * 16777216.)
        FROM (SELECT number, intDiv(number, 2) % 300 AS p FROM numbers(864000))""", db=db)
    ch.q("""INSERT INTO otel_metrics_histogram (ResourceAttributes, ServiceName, MetricName, Attributes, StartTimeUnix, TimeUnix, Count, Sum, AggregationTemporality)
        SELECT map('service.instance.id', concat('cdc-', toString(s % 8)), 'krateo.io/composition-gvr', concat('g', toString(s % 5), '.example/v1/things'),
                   'k8s.namespace.name', 'krateo-system', 'k8s.pod.name', concat('cdc-pod-', toString(s % 8)), 'service.name', 'cdc'),
               'cdc', arrayElement(['unstructured_runtime.reconcile.queue.wait.duration_seconds', 'unstructured_runtime.reconcile.get.duration_seconds',
                                    'composition_rbac_generation_duration_seconds', 'composition_rbac_apply_duration_seconds'], k + 1),
               map('krateo.composition.gvr', concat('pool', toString(s % 3))),
               toStartOfDay(now()) - toIntervalHour(3), toStartOfMinute(now()) - toIntervalMinute(m) + toIntervalSecond(7),
               toUInt64((1440 - m) * (k + 1) * (s + 1)), (1440 - m) * (k + 1) * (s + 1) * 0.25, 2
        FROM (SELECT number % 4 AS k, intDiv(number, 4) % 40 AS s, intDiv(number, 160) AS m FROM numbers(230400))""", db=db)


def grants_from_values(root):
    v = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())
    users = v["clickstack"]["clickhouse"]["cluster"]["spec"]["settings"]["extraUsersConfig"]["users"]
    return {u: users[u]["grants"] for u in ("portal_rollup", "snowplow_reader", "otel_writer", "gateway-writer", "chlog-writer")}


# The backfill waits this long past the cutover (the chart refuses less than 60): the late rows the test inserts after the
# first runs (event time before the cutover) land before it. 0 here made the first run backfill at once when it crossed
# the minute boundary, and those rows were then in neither the backfill nor the view.
LAG = 60


def render_scripts(root, dest, lag=None, ahead=0):
    r = subprocess.run(["helm", "template", "t", str(root / "charts/krateo-portal-rollup"),
                        "--set", f"backfill.lagSeconds={LAG if lag is None else lag}", "--set", "backfill.cutoverAheadSeconds=0"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    for d in yaml.safe_load_all(r.stdout):
        if d and d["kind"] == "ConfigMap":
            for k, val in d["data"].items():
                # A negative ahead is not allowed by the schema (and never wanted): the straddle case sets it in the
                # rendered script, to make "the run that creates the view starts at the cutover" the rule, not a chance.
                (dest / k).write_text(val.replace("AHEAD=0\n", f"AHEAD={ahead}\n") if k == "apply.sh" else val)
    return dest


def straddle(ch, grants, work, root):
    """The run that creates a view can cross its own cutover (a minute boundary): started in the last
    milliseconds of a minute, the cutover it picks is the next boundary and has passed by the time the run reads the
    state. Rows with an event time before the cutover that land after that must still end up in the rollup, so the
    backfill may not run in that same run: it waits lagSeconds past the cutover. Here every run is such a run (the
    rendered script picks a cutover up to a minute in the past), instead of one in a few dozen CI runs."""
    db = "straddle"
    ch.q(f"CREATE DATABASE {db}")
    for ddl in source_ddl(root, False):
        ch.run(ddl, db=db)
    for user, key in (("w", "otel_writer"), ("portal_rollup", "portal_rollup")):
        ch.q(grants[key][0]["query"].replace("default.", f"{db}.").rstrip() + f" TO {user}")
    (work / "straddle-scripts").mkdir()
    render_scripts(root, work / "straddle-scripts", ahead=-60)
    subprocess.run(["docker", "cp", str(work / "straddle-scripts"), f"{ch.name}:/scripts-straddle"], check=True, capture_output=True)

    def run():
        r = subprocess.run(["docker", "exec", "-e", "CH_HOST=127.0.0.1", "-e", "CH_PORT=9000", "-e", f"CH_DB={db}",
                            "-e", "CH_USER=portal_rollup", "-e", f"CH_PASSWORD={PW}", ch.name, "sh", "/scripts-straddle/apply.sh"],
                           capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    now = int(ch.q("SELECT toUnixTimestamp(now())"))
    ch.rows("otel_logs", [log_row(now - 3600, 1, "old", jbody("error", "old row"))], user="w", pw=PW, db=db)
    # The first run must not itself cross a minute boundary: a view created before the boundary gets a cutover a
    # minute older than one created after it, whose cutover + LAG may then pass inside that same run, so that view
    # backfills early and the five no longer share one cutover. Starting early in a minute (by the server's clock)
    # leaves the run the rest of the minute to create the five views.
    while not 1 <= int(ch.q("SELECT toSecond(now())")) <= 15:
        time.sleep(1)
    rc, out = run()
    check(rc == 0 and out.count("view created") == 5, f"straddle: first run creates the five views ({out.strip()[-200:]!r})")
    cuts = {int(c) for c in ch.q("SELECT toUnixTimestamp(cutover) FROM krateo_portal_rollup_state FINAL", db=db).splitlines()}
    cut = max(cuts)
    check(len(cuts) == 1, f"straddle: the five views share one cutover ({sorted(cuts)})")
    check(cut <= int(ch.q("SELECT toUnixTimestamp(now())")), f"straddle: the cutover {cut} has passed when the first run reads the state")
    check(out.count("backfilled") == 0 and out.count("backfill waits") == 5,
          f"straddle: the run that created the views does not backfill, the cutover having passed ({out.strip()[-200:]!r})")
    # the late row: event time before the cutover, inserted after the views exist and after the cutover has passed
    ch.rows("otel_logs", [log_row(cut - 5, 2, "late", jbody("error", "late row")), log_row(cut + 5, 3, "live", jbody("error", "live row"))],
            user="w", pw=PW, db=db)
    while int(ch.q("SELECT toUnixTimestamp(now())")) < cut + LAG + 1:
        time.sleep(2)
    rc, out = run()
    check(rc == 0 and out.count("backfilled") == 5, f"straddle: the later run backfills the five ({out.strip()[-160:]!r})")
    got = {r.split("\t")[0]: int(r.split("\t")[1]) for r in ch.q("SELECT service, sum(occurrences) FROM krateo_portal_error_1m GROUP BY service", db=db).splitlines()}
    check(got == {"old": 1, "late": 1, "live": 1}, f"straddle: the old, late (before the cutover, after the views) and live rows are each in the rollup once ({got})")


def with_now(sql, now):
    return sql.replace("now()", f"toDateTime({now})")


def result(ch, sql, now, user="snowplow_reader", db="default", tag=""):
    r = ch.run(with_now(sql, now), user=user, pw=PW, db=db, settings=["--log_comment", tag] if tag else [])
    return json.loads(r.stdout)["data"]


def ties_equal(orig, new, full):
    """digest: equal counts rank by rank; every row of the new result is a real group with that count and
    last_ts; every tie group that fits inside the LIMIT is the same set in both."""
    if [r["occurrences"] for r in orig] != [r["occurrences"] for r in new]:
        return False
    index = {(r["service"], r["msg"]): r for r in full}
    if any(index.get((r["service"], r["msg"])) != r for r in new):
        return False
    by_occ = {}
    for r in full:
        by_occ.setdefault(r["occurrences"], []).append((r["service"], r["msg"]))
    for occ in {r["occurrences"] for r in new}:
        want = [r for r in new if r["occurrences"] == occ]
        if len(by_occ[occ]) == len(want):  # the whole tie group is inside the limit: same set as the original
            if sorted((r["service"], r["msg"]) for r in want) != sorted(by_occ[occ]):
                return False
    return True


def compare_all(ch, st, nows, db, label, only=None):
    """Every stage, every range, every now: original text against the docs' replacement."""
    total = 0
    for now_name, now in nows.items():
        for stage in ("digest", "tot", "usage", "stream", "phases"):
            for rname, rv in RANGES[stage]:
                if only and rname not in only:
                    continue
                cases = [dict()]
                if stage == "stream":
                    cases = [dict(svc="", lim=40), dict(svc="", lim=1000), dict(svc="", lim=7),
                             dict(svc="foo-bar", lim=40), dict(svc="foo-bar-qux", lim=1000), dict(svc="foo-bar-baz", lim=40),
                             dict(svc="installer-core-provider", lim=40), dict(svc="quiet-pod", lim=40),
                             dict(svc="quiet", lim=40), dict(svc="ghost", lim=40), dict(svc="edgesvc", lim=1000),
                             dict(svc="installer", lim=1000)]
                for c in cases:
                    iv, bk = (rv if stage == "usage" else (rv, None))
                    sv = c.get("svc", "")
                    f = dict(iv=iv, bk=bk, lim=c.get("lim", 40), digest_limit=40, svc="")
                    f["svc_cond"] = "" if not sv else " AND " + ORIG_SVC.format(svc=sv)
                    o_sql = ORIG[stage].format(**f)
                    f["svc_cond"] = "" if not sv else " AND " + NEW_SVC.format(svc=sv)
                    n_sql = st[stage].replace("{iv}", iv).replace("{bk}", bk or "").replace("{lim}", str(f["lim"])) \
                        .replace("{svc_cond}", f["svc_cond"])
                    scoped = "-svc" if sv else ""  # a service-scoped tail reads far less: kept apart in the read-size table
                    o = result(ch, o_sql, now, db=db, tag=f"orig|{stage}{scoped}|{rname}")
                    n = result(ch, n_sql, now, db=db, tag=f"new|{stage}{scoped}|{rname}")
                    name = f"{label} {stage} {rname} now={now_name}" + (f" svc={sv or '*'} lim={f['lim']}" if stage == "stream" else "")
                    total += 1
                    if stage == "digest":
                        full = result(ch, ORIG["digest"].format(**{**f, "digest_limit": 100000, "svc_cond": ""}), now, db=db)
                        check(ties_equal(o, n, full), name + f": digest identical up to tie order ({len(o)} rows)", quiet=True)
                        if o:
                            BULK["nonempty"][(label, stage, rname)] = BULK["nonempty"].get((label, stage, rname), 0) + 1
                    else:
                        same = o == n
                        check(same, name + f": identical ({len(o)} rows)", quiet=True)
                        if o and (stage != "tot" or o[0]["total"] != "0"):
                            BULK["nonempty"][(label, stage, rname)] = BULK["nonempty"].get((label, stage, rname), 0) + 1
                        if not same:
                            first = next((i for i, (x, y) in enumerate(zip(o, n)) if x != y), min(len(o), len(n)))
                            print(f"   first difference at row {first} of {len(o)} / {len(n)}:")
                            print("   original:", json.dumps(o[first:first + 2])[:400])
                            print("   rollup  :", json.dumps(n[first:first + 2])[:400])
    return total


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    st = statements(root)
    check(sorted(st) == ["digest", "phases", "stream", "tot", "usage"], f"docs/portal-rollups.md has the five statements ({sorted(st)})")
    grants = grants_from_values(root)
    work = pathlib.Path(tempfile.mkdtemp(prefix="portal-rollups-"))
    (work / "scripts").mkdir()
    render_scripts(root, work / "scripts")

    port = free_port()
    name = f"portal-rollups-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-e", f"CLICKHOUSE_USER={ADMIN}", "-e", f"CLICKHOUSE_PASSWORD={ADMIN_PW}",
                    "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", IMAGE], check=True, capture_output=True)
    try:
        ch = CH(name)
        for _ in range(90):
            if ch.run("SELECT 1", check_rc=False).stdout.strip() == "1":
                break
            time.sleep(1)
        else:
            print("FAIL ClickHouse never answered")
            return 1
        print("server", ch.q("SELECT version()"))
        subprocess.run(["docker", "cp", str(work / "scripts"), f"{name}:/scripts"], check=True, capture_output=True)

        dbs = {"dtime": False, "dt64": True}
        SCALE = "scale"
        for u in ("w", "portal_rollup", "snowplow_reader", "`gateway-writer`", "`chlog-writer`"):
            ch.q(f"CREATE USER {u} IDENTIFIED WITH plaintext_password BY '{PW}'")
        for db, dt64 in {**dbs, SCALE: False}.items():
            ch.q(f"CREATE DATABASE {db}")
            for ddl in source_ddl(root, dt64):
                ch.run(ddl, db=db)
            for user, key in (("w", "otel_writer"), ("portal_rollup", "portal_rollup"), ("snowplow_reader", "snowplow_reader"),
                              ("`gateway-writer`", "gateway-writer"), ("`chlog-writer`", "chlog-writer")):
                assert len(grants[key]) == 1, f"{key}: users.d reads only the first grants item"
                ch.q(grants[key][0]["query"].replace("default.", f"{db}.").replace("GRANT ", "GRANT ", 1).rstrip() + f" TO {user}")

        straddle(ch, grants, work, root)
        if len(sys.argv) > 2 and sys.argv[2] == "straddle":
            return 1 if fails else 0

        t0 = int(ch.q("SELECT toUnixTimestamp(now())"))
        t0 -= t0 % 60
        # now() values for the comparisons: not minute aligned, minute aligned, hour aligned, and well in the past
        nows = {"unaligned": t0 - 5 * 3600 - 37, "aligned": (t0 - 9 * 3600) // 60 * 60, "hour": (t0 - 11 * 3600) // 3600 * 3600,
                "late": None}
        hist_nows = [v for v in nows.values() if v]
        rng = random.Random(20261202)
        old_logs = gen_logs(rng, t0) + [r for n in hist_nows for r in edge_logs(n, rng)]
        old_gauge = gen_gauge(rng, t0, hist_nows)
        old_dense = {ts - ts % 60 for n in hist_nows for ts in range(n - 8 * 3600, n + 600, 60)}
        old_hist = gen_hist(rng, t0, hist_nows)
        print(f"fixture: {len(old_logs)} log rows, {len(old_gauge)} gauge rows, {len(old_hist)} histogram rows")

        def apply(db):
            r = subprocess.run(["docker", "exec", "-e", "CH_HOST=127.0.0.1", "-e", "CH_PORT=9000", "-e", f"CH_DB={db}",
                                "-e", "CH_USER=portal_rollup", "-e", f"CH_PASSWORD={PW}", name, "sh", "/scripts/apply.sh"],
                               capture_output=True, text=True)
            return r.returncode, r.stdout + r.stderr

        # the source tables do not exist yet in a third database: the Job fails with its message and creates nothing
        ch.q("CREATE DATABASE empty")
        ch.q(grants["portal_rollup"][0]["query"].replace("default.", "empty.").rstrip() + " TO portal_rollup")
        rc, out = apply("empty")
        check(rc == 1 and "does not exist yet" in out, f"apply.sh with no source tables fails with its message ({out.strip()[:100]})")
        check(ch.q("SELECT count() FROM system.tables WHERE database = 'empty'") == "0", "...and creates nothing")

        for db in dbs:
            ch.rows("otel_logs", old_logs, db=db)
            ch.rows("otel_metrics_gauge", old_gauge, db=db)
            ch.rows("otel_metrics_histogram", old_hist, db=db)
        scale_data(ch, SCALE)
        print("scale rows:", ch.q("SELECT (SELECT count() FROM otel_logs), (SELECT count() FROM otel_metrics_gauge), (SELECT count() FROM otel_metrics_histogram)", db=SCALE))
        outs = {db: apply(db) for db in [*dbs, SCALE]}
        for db, (rc, out) in outs.items():
            check(rc == 0, f"first apply.sh succeeds in {db}")
            check(out.count("view created") == 5 and "backfill waits" in out, f"{db}: five views created, backfill waits for the cutover")
            check(out.count("backfilled") == 0 and out.count("backfill waits") == 5, f"{db}: no rollup is backfilled by the run that created its view ({out.strip()[-200:]!r})")
        cut = {db: {r.split("\t")[0]: int(r.split("\t")[1]) for r in ch.q("SELECT rollup, toUnixTimestamp(cutover) FROM krateo_portal_rollup_state FINAL", db=db).splitlines()} for db in dbs}
        cut[SCALE] = {r.split("\t")[0]: int(r.split("\t")[1]) for r in ch.q("SELECT rollup, toUnixTimestamp(cutover) FROM krateo_portal_rollup_state FINAL", db=SCALE).splitlines()}
        C = max(max(v.values()) for v in cut.values())
        check(len({c for v in cut.values() for c in v.values()}) <= 2 and all(c % 60 == 0 for v in cut.values() for c in v.values()),
              f"cutovers are minute boundaries ({sorted({c for v in cut.values() for c in v.values()})})")
        check(len(ch.q("SELECT name FROM system.tables WHERE database = 'dtime' AND name LIKE 'krateo_portal%' ORDER BY name").splitlines()) == 11,
              "five tables, five views and the state table exist")
        # rows now live in the tables? only the (empty) view targets: nothing before the cutover yet
        check(ch.q("SELECT count() FROM krateo_portal_error_1m", db="dtime") == "0", "before the backfill the rollup holds nothing (no live rows yet)")

        # late rows (event time before the cutover, inserted after the views exist) and live rows (at or after it)
        nows["late"] = C + 400
        lrng = random.Random(7)
        late_nows = [nows["late"]]
        for db in dbs:
            base_logs = []
            for k in range(3):  # several blocks, the same minute in more than one
                blk = []
                for i in range(900):
                    ts = lrng.choice([C - lrng.randrange(1, 900), C + lrng.randrange(0, 240)])
                    svc = lrng.choice(list(MSGS))
                    lvl = lrng.choice(["error", "warn", "info", "error"])
                    blk.append(log_row(ts, lrng.randrange(0, 10**9), svc, jbody(lvl, lrng.choice(MSGS[svc]))))
                base_logs.append(blk)
            seam = [log_row(C - 1, 1, "seam", jbody("error", "seam C-1")), log_row(C, 2, "seam", jbody("error", "seam C")),
                    log_row(C + 1, 3, "seam", jbody("error", "seam C+1")),
                    log_row(C - 30, 4, "seam", jbody("error", "seam C-30")), log_row(C + 30, 5, "seam", jbody("error", "seam C+30")),
                    log_row(C - 1, 6, "seam", jbody("warn", "seam warn C-1")), log_row(C, 7, "seam", jbody("warn", "seam warn C"))]
            for blk in base_logs:
                ch.rows("otel_logs", blk, user="w", pw=PW, db=db)
            ch.rows("otel_logs", seam + edge_logs(nows["late"], lrng), user="w", pw=PW, db=db)
            g = gen_gauge(lrng, C + 300, late_nows, base=False, skip=old_dense)
            h = gen_hist(lrng, C + 300, late_nows, base=False)
            # split in blocks, as the collectors' batches are
            for i in range(0, len(g), 4000):
                ch.rows("otel_metrics_gauge", g[i:i + 4000], user="w", pw=PW, db=db)
            for i in range(0, len(h), 4000):
                ch.rows("otel_metrics_histogram", h[i:i + 4000], user="w", pw=PW, db=db)
        print(f"waiting for the cutover {C} ...")
        while int(ch.q("SELECT toUnixTimestamp(now())")) < C + LAG + 1:
            time.sleep(2)
        nows["late"] = C + 400
        # a live row that lands after the cutover has passed, then the backfill
        for db in dbs:
            ch.rows("otel_logs", [log_row(C + 2, 8, "seam", jbody("error", "seam C+2 after"))], user="w", pw=PW, db=db)
            # logins that may only INSERT: their rows are in the rollups too
            ch.rows("otel_logs", [log_row(C + 3, 11, "insonly", jbody("error", "insert-only login"))], user="chlog-writer", pw=PW, db=db)
            ch.rows("otel_metrics_gauge", [{"ResourceAttributes": {"k8s.namespace.name": "insonly", "k8s.pod.name": "p"}, "ServiceName": "kubelet", "MetricName": "k8s.pod.cpu.usage",
                                            "TimeUnix": fmt(C + 3), "StartTimeUnix": fmt(C - 99), "Value": 0.5}], user="gateway-writer", pw=PW, db=db)
        outs = {db: apply(db) for db in [*dbs, SCALE]}
        for db, (rc, out) in outs.items():
            check(rc == 0 and out.count("backfilled") == 5, f"second apply.sh backfills the five rollups in {db} ({out.strip()[-160:]!r})")

        # --- the equivalence battery ---------------------------------------------------------
        total = 0
        for db in dbs:
            total += compare_all(ch, st, nows, db, db)
        print(f"{total} stage runs compared, {BULK['n']} identical or reported above")
        for db in dbs:
            for stage in ("digest", "tot", "usage", "stream", "phases"):
                for rname, _ in RANGES[stage]:
                    check(BULK["nonempty"].get((db, stage, rname), 0) >= 2, f"{db} {stage} {rname}: the comparison saw rows in at least two cases (not an empty-equals-empty pass)")

        # --- the seam: every seam row is in the rollup exactly once -----------------------------------
        for db in dbs:
            got = {r.split("\t")[0]: int(r.split("\t")[1]) for r in ch.q("SELECT msg, sum(occurrences) FROM krateo_portal_error_1m WHERE service = 'seam' GROUP BY msg", db=db).splitlines()}
            check(got == {"seam C-1": 1, "seam C": 1, "seam C+1": 1, "seam C-30": 1, "seam C+30": 1, "seam C+2 after": 1},
                  f"{db}: each error row at the cutover seam (C-30, C-1, C, C+1, C+30 and one after the backfill's wait) is in the rollup exactly once ({got})")
            n_stream = int(ch.q("SELECT count() FROM krateo_portal_log_stream WHERE ServiceName = 'seam'", db=db))
            check(n_stream == 8, f"{db}: and the seam's error and warn rows (8 with the late one) are in the stream table once ({n_stream})")

            got = ch.q("SELECT (SELECT sum(occurrences) FROM krateo_portal_error_1m WHERE service = 'insonly'), (SELECT count() FROM krateo_portal_log_stream WHERE ServiceName = 'insonly'), "
                       "(SELECT count() > 0 FROM krateo_portal_log_services WHERE ServiceName = 'insonly'), (SELECT sum(n) FROM krateo_portal_usage_1m WHERE ns = 'insonly')", db=db)
            check(got == "1\t1\t1\t1", f"{db}: the rows of the insert-only logins (chlog-writer, gateway-writer) are in the rollups once ({got!r})")

        # --- a block sent twice: the rollup has the source's dedup window, so both count it alike -------------------
        ch.q("CREATE DATABASE twice")
        for ddl in source_ddl(root, False):
            ch.run(ddl, db="twice")
        for t in ("otel_logs", "otel_metrics_gauge"):
            ch.q(f"ALTER TABLE {t} MODIFY SETTING non_replicated_deduplication_window = 30000", db="twice")
        for user, key in (("w", "otel_writer"), ("portal_rollup", "portal_rollup")):
            ch.q(grants[key][0]["query"].replace("default.", "twice.").rstrip() + f" TO {user}")
        rc, out = apply("twice")
        check(rc == 0 and out.count("view created") == 5, f"twice: five views ({out.strip()[-160:]!r})")
        cut2 = int(ch.q("SELECT toUnixTimestamp(max(cutover)) FROM krateo_portal_rollup_state FINAL", db="twice"))
        blk = [log_row(cut2 + 5, i, "twice", jbody("error", "twice")) for i in range(50)]
        other = [log_row(cut2 + 5, i, "twice", jbody("error", "twice", {"caller": "x.go:1"})) for i in range(50)]
        for b in (blk, blk, other):
            ch.rows("otel_logs", b, user="w", pw=PW, db="twice")
        got = ch.q("SELECT (SELECT count() FROM otel_logs), (SELECT sum(occurrences) FROM krateo_portal_error_1m), (SELECT count() FROM krateo_portal_log_stream)", db="twice")
        check(got == "100\t100\t100", f"a block sent twice counts once, another block with the same rollup rows counts too: source, error_1m, stream = {got!r}")

        # --- production-shaped volumes: the same equality, and what each stage reads ------------------------------
        scale_now = int(ch.q("SELECT toUnixTimestamp(now())", db=SCALE)) + 30
        n_scale = compare_all(ch, st, {"scale": scale_now}, SCALE, "scale", only=("1h", "24h"))
        print(f"{n_scale} stage runs compared at scale")
        ch.q("SYSTEM FLUSH LOGS")
        rows = ch.q("SELECT log_comment, round(avg(read_bytes)), round(avg(read_rows)) FROM system.query_log WHERE type = 'QueryFinish' "
                    "AND current_database = 'scale' AND log_comment LIKE '%|24h' GROUP BY log_comment ORDER BY log_comment")
        got = {}
        for line in rows.splitlines():
            c, b, r = line.split("\t")
            got[c] = (int(b), int(r))
        print("scale, 24h window: bytes and rows read per call, original vs rollup")
        for stage in ("digest", "tot", "usage", "stream", "phases"):
            (ob, orow), (nb, nrow) = got[f"orig|{stage}|24h"], got[f"new|{stage}|24h"]
            print(f"  {stage:7s} original {ob/1e6:9.2f} MB {orow:>9d} rows   rollup {nb/1e6:8.2f} MB {nrow:>8d} rows   {ob / max(nb, 1):6.1f}x less")
            # The log stages avoid parsing Body; usage and phases read narrow typed columns instead of map lookups, and on
            # this generator (one sample per series and minute, small maps) that is a smaller saving: they must not read more.
            need = 4 if stage in ("digest", "tot", "stream") else 1
            check(nb * need < ob, f"scale {stage}: the rollup statement reads {'at least 4x ' if need == 4 else ''}fewer bytes than the original ({ob} -> {nb})")

        # --- idempotent: another run changes nothing ---------------------------------------------
        def digest_state(db):
            return ch.q("SELECT cityHash64(groupArray((minute, service, msg, occurrences, last_ts))) FROM (SELECT minute, service, msg, sum(occurrences) AS occurrences, max(last_ts) AS last_ts FROM krateo_portal_error_1m GROUP BY ALL ORDER BY ALL)", db=db) + \
                ch.q("SELECT sum(sum_v), sum(n) FROM krateo_portal_usage_1m", db=db) + ch.q("SELECT count() FROM krateo_portal_log_stream", db=db)
        before = {db: digest_state(db) for db in dbs}
        for db in dbs:
            rc, out = apply(db)
            check(rc == 0 and "backfilled" not in out and "view created" not in out, f"{db}: a third apply.sh does nothing ({out.strip()!r})")
            check(digest_state(db) == before[db], f"{db}: and the rollups are unchanged")

        # --- a half-done backfill is repaired -----------------------------------------------------
        db = "dtime"
        ch.q(f"INSERT INTO krateo_portal_error_1m SELECT minute - 120, service, msg, occurrences, last_ts FROM krateo_portal_error_1m WHERE minute < toDateTime({C}) LIMIT 50", db=db)
        ch.q(f"INSERT INTO krateo_portal_usage_1m SELECT minute, m, ns, pod, sum_v, n FROM krateo_portal_usage_1m WHERE minute < toDateTime({C}) LIMIT 500", db=db)
        ch.q(f"INSERT INTO krateo_portal_log_stream SELECT * FROM krateo_portal_log_stream WHERE TimestampTime < toDateTime({C}) LIMIT 50", db=db)
        for t in ("krateo_portal_error_1m", "krateo_portal_usage_1m", "krateo_portal_log_stream"):
            ch.q(f"INSERT INTO krateo_portal_rollup_state VALUES ('{t}', toDateTime({C}), toDateTime(0), toUnixTimestamp64Micro(now64(6)))", db=db)
        check(digest_state(db) != before[db], "a failed backfill is simulated: extra rows, state reset")
        rc, out = apply(db)
        check(rc == 0 and out.count("backfilled") == 3, f"the next run backfills the three again ({out.strip()[-120:]!r})")
        check(digest_state(db) == before[db], "...and the rollups are back to the exact state (the delete cleared the partial rows)")
        total2 = compare_all(ch, st, {"late": nows["late"], "unaligned": nows["unaligned"]}, db, "repaired")

        # --- a dropped view is recreated, with a new cutover, and the rollup stays exact ----------
        ch.q("DROP VIEW krateo_portal_error_1m_mv", db=db)
        ch.rows("otel_logs", [log_row(int(ch.q("SELECT toUnixTimestamp(now())")), 9, "dropped", jbody("error", "while the view was gone"))], user="w", pw=PW, db=db)
        rc, out = apply(db)
        check(rc == 0 and "krateo_portal_error_1m: view created" in out and "backfill waits" in out, f"a dropped view is created again ({out.strip()[-160:]!r})")
        CUT2 = int(ch.q("SELECT toUnixTimestamp(cutover) FROM krateo_portal_rollup_state FINAL WHERE rollup = 'krateo_portal_error_1m'", db=db))
        check(CUT2 > C, f"with a new cutover ({CUT2})")
        ch.rows("otel_logs", [log_row(CUT2 + 5, 10, "dropped", jbody("error", "after the new cutover"))], user="w", pw=PW, db=db)
        while int(ch.q("SELECT toUnixTimestamp(now())")) < CUT2 + LAG + 1:
            time.sleep(2)
        rc, out = apply(db)
        check(rc == 0 and "krateo_portal_error_1m: backfilled" in out, "and backfilled again")
        total3 = compare_all(ch, st, {"late": CUT2 + 400}, db, "recreated")

        # --- the edge: the variant without the source arm is off by exactly the edge-minute rows ---------
        simple = (st["tot"].split("UNION ALL")[0].replace("minute >= toStartOfMinute(now() - INTERVAL {iv}) + INTERVAL 1 MINUTE",
                                                           "minute >= toStartOfMinute(now() - INTERVAL {iv})")
                  + ")\nFORMAT JSON")
        for now_name in ("unaligned", "late"):
            now = nows[now_name]
            for rname, iv in RANGES["tot"]:
                o = result(ch, ORIG["tot"].format(iv=iv), now, db="dtime")[0]
                s = result(ch, simple.replace("{iv}", iv), now, db="dtime")[0]
                edge = now - {"1 HOUR": 3600, "24 HOUR": 86400, "7 DAY": 7 * 86400}[iv]
                extra = int(ch.q(f"SELECT count() FROM otel_logs WHERE lower(JSONExtractString(Body,'level'))='error' AND TimestampTime >= toDateTime({edge - edge % 60}) AND TimestampTime <= toDateTime({edge})", db="dtime"))
                check(int(s["total"]) - int(o["total"]) == extra and (extra > 0 or now_name == "late"),
                      f"no-source-arm variant, {rname} now={now_name}: wider by exactly the {extra} rows of the edge minute up to the edge")
        # a mutated edge (a window that includes the edge second) is caught by the comparison
        mut = st["tot"].replace("TimestampTime > now() - INTERVAL {iv}", "TimestampTime >= now() - INTERVAL {iv}")
        o = result(ch, ORIG["tot"].format(iv="1 HOUR"), nows["unaligned"], db="dtime")
        m = result(ch, mut.replace("{iv}", "1 HOUR"), nows["unaligned"], db="dtime")
        check(o != m, "control: a replacement whose edge is >= instead of > differs from the original")

        # --- grants -----------------------------------------------------------------------------------
        def can(user, sql):
            return ch.run(sql, user=user, pw=PW, db="dtime", check_rc=False).returncode == 0
        for t in ("krateo_portal_error_1m", "krateo_portal_usage_1m", "krateo_portal_hist_1m", "krateo_portal_log_stream", "krateo_portal_log_services"):
            check(can("snowplow_reader", f"SELECT count() FROM {t}"), f"snowplow_reader reads {t}")
            check(not can("snowplow_reader", f"INSERT INTO {t} SELECT * FROM {t} WHERE 0"), f"snowplow_reader cannot write {t}")
        check(not can("snowplow_reader", "SELECT count() FROM krateo_portal_rollup_state"), "snowplow_reader cannot read krateo_portal_rollup_state")
        check(not can("portal_rollup", "SELECT count() FROM krateo_audit"), "portal_rollup has nothing on other tables (krateo_audit)")
        check(not can("portal_rollup", "DROP TABLE krateo_portal_error_1m"), "portal_rollup cannot drop its tables")
        check(not can("portal_rollup", "INSERT INTO otel_logs (Timestamp, ServiceName, Body) VALUES (now64(9), 'x', 'y')"), "portal_rollup cannot write the sources")
        shows = ch.q("SHOW GRANTS FOR portal_rollup", db="dtime")
        print(shows)
        check("DELETE" in shows and "krateo_portal_rollup_state" in shows, "SHOW GRANTS for portal_rollup lists the per-table grants")

        # --- read sizes: the same stage, original and replacement, in the same databases ----------------
        ch.q("SYSTEM FLUSH LOGS")
        sizes = ch.q("SELECT log_comment, round(avg(read_bytes)), round(avg(read_rows)) FROM system.query_log WHERE type = 'QueryFinish' AND log_comment LIKE '%|24h' AND current_database = 'dtime' GROUP BY log_comment ORDER BY log_comment")
        print("read bytes / rows per call, fixture (24h), orig vs new:\n" + sizes)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["rm", "-rf", str(work)], capture_output=True)
    print(f"{'PASS' if not fails else 'FAIL'}: {fails} failed expectation(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
