#!/usr/bin/env python3
"""The collector's own statistics against a REAL collector and a REAL ClickHouse (otel-collector-daemonset 0.1.60).

The chart is rendered (config.selfTelemetry on, intervalSeconds 10 for the test) and the collector runs the config it renders,
with only the changes a container needs: the pipelines that read the node or the API server (filelog, hostmetrics, kubeletstats,
the Kubernetes receivers, the scrape of the cluster) and the k8sattributes processor are left out, the exporters that point at other
services (the tail sampler, the gateway, the export collector) are left out, the queue's file storage is left out, and every
clickhouse exporter points at the ClickHouse of the test. The audit exporter's retry window is cut from 300 s to RETRY s so that
a drop shows within the test (the chart's own value is 300 s; what is measured is the same code path).

What it settles:
  1. the metric NAMES that reach ClickHouse (with or without _total), their attributes, and the NUMBER of series;
  2. a loss of audit records with ClickHouse down is counted, and the count reaches ClickHouse once it is back;
  3. no loop: with ClickHouse stopped for OUTAGE seconds the collector's own work (self-metric points accepted, log lines
     written) does not grow from minute to minute, and the rows per minute after the outage equal those before it;
  4. the LIMIT, shown and not assumed: a collector that is restarted during the outage has lost its counters, and the loss
     leaves no trace in ClickHouse.

Run: python3 tests/collector-self-telemetry-docker.py [repo-root] [--outage SECONDS]   (default 600)
Needs docker and helm. Exit 0 = every check passed.
"""
import copy
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402

_argv = sys.argv[1:]
OUTAGE = 600
if "--outage" in _argv:
    i = _argv.index("--outage")
    OUTAGE = int(_argv[i + 1])
    del _argv[i:i + 2]
ROOT = pathlib.Path(_argv[0] if _argv else ".").resolve()
CHART = "charts/otel-collector-daemonset"
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
RETRY = 45
INTERVAL = 10
fails = 0


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1
    return cond


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def render():
    require_vendored(str(ROOT / CHART))
    out = sh("helm", "template", "selftel", str(ROOT / CHART), "-n", "krateo-system",
             "--set", f"opentelemetry-collector.config.selfTelemetry.intervalSeconds={INTERVAL}").stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return yaml.safe_load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def runnable(relay, ch, pw):
    """The rendered config, cut down to what runs in a container, writing to the test's ClickHouse."""
    cfg = copy.deepcopy(relay)
    connectors = set((cfg.get("connectors") or {}).keys())
    ok_rx = {"otlp", "otlp/self"} | connectors
    drop_ex = {"loadbalancing", "otlp/gateway", "otlp_grpc/export", "otlp_grpc/export-audit"}
    drop_pr = {p for p in (cfg.get("processors") or {}) if re.match(r"^(k8sattributes|k8s_attributes|resourcedetection)", p)}
    pipes = cfg["service"]["pipelines"]
    for name, p in list(pipes.items()):
        if not set(p.get("receivers", [])) <= ok_rx:
            del pipes[name]
            continue
        p["exporters"] = [e for e in p["exporters"] if e not in drop_ex]
        p["processors"] = [x for x in p.get("processors", []) if x not in drop_pr]
        if not p["exporters"]:
            del pipes[name]
    for name, e in (cfg.get("exporters") or {}).items():
        if name.startswith("clickhouse"):
            e["endpoint"] = f"tcp://{ch}:9000"
            e["username"], e["password"] = "ttl", pw
            (e.get("sending_queue") or {}).pop("storage", None)
            if name == "clickhouse/audit":
                e["retry_on_failure"] = dict(e.get("retry_on_failure") or {}, max_elapsed_time=f"{RETRY}s")
        elif isinstance(e, dict):
            (e.get("sending_queue") or {}).pop("storage", None)
    cfg["extensions"] = {}
    cfg["service"]["extensions"] = []
    used = {r for p in pipes.values() for r in p.get("receivers", [])}
    cfg["receivers"] = {k: v for k, v in cfg["receivers"].items() if k in used or k in ok_rx}
    return cfg


def ch_query(ch, pw, q):
    return sh("docker", "exec", ch, "clickhouse-client", "--user", "ttl", f"--password={pw}", "-q", q, check=False).stdout


def start_ch(net, pw):
    name = "stch-" + uuid.uuid4().hex[:6]
    sh("docker", "run", "-d", "--name", name, "--network", net, "-e", "CLICKHOUSE_USER=ttl", "-e", f"CLICKHOUSE_PASSWORD={pw}", CH_IMAGE)
    for _ in range(120):
        if ch_query(name, pw, "SELECT 1").strip() == "1":
            sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
            import chart_schema  # the tables come from the chart's schema Job: the chart's exporters create none
            rc_schema, log_schema = chart_schema.make_tables(name, pathlib.Path(__file__).resolve().parent.parent, "ttl", pw)
            if rc_schema != 0:
                raise SystemExit("the chart's schema Job failed: " + log_schema[-300:])
            return name
        time.sleep(1)
    raise SystemExit("ClickHouse never answered")


def start_collector(net, image, work, name, publish=True):
    env = {"MY_POD_IP": "0.0.0.0", "K8S_NODE_NAME": "node-1", "K8S_NODE_IP": "10.0.0.1", "CH_USERNAME": "ttl", "CH_PASSWORD": "x",
           "OTEL_K8S_NAMESPACE": "krateo-system", "OTEL_K8S_NODE_NAME": "node-1", "OTEL_K8S_NODE_IP": "10.0.0.1",
           "OTEL_K8S_POD_NAME": name, "OTEL_K8S_POD_IP": "10.0.0.2"}
    cmd = ["docker", "run", "-d", "--name", name, "--network", net, "-p", "127.0.0.1::4318", "-p", "127.0.0.1::8888",
           "-v", f"{work}:/cfg:ro"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    sh(*cmd, image, "--config=/cfg/otel.yaml")
    port = sh("docker", "port", name, "4318/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]
    for _ in range(120):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
            return port
        except urllib.error.HTTPError:
            return port
        except OSError:
            time.sleep(0.5)
    print(sh("docker", "logs", "--tail", "60", name, check=False).stderr[-4000:])
    raise SystemExit("collector never answered")


def s(v):
    return {"stringValue": v}


def kv(k, v):
    return {"key": k, "value": s(v)}


def audit_batch(tid, n):
    now = str(time.time_ns())
    lrs = [{"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "severityText": "INFO", "body": s(f"audit {tid} {i}"),
            "attributes": [kv("t", tid), kv("event.name", "audit"), kv("schema.version", "1"), kv("krateo.audit.action", "helm.upgrade")],
            "eventName": "audit"} for i in range(n)]
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", "selftel")]},
                              "scopeLogs": [{"scope": {"name": "github.com/krateo-platformops/core-provider"}, "logRecords": lrs}]}]}


def post(port, req):
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(),
                           headers={"content-type": "application/json"}, method="POST"), timeout=30).read()


def prom(port):
    """The collector's own :8888 (upstream's pull reader), name{labels} -> value."""
    out = {}
    try:
        text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
    except OSError:
        return out
    for ln in text.splitlines():
        if ln and not ln.startswith("#"):
            k, _, v = ln.rpartition(" ")
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


def lost(ch, pw, metric="krateo_collector_audit_records_lost", reason=None):
    cond = f" AND Attributes['reason']='{reason}'" if reason else ""
    # cumulative: the largest value of each series, summed
    q = (f"SELECT sum(v) FROM (SELECT max(Value) AS v FROM otel_metrics_sum WHERE MetricName='{metric}'{cond} "
         "GROUP BY cityHash64(ResourceAttributes, Attributes), StartTimeUnix)")
    out = ch_query(ch, pw, q).strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def main():
    relay, image = render()
    print(f"collector image: {image}")
    pw = secrets.token_hex(8)
    net = "stnet-" + uuid.uuid4().hex[:6]
    work = pathlib.Path(tempfile.mkdtemp(prefix="selftel-"))
    os.chmod(work, 0o755)
    sh("docker", "network", "create", net)
    names = []
    try:
        ch = start_ch(net, pw)
        names.append(ch)
        cfg = runnable(relay, ch, pw)
        (work / "otel.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        os.chmod(work / "otel.yaml", 0o644)
        pipes = sorted(cfg["service"]["pipelines"])
        check({"metrics/self-audit", "metrics/self-loss", "metrics/self-queue"} <= set(pipes), f"the three self pipelines are in the rendered config ({', '.join(p for p in pipes if 'self' in p)})")
        col = "stcol-" + uuid.uuid4().hex[:6]
        names.append(col)
        port = start_collector(net, image, work, col)
        mport = sh("docker", "port", col, "8888/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]

        # ---- 1. names, attributes, series --------------------------------------------------------------
        print("--- 1. what reaches ClickHouse")
        post(port, audit_batch("warm", 20))
        time.sleep(INTERVAL * 3 + 5)
        check(not sh("docker", "logs", col, check=False).stderr.count("connection refused") > 6, "start-up noise: the reader's first export before otlp/self listens is a few warnings at most")
        tables = ch_query(ch, pw, "SELECT name FROM system.tables WHERE database='default' AND name LIKE 'otel_metrics%'").split()
        print("tables:", tables)
        names_sum = sorted(ch_query(ch, pw, "SELECT DISTINCT MetricName FROM otel_metrics_sum WHERE MetricName LIKE 'krateo_collector%'").split())
        names_gauge = sorted(ch_query(ch, pw, "SELECT DISTINCT MetricName FROM otel_metrics_gauge WHERE MetricName LIKE 'otelcol%'").split())
        print("sum names:", names_sum)
        print("gauge names:", names_gauge)
        check(set(names_sum) <= {"krateo_collector_audit_records_lost", "krateo_collector_records_lost"} and names_sum, "the loss counters arrive under the two krateo_collector_* names")
        check({"otelcol_exporter_queue_size", "otelcol_exporter_queue_capacity"} <= set(names_gauge), "the queue size and capacity arrive as gauges under the collector's own names")
        check(not any(n.endswith("_total") for n in names_sum + names_gauge), "no name ends in _total (the OTLP path does not add it)")
        prom_names = {k.split("{")[0] for k in prom(mport)}
        print("pull endpoint (:8888) has:", sorted(n for n in prom_names if "send_failed" in n or "enqueue_failed" in n or "refused" in n or "queue_" in n))
        attrs = ch_query(ch, pw, "SELECT DISTINCT mapKeys(Attributes) FROM otel_metrics_sum WHERE MetricName LIKE 'krateo_collector%' FORMAT TSV")
        print("attribute keys of the loss counters:", sorted(set(attrs.split())))
        rattrs = ch_query(ch, pw, "SELECT DISTINCT mapKeys(ResourceAttributes) FROM otel_metrics_sum WHERE MetricName LIKE 'krateo_collector%' LIMIT 1 FORMAT TSV")
        print("resource attribute keys:", sorted(set(rattrs.split())))
        series_q = ("SELECT count() FROM (SELECT DISTINCT MetricName, Attributes, ResourceAttributes FROM {t} WHERE MetricName IN {names})")
        n_sum = int(ch_query(ch, pw, series_q.format(t="otel_metrics_sum", names="('krateo_collector_audit_records_lost','krateo_collector_records_lost')")).strip() or 0)
        n_gauge = int(ch_query(ch, pw, series_q.format(t="otel_metrics_gauge", names="('otelcol_exporter_queue_size','otelcol_exporter_queue_capacity')")).strip() or 0)
        series = n_sum + n_gauge
        n_exp = len([e for e in cfg["exporters"] if isinstance(cfg["exporters"][e], dict)])
        n_exp_full = len([e for e in relay["exporters"] if e != "debug"])
        n_rx_full = len(relay["receivers"])
        print(f"SERIES on this reduced collector: {series} (sums {n_sum}, gauges {n_gauge}); exporters run {n_exp}, in the full render {n_exp_full}; receivers in the full render {n_rx_full}")
        check(0 < series <= 120, f"the number of series is bounded ({series}, ceiling 120 for a node agent)")
        rows = int(ch_query(ch, pw, "SELECT count() FROM otel_metrics_sum WHERE MetricName LIKE 'krateo_collector%' AND TimeUnix > now() - INTERVAL 30 SECOND").strip() or 0)
        print(f"rows of loss counters in the last 30 s: {rows} (one export every {INTERVAL} s)")

        # ---- the control: nothing lost while ClickHouse is up --------------------------------------------
        check(lost(ch, pw) == 0, "control: no audit record counted as not stored while ClickHouse is up (the counter is 0, not absent)")

        # ---- 2. a loss is counted -----------------------------------------------------------------------
        print("--- 2/3. ClickHouse stopped for", OUTAGE, "s")
        time.sleep(60)
        SER = ("SELECT count() / greatest(1, uniqExact(MetricName, Attributes, ResourceAttributes)) FROM otel_metrics_sum "
               "WHERE MetricName LIKE 'krateo_collector%' AND TimeUnix > now() - INTERVAL 60 SECOND")
        base_rows = float(ch_query(ch, pw, SER).strip() or 0)
        print("rows per series per minute before the outage:", base_rows)
        m_before = prom(mport)
        accepted_key = next((k for k in m_before if k.startswith("otelcol_receiver_accepted_metric_points") and 'receiver="otlp/self"' in k), None)
        sh("docker", "stop", ch)
        t0 = time.time()
        N = 200
        post(port, audit_batch("lost", N))
        minutes = []
        lines_prev = len(sh("docker", "logs", col, check=False).stderr.splitlines())
        acc_prev = prom(mport).get(accepted_key, 0) if accepted_key else 0
        while time.time() - t0 < OUTAGE:
            time.sleep(min(60, max(1, OUTAGE - (time.time() - t0))))
            lines = len(sh("docker", "logs", col, check=False).stderr.splitlines())
            acc = prom(mport).get(accepted_key, 0) if accepted_key else 0
            minutes.append((lines - lines_prev, acc - acc_prev))
            lines_prev, acc_prev = lines, acc
        print("per interval during the outage (collector log lines, self-metric points accepted):", minutes)
        if len(minutes) >= 3 and accepted_key:
            first, last = minutes[0], minutes[-1]
            check(last[1] <= first[1] * 1.5 + 2, f"no loop: the self-metric points accepted per minute do not grow ({first[1]:.0f} -> {last[1]:.0f})")
            check(last[0] <= first[0] * 2 + 20, f"no loop: the collector's own log lines per minute do not grow ({first[0]} -> {last[0]})")
        else:
            print("(outage too short for the growth comparison)")
        m_down = prom(mport)
        send_failed = sum(v for k, v in m_down.items() if k.startswith("otelcol_exporter_send_failed_log_records") and 'exporter="clickhouse/audit"' in k)
        print(f"the collector's own :8888 says clickhouse/audit send_failed_log_records = {send_failed:.0f} (sent {N} while down)")
        check(send_failed >= N, "during the outage the audit exporter's send_failed counter is at least the records sent into it")

        sh("docker", "start", ch)
        for _ in range(120):
            if ch_query(ch, pw, "SELECT 1").strip() == "1":
                break
            time.sleep(1)
        time.sleep(INTERVAL * 4 + 10)
        got = lost(ch, pw, reason="send_failed")
        print(f"krateo_collector_audit_records_lost{{reason=send_failed}} in ClickHouse after recovery: {got:.0f}")
        check(got >= N, f"after ClickHouse is back the count reaches it: {got:.0f} >= {N} audit records not stored")
        # the same loss, as an increase over a window that holds the pre-outage point and the post-outage point, and over one that does not
        post(port, audit_batch("after", 20))
        time.sleep(240)
        rows_after = float(ch_query(ch, pw, SER).strip() or 0)
        check(abs(rows_after - base_rows) <= max(1, base_rows * 0.34), f"rows per series per minute after the outage equal those before it ({base_rows} before, {rows_after} after; a new series appears at the first loss, so the total is not compared)")
        mx = ch_query(ch, pw, "SELECT max(Value) FROM otel_metrics_sum WHERE MetricName='krateo_collector_audit_records_lost' AND TimeUnix > now() - INTERVAL 60 SECOND").strip()
        print("the cumulative value in the last 60 s window (what a `max` alert sees):", mx)
        check(float(mx or 0) >= N, "a window that holds only post-recovery points still shows the loss with `max`")

        # ---- 4. the limit: a restart during an outage loses the counters --------------------------------
        print("--- 4. the limit: a collector restarted during the outage")
        post(port, audit_batch("lost2", N))
        before = lost(ch, pw, reason="send_failed")
        sh("docker", "stop", ch)
        post(port, audit_batch("lost3", N))
        time.sleep(RETRY + INTERVAL + 5)
        # a collector cannot start while ClickHouse is away (its exporters create their tables at start): ClickHouse first
        sh("docker", "stop", col)
        sh("docker", "start", ch)
        for _ in range(120):
            if ch_query(ch, pw, "SELECT 1").strip() == "1":
                break
            time.sleep(1)
        sh("docker", "start", col)
        time.sleep(INTERVAL * 4 + 15)
        pod_now = lost(ch, pw, reason="send_failed")
        print(f"cumulative send_failed summed over the series: {before:.0f} before, {pod_now:.0f} after the restart")
        # after a restart the counter starts again at 0 for the same series: the records not stored in the 2nd outage are in no row
        newest = ch_query(ch, pw, "SELECT max(Value) FROM otel_metrics_sum WHERE MetricName='krateo_collector_audit_records_lost' AND Attributes['reason']='send_failed' AND TimeUnix > now() - INTERVAL 30 SECOND").strip()
        print("the newest value after the restart:", newest)
        check(pod_now <= before + 0.5, f"the LIMIT holds: the {N} records not stored in the second outage are in no counter ({before:.0f} before, {pod_now:.0f} after)")
        check(float(newest or 0) < N * 2, "the LIMIT holds: records dropped just before a restart are in no counter afterwards (the series started again from 0)")
    finally:
        for n in names[::-1]:
            if fails:
                print(f"--- logs of {n} (tail)\n" + sh("docker", "logs", "--tail", "30", n, check=False).stderr[-2500:])
            sh("docker", "rm", "-f", n, check=False)
        sh("docker", "network", "rm", net, check=False)
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)", flush=True)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
