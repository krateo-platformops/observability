#!/usr/bin/env python3
"""Isolation of the export copy: a dead or slow export collector must not change what reaches ClickHouse.

The feature adds an exporter, otlp_grpc/export, to the pipelines of otel-collector-daemonset that write ClickHouse tables.
A pipeline hands each batch to every exporter in it, and an error from ANY of them goes back to the receiver. An OTLP
client answers such an error by sending the batch again, and the ClickHouse exporter, which had already written it,
writes it a second time. So the question this test measures, not assumes, is whether a refused or a black-holed export
endpoint can ever produce that error. (The collector's sending queue returns an error to the pipeline when it is FULL.)

What runs: the node agent's config as the chart renders it with exportCollector set (pipelines logs, logs/audit,
logs/gateway, logs/gateway-audit, logs/gateway-audit-excluded, metrics/otlp, metrics/clickhouse and the counter pipelines),
in the chart's collector image, writing to a real ClickHouse (clickhouse-server 26.10.3.7). Changed from the render:
k8sattributes (needs the API server) is out (so the pushed-identity transforms around it see an unresolved sender: claims restored, marker set), the host scrapers are out, the clickhouse scrape discovers its target from a
file instead of the API, and, in the stress runs only, the batch processor's settings. The ClickHouse container carries
the DNS name the exporters dial as a network alias, so their endpoints are as rendered.

Four kinds of input, all with an id that is unique per record:
  * OTLP logs (audit records, which go to krateo_audit, and gateway access-log records from the real fixture, which go to
    otel_logs and are projected into krateo_audit) and OTLP metrics, sent over OTLP/HTTP by a client that, like a real
    exporter, sends a request again whenever it does not get a 200, at ~30 requests/s for 30 s;
  * a file log: CRI lines appended under /var/log/pods, read by the filelog receiver (which retries a refused batch);
  * a scraper: the prometheus/clickhouse receiver scraping a stand-in that serves a counter, every 2 s.
Five runs: export off; export on with the endpoint refusing connections; export on with an endpoint that accepts
connections and never answers (a black hole: every export waits its full timeout); then the refusing and black-hole runs
again with the batch processors cut to 50 records / 50 ms, so batches are produced far faster than a black hole can
take them (the stress runs). Each run asserts, per table, that the rows are all there and none twice, that they equal the
export-off run, and reads the agent's own metrics for the enqueue and send failures of otlp_grpc/export.

The copy is repeated briefly (1 s to 5 s apart, at most 120 s) from a queue of 4 MiB for each signal. In these five runs the endpoint never comes back,
so the proof that the exporter tried is what waits in its queue; the stress records carry 6000 bytes of filling, so that the queue does overflow.
The FALSIFIER keeps the settings of before (one try, 100 batches) besides taking the batch step away: a client gets its answer in seconds there.

THE INTERRUPTION RUNS ("away"): the same agent with the memory of its pod (512 MiB, GOMEMLIMIT as rendered), three kinds of input, each on a queue of
its own (audit records, metric points, lines of a file), and a collector in the place of the export that writes down what it is given. It is taken
away while records are sent, and comes back at the same address:
  away-30s         stopped for 30 s: 0 missing at the export, 0 counted by the sender, the store complete and nothing in it twice;
  away-30s-before  the control, the settings of before 0.1.74: some are missing at the export, and the store is complete all the same;
  away-30s-store   the same 30 s while the store is stopped too (65 s around it): 0 missing at the export and in the store;
  away-10m         stopped for 10 minutes with more than the queue holds: the store's rows and its delay as before, the queue full and never above
                   its size, what is missing at the export is exactly what the sender counted, memory below 90 % of the limit;
  frozen-10m       the same with an export that accepts connections and does not answer: nothing is missing that was not counted (a record can be
                   counted and have arrived: the export took it and did not answer in time);
  large            40 records of 90 kB in one request arrive at an export that takes 3 MiB; a single record of 3.4 MiB does not, the records around it do. The
                   collector says so in its log and in no counter.

Run: python3 tests/export-senders-isolation-docker.py [repo-root] [run,run,...]   (env: KEEP_LOGS=1 prints the agent's log tail)
The first five runs and the falsifier take about 10 minutes, the interruption runs about 45. Needs docker and helm. Exit 0 = all passed.
"""
import itertools
import json
import math
import os
import pathlib
import re
import sys
import threading
import time

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
import export_senders_lib as L  # noqa: E402

CHART = "daemonset"
PIPES = ["logs", "logs/audit", "logs/gateway", "logs/gateway-audit", "logs/gateway-audit-excluded",
         "logs/gateway-refused-hop", "metrics/otlp", "metrics/clickhouse", "metrics/gateway-audit-excluded",
         "metrics/gateway-refused-hop"]
# The load: requests per kind, requests per second per kind, records per request.
REQS, RATE, PER_REQ = 300, 10, 5          # 30 s; 3 kinds x 10 req/s x 5 records = 150 records/s over OTLP
FILE_LINES, FILE_RATE = 300, 10           # file lines, per second
SCRAPE_SECONDS = 30
STRESS_BATCH = {"send_batch_size": 50, "timeout": "50ms"}
STRESS_FILL = "x" * 6000                 # so that a stress run sends more than the 4 MiB the export queue holds
FAILS = []
RESULTS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


BLACKHOLE = r"""
import socket, threading, time
n = [0]
def drain(c):
    try:
        while c.recv(65536):
            pass
    except OSError:
        pass
def serve(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port)); s.listen(256)
    while True:
        c, _ = s.accept(); n[0] += 1
        threading.Thread(target=drain, args=(c,), daemon=True).start()
for p in (4317, 4319):
    threading.Thread(target=serve, args=(p,), daemon=True).start()
last = -1
while True:
    time.sleep(1)
    if n[0] != last:
        last = n[0]; print("accepted", n[0], flush=True)
"""
REFUSE = "import time; time.sleep(100000)"
METRICS_SRC = r"""
import http.server
n = [0]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        n[0] += 1
        b = ("# TYPE ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes gauge\n"
             "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes %d\n"
             "# TYPE ClickHouseAsyncMetrics_FilesystemMainPathTotalBytes gauge\n"
             "ClickHouseAsyncMetrics_FilesystemMainPathTotalBytes 100\n" % n[0]).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        print("served", n[0], flush=True)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("0.0.0.0", 9363), H).serve_forever()
"""
SCRAPE_METRIC = "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes"


class Client:
    """Sends each request until it gets a 200, as an OTLP exporter does; counts what it had to resend."""

    def __init__(self, port):
        self.port = port
        self.sent = 0
        self.retries = 0
        self.gave_up = 0
        self.lock = threading.Lock()

    def send(self, path, body):
        for attempt in range(300):
            try:
                if L.post(self.port, path, body) == 200:
                    with self.lock:
                        self.sent += 1
                        self.retries += attempt
                    return
            except OSError:
                pass
            time.sleep(0.05)
        with self.lock:
            self.gave_up += 1


def drive(client, kind, root, counter, fill=""):
    """One kind of OTLP input: REQS requests, RATE per second, PER_REQ records each, ids from the shared counter."""
    fixture = L.gateway_fixture(root)
    more = [L.kv("fill", fill)] if fill else []
    start = time.time()
    for i in range(REQS):
        due = start + i / RATE
        time.sleep(max(0.0, due - time.time()))
        ids = [next(counter) for _ in range(PER_REQ)]
        if kind == "audit":
            body = L.log_req("core-provider", "github.com/krateo-platformops/core-provider/audit", [dict(lr, attributes=lr["attributes"] + more) for lr in (L.audit_lr(f"a-{n}") for n in ids)])
            client.send("/v1/logs", body)
        elif kind == "gateway":
            # the three real records in turn: one refused hop, two acting hops (which logs/gateway-audit projects)
            rls = []
            for j, n in enumerate(ids):
                res, scope, lr = fixture[(i * PER_REQ + j) % 3]
                rls.append({"resource": res, "scopeLogs": [{"scope": scope, "logRecords": [dict(g, attributes=g["attributes"] + more) for g in [L.gateway_lr(lr, f"g-{n}")]]}]})
            client.send("/v1/logs", {"resourceLogs": rls})
        else:
            dps = [{"timeUnixNano": L.now_ns(), "asDouble": float(n), "attributes": [L.kv("seq", str(n))] + more} for n in ids]
            body = {"resourceMetrics": [{"resource": {"attributes": [L.kv("service.name", "export-test")]},
                                         "scopeMetrics": [{"scope": {"name": "export.test"},
                                                           "metrics": [{"name": "export.test.gauge", "gauge": {"dataPoints": dps}}]}]}]}
            client.send("/v1/metrics", body)


def write_file_logs(podsdir, n_lines, rate):
    d = podsdir / "testns_filepod_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / "app"
    d.mkdir(parents=True)
    f = d / "0.log"
    start = time.time()
    with open(f, "a") as fh:
        for i in range(n_lines):
            time.sleep(max(0.0, start + i / rate - time.time()))
            ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".000000000Z"
            fh.write(f"{ts} stdout F fl-{i}\n")
            fh.flush()


def exporter_counters(rows, exporters=("otlp_grpc/export", "otlp_grpc/export-audit")):
    out = {}
    for name, labels, val in rows:
        if labels.get("exporter") in exporters and name.startswith("otelcol_exporter_"):
            out[name + "{exporter=" + labels["exporter"] + "}"] = val
    return out


def total(counters, prefix, exporter=None):
    return sum(v for k, v in counters.items() if k.startswith(prefix) and (exporter is None or k.endswith("{exporter=" + exporter + "}")))


def run_scenario(root, label, mode, kind):
    """mode: off | refused | blackhole. kind: normal | stress (tiny batches) | falsifier (stress, and no batch processor on
    logs/gateway: the one change that lets an export refusal reach the receiver). Returns the measured numbers."""
    stress = kind != "normal"
    print(f"--- {label}", flush=True)
    values = None if mode == "off" else L.export_values()
    relay, image, _ = L.render_chart(root, "otel-collector-" + CHART, values)
    cfg = L.reduce_config(relay, PIPES, file_sd={"prometheus/clickhouse": "2s"}, batch=STRESS_BATCH if stress else None,
                          no_batch=("logs/gateway",) if kind == "falsifier" else ())
    if kind == "falsifier":
        settings_before(cfg, batch=False)
    want_export = mode != "off"
    # Where the copy leaves: a pipeline with a batch processor of its own names the export exporter itself; one without (the ClickHouse
    # exporters batch) sends it through a forward connector into a pipeline of its own (processors [batch], then the exporter). Both
    # routes are checked for each pipeline that carries the copy, and the falsifier must really have taken the batch out of that route.
    for p in ("logs", "logs/gateway", "metrics/otlp", "metrics/clickhouse", "metrics/gateway-audit-excluded", "metrics/gateway-refused-hop"):
        route = L.export_route(cfg, p)
        own_batch = "batch" in cfg["service"]["pipelines"][p].get("processors", [])
        if not want_export:
            check(route is None, f"[{label}] pipeline {p}: no export exporter and no export connector in the config under test ({route})")
            continue
        want = "direct" if own_batch else "shield"
        check(route is not None and route[0] == want and route[1] == "otlp_grpc/export",
              f"[{label}] pipeline {p}: the copy leaves by otlp_grpc/export, {want} ({route})")
        if route is not None and route[0] == "shield":
            gone = kind == "falsifier" and p == "logs/gateway"
            check((L.EXPORT_BATCH not in route[3]) == gone and (gone or route[3] == [L.EXPORT_BATCH]),
                  f"[{label}] pipeline {p}: its export pipeline {route[2]} has processors {route[3]}" + (" (the falsifier took the batch out)" if gone else " (batch/export, as rendered)"))
    with L.Rig("expiso") as rig:
        ch = L.ClickHouse(rig)
        ch.make_tables(root)
        work = rig.tmpdir()
        pods = rig.tmpdir()
        (work / "otel.yaml").write_text(ottl_text.dump(cfg))
        (work / "targets-prometheus-clickhouse.json").write_text(json.dumps([{"targets": ["metrics-src:9363"], "labels": {
            "__meta_kubernetes_pod_ip": "metrics-src", "__meta_kubernetes_pod_container_port_name": "prometheus",
            "__meta_kubernetes_namespace": "krateo-system", "__meta_kubernetes_pod_name": "ch-0"}}]))
        sink = None
        if mode == "refused":
            sink = rig.run("sink", L.PY_IMAGE, "python3", "-c", REFUSE, alias=L.EXPORT_HOST)
        elif mode == "blackhole":
            sink = rig.run("sink", L.PY_IMAGE, "python3", "-c", BLACKHOLE, alias=L.EXPORT_HOST)
        src = rig.run("metrics-src", L.PY_IMAGE, "python3", "-c", METRICS_SRC, alias="metrics-src")
        agent = rig.run("agent", image, "--config=/cfg/otel.yaml", ports=(4318, 8888), env=L.collector_env(ch),
                        mounts=[f"{work}:/cfg:ro", f"{pods}:/var/log/pods:ro"])
        otlp_port, tel_port = rig.host_port(agent, 4318), rig.host_port(agent, 8888)
        try:
            wait = L.wait_until
            wait(lambda: L.port_open(otlp_port), "the agent's OTLP port", 60)
            need = {"otel_logs", "krateo_audit", "otel_metrics_gauge"}
            wait(lambda: need <= ch.tables(), f"tables {sorted(need)}", 90)
            time.sleep(3)
            client = Client(otlp_port)
            counter = itertools.count(1)
            threads = [threading.Thread(target=drive, args=(client, k, root, counter, STRESS_FILL if stress and kind != "falsifier" else "")) for k in ("audit", "gateway", "metric")]
            threads.append(threading.Thread(target=write_file_logs, args=(pods, FILE_LINES, FILE_RATE)))
            t0 = time.time()
            for t in threads:
                t.start()
            time.sleep(SCRAPE_SECONDS)
            rig.stop(src)
            for t in threads:
                t.join()
            load_s = time.time() - t0
            served = int(rig.logs(src).strip().splitlines()[-1].split()[-1]) if rig.logs(src).strip() else 0
            time.sleep(8 if stress else 14)
            if kind == "falsifier":
                # let the export queue drain (a black hole takes timeout x queue depth / consumers) before reading counters
                def drained():
                    q = [v for n, l, v in L.telemetry(tel_port) if n == "otelcol_exporter_queue_size" and l.get("exporter", "").startswith("otlp_grpc/export")]
                    return all(v == 0 for v in q)
                try:
                    wait(drained, "the export queue to drain", 60)
                except SystemExit:
                    print("note: the export queue had not drained after 60 s", flush=True)
            time.sleep(2)
            rows = L.telemetry(tel_port)
            ctr = exporter_counters(rows)
            waiting = {l["exporter"]: 0 for n, l, v in rows if n == "otelcol_exporter_queue_size" and l.get("exporter", "").startswith("otlp_grpc/export")}
            for n, l, v in rows:
                if n == "otelcol_exporter_queue_size" and l.get("exporter") in waiting:
                    waiting[l["exporter"]] += v
            refused_by_receiver = sum(v for n, l, v in rows if n.startswith("otelcol_receiver_refused_") and l.get("receiver", "").startswith("otlp"))
            n_audit = REQS * PER_REQ
            r = {"label": label, "mode": mode, "kind": kind, "load_s": load_s, "requests": client.sent, "retries": client.retries,
                 "gave_up": client.gave_up, "records_otlp": 3 * REQS * PER_REQ, "rate": 3 * REQS * PER_REQ / load_s,
                 "enqueue_failed": total(ctr, "otelcol_exporter_enqueue_failed_"), "send_failed": total(ctr, "otelcol_exporter_send_failed_"),
                 "enqueue_failed_audit": total(ctr, "otelcol_exporter_enqueue_failed_", "otlp_grpc/export-audit"),
                 "send_failed_audit": total(ctr, "otelcol_exporter_send_failed_", "otlp_grpc/export-audit"),
                 "waiting": waiting, "sent_ok": total(ctr, "otelcol_exporter_sent_"), "receiver_refused": refused_by_receiver, "counters": ctr}
            q = ch.q
            r["audit"] = tuple(int(x) for x in q("SELECT count(), uniqExact(LogAttributes['t']) FROM krateo_audit WHERE LogAttributes['t'] LIKE 'a-%'").split())
            r["gateway"] = tuple(int(x) for x in q("SELECT count(), uniqExact(LogAttributes['t']) FROM otel_logs WHERE LogAttributes['t'] LIKE 'g-%'").split())
            r["gw_audit_rows"] = int(q("SELECT count() FROM krateo_audit WHERE LogAttributes['t'] = ''"))
            r["metric"] = tuple(int(x) for x in q("SELECT count(), uniqExact(Value) FROM otel_metrics_gauge WHERE MetricName = 'export.test.gauge'").split())
            r["file"] = tuple(int(x) for x in q("SELECT count(), uniqExact(Body) FROM otel_logs WHERE Body LIKE 'fl-%'").split())
            r["scrape"] = tuple(int(x) for x in q(f"SELECT count(), uniqExact(Value) FROM otel_metrics_gauge WHERE MetricName = '{SCRAPE_METRIC}'").split())
            r["scrape_served"] = served
            if os.environ.get("KEEP_LOGS") == "2":
                print(q("SELECT ServiceName, ScopeName, count() FROM otel_logs GROUP BY 1, 2 FORMAT TSV"))
                print(q("SELECT ServiceName, ScopeName, count() FROM krateo_audit GROUP BY 1, 2 FORMAT TSV"))
            if mode == "blackhole":
                acc = rig.logs(sink).strip().splitlines()
                r["accepted"] = int(acc[-1].split()[-1]) if acc else 0
            RESULTS.append(r)
            report(r, n_audit)
        finally:
            if os.environ.get("KEEP_LOGS") == "1":
                print(rig.logs(agent, 40)[-5000:])
            if os.environ.get("KEEP_LOGS") == "2":
                seen = {}
                for ln in rig.logs(agent).splitlines():
                    parts = ln.split("\t")
                    if len(parts) > 3 and parts[1] in ("error", "warn"):
                        seen.setdefault((parts[1], parts[3]), [0, ln[-400:]])[0] += 1
                for (lvl, msg), (n, ln) in sorted(seen.items(), key=lambda kv: -kv[1][0])[:12]:
                    print(f"agent log {lvl} x{n}: {msg} | ...{ln}")
    return RESULTS[-1]


def report(r, n):
    lab, kind = r["label"], r["kind"]
    falsifier = kind == "falsifier"
    check(r["gave_up"] == 0, f"[{lab}] every OTLP request was eventually accepted (sent {r['requests']}, resent {r['retries']} times, gave up {r['gave_up']})")
    if not falsifier:
        check(r["audit"] == (n, n), f"[{lab}] krateo_audit has the {n} audit records, none twice (rows, distinct): {r['audit']}")
        check(r["gateway"] == (n, n), f"[{lab}] otel_logs has the {n} gateway access-log records, none twice: {r['gateway']}")
        check(r["metric"] == (n, n), f"[{lab}] otel_metrics_gauge has the {n} OTLP metric points, none twice: {r['metric']}")
        check(r["file"] == (FILE_LINES, FILE_LINES), f"[{lab}] otel_logs has the {FILE_LINES} file-log lines (filelog), none twice: {r['file']}")
        s = r["scrape"]
        check(s[0] == s[1] and abs(s[1] - r["scrape_served"]) <= 2 and r["scrape_served"] > 5,
              f"[{lab}] every scrape of the scraper-fed path is stored, none twice: rows {s[0]}, distinct {s[1]}, scrapes served {r['scrape_served']}")
        base = RESULTS[0]
        check(r["gw_audit_rows"] == base["gw_audit_rows"] == 2 * n // 3,
              f"[{lab}] krateo_audit holds the projected gateway rows (the 2 acting hops of every 3) as the export-off run ({r['gw_audit_rows']} vs {base['gw_audit_rows']})")
    print(f"     numbers [{lab}]: records over OTLP {r['records_otlp']} in {r['load_s']:.1f}s = {r['rate']:.0f}/s; "
          f"enqueue_failed {r['enqueue_failed']:.0f} (audit exporter {r['enqueue_failed_audit']:.0f}); send_failed {r['send_failed']:.0f} (audit exporter {r['send_failed_audit']:.0f}); "
          f"waiting {r['waiting']}; sent_ok {r['sent_ok']:.0f}; receiver_refused {r['receiver_refused']:.0f}; client resends {r['retries']}"
          + (f"; sink accepted {r['accepted']} connections" if 'accepted' in r else "")
          + f"; rows audit {r['audit']}, gateway {r['gateway']}, metric {r['metric']}, file {r['file']}, scrape {r['scrape']}", flush=True)
    if r["mode"] == "off":
        check(not r["counters"], f"[{lab}] there is no otlp_grpc/export exporter: no counter for it ({len(r['counters'])})")
        return
    if falsifier:
        check(r["send_failed"] > 0, f"[{lab}] the exporter did try and fail: send_failed {r['send_failed']:.0f} (a run that never reached the exporter proves nothing)")
    else:
        # the copies are repeated for 120 s, longer than this run: what proves that they reached the exporter and did not leave is what waits
        check(len(r["waiting"]) == 2 and min(r["waiting"].values()) > 0 and r["sent_ok"] == 0,
              f"[{lab}] copies wait in the queue of both export exporters and none was handed over ({r['waiting']}, sent {r['sent_ok']:.0f}; a run that never reached the exporter proves nothing)")
    if r["mode"] == "blackhole":
        check(r.get("accepted", 0) > 0, f"[{lab}] the black hole accepted connections ({r.get('accepted', 0)}), so the exports waited rather than being refused")
    if kind == "normal":
        # the gateway's records in this load are large (up to 20 kB) and can fill the 4 MiB; the audit exporter's are not
        check(r["enqueue_failed_audit"] == 0, f"[{lab}] otelcol_exporter_enqueue_failed_* for otlp_grpc/export-audit stayed 0 ({r['enqueue_failed_audit']:.0f})")
        check(r["receiver_refused"] == 0, f"[{lab}] the agent's otlp receiver refused nothing, so no client was told to resend ({r['receiver_refused']:.0f})")
    elif kind == "stress":
        # The stress sends more than the queue holds while nobody takes it, so the export queue DOES overflow, whether the endpoint refuses or
        # hangs: that is what makes the run a test. What must hold is that it stays the export's problem.
        check(r["enqueue_failed"] > r["enqueue_failed_audit"] > 0, f"[{lab}] the stress really overflowed both export queues ({r['enqueue_failed']:.0f} records refused at enqueue, {r['enqueue_failed_audit']:.0f} of them audit)")
        check(r["receiver_refused"] == 0, f"[{lab}] the batch processor kept the refusal from the otlp receiver: it refused nothing and no client resent ({r['receiver_refused']:.0f}, resends {r['retries']})")
    else:
        # Without the batch processor in front of the exporters the refusal goes straight back to the receiver: the client resends and
        # the ClickHouse exporter, which had already written the batch, writes it again. This is the hazard, shown to be real.
        check(r["enqueue_failed"] > 0 and r["receiver_refused"] > 0 and r["retries"] > 0,
              f"[{lab}] with no batch processor the refusal reached the receiver: enqueue_failed {r['enqueue_failed']:.0f}, receiver_refused {r['receiver_refused']:.0f}, client resends {r['retries']}")
        check(r["gateway"][0] > n and r["gateway"][1] == n,
              f"[{lab}] ...and the resent records are in otel_logs twice: {r['gateway'][0]} rows for {r['gateway'][1]} distinct records (expected {n})")
        check(r["audit"] == (n, n) and r["metric"] == (n, n),
              f"[{lab}] the pipelines that keep their batch processor are untouched in the same run: audit {r['audit']}, metric {r['metric']}")


# ------------------------------------------------------------------------------------------ the interruption runs --
AWAY_PIPES = ["logs", "logs/audit", "metrics/otlp"]        # audit, points and file lines: three queues, and no pipeline that makes records of its own
KINDS = {"audit": ("otlp_grpc/export-audit", "log_records"), "points": ("otlp_grpc/export", "metric_points"), "lines": ("otlp_grpc/export", "log_records")}
QUEUE = L.EXPORT_QUEUE["queue_size"]
POD_MIB = 512
EXPORT_CFG = {
    "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317"}}}, "otlp/audit": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4319"}}}},
    "exporters": {"file/main": {"path": "/out/main.jsonl", "append": True}, "file/audit": {"path": "/out/audit.jsonl", "append": True}},
    "service": {"telemetry": {"metrics": {"level": "none"}},
                "pipelines": {"logs": {"receivers": ["otlp"], "exporters": ["file/main"]}, "metrics": {"receivers": ["otlp"], "exporters": ["file/main"]},
                              "logs/audit": {"receivers": ["otlp/audit"], "exporters": ["file/audit"]}}}}


def settings_before(cfg, batch=True):
    """The export exporters as they were before 0.1.74: one try of 2 s, 100 batches, and the batch step of the store's size."""
    for name, e in cfg["exporters"].items():
        if name.startswith("otlp_grpc/export"):
            e.update({"timeout": "2s", "retry_on_failure": {"enabled": False}, "sending_queue": {"enabled": True, "queue_size": 100}})
    if batch:
        cfg["processors"][L.EXPORT_BATCH] = {"send_batch_size": 10000, "timeout": "5s"}


class Load:
    """10 requests a second of 5 records for each kind (50 lines a second in the file), until it is stopped. Every record has a number of its own."""

    def __init__(self, client, pods, fill):
        self.client, self.fill, self.end, self.sent = client, "x" * fill, threading.Event(), {k: 0 for k in KINDS}
        d = pods / "testns_filepod_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / "app"
        d.mkdir(parents=True)
        self.file = open(d / "0.log", "a")
        self.threads = [threading.Thread(target=self.go, args=(k,)) for k in KINDS]
        self.start = time.time()
        for t in self.threads:
            t.start()

    def go(self, kind):
        i = 0
        while not self.end.wait(max(0.0, self.start + i / 10 - time.time())):
            i += 1
            ids = range(self.sent[kind] + 1, self.sent[kind] + 6)
            if kind == "lines":
                now = time.time()
                ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1e9):09d}Z"
                self.file.write("".join(f"{ts} stdout F fl-{n} {self.fill}\n" for n in ids))
                self.file.flush()
            elif kind == "audit":
                lrs = [L.audit_lr(f"a-{n}") for n in ids]
                self.client.send("/v1/logs", L.log_req("core-provider", "github.com/krateo-platformops/core-provider/audit",
                                                       [dict(x, attributes=x["attributes"] + [L.kv("fill", self.fill)]) for x in lrs]))
            else:
                dps = [{"timeUnixNano": L.now_ns(), "asDouble": float(n), "attributes": [L.kv("fill", self.fill)]} for n in ids]
                self.client.send("/v1/metrics", {"resourceMetrics": [{"resource": {"attributes": [L.kv("service.name", "export-test")]}, "scopeMetrics": [
                    {"scope": {"name": "export.test"}, "metrics": [{"name": "export.test.gauge", "gauge": {"dataPoints": dps}}]}]}]})
            self.sent[kind] += 5

    def stop(self):
        self.end.set()
        for t in self.threads:
            t.join()
        self.file.close()


STORE_ROWS = ("SELECT (SELECT count() FROM krateo_audit WHERE LogAttributes['t'] LIKE 'a-%'), (SELECT uniqExact(LogAttributes['t']) FROM krateo_audit WHERE LogAttributes['t'] LIKE 'a-%'), "
              "(SELECT count() FROM otel_metrics_gauge WHERE MetricName = 'export.test.gauge'), (SELECT uniqExact(Value) FROM otel_metrics_gauge WHERE MetricName = 'export.test.gauge'), "
              "(SELECT count() FROM otel_logs WHERE Body LIKE 'fl-%'), (SELECT uniqExact(splitByChar(' ', Body)[1]) FROM otel_logs WHERE Body LIKE 'fl-%')")
STORE_DELAY = ("SELECT toUnixTimestamp64Milli(now64(3)) / 1000 - least((SELECT max(toUnixTimestamp64Milli(toDateTime64(Timestamp, 3))) FROM krateo_audit), "
               "(SELECT max(toUnixTimestamp64Milli(toDateTime64(TimeUnix, 3))) FROM otel_metrics_gauge), (SELECT max(toUnixTimestamp64Milli(toDateTime64(Timestamp, 3))) FROM otel_logs)) / 1000")


class Watch(threading.Thread):
    """Every 2 s: the store's delay (the oldest of the newest rows of the three kinds), the export queues, the memory of the agent's container."""

    def __init__(self, rig, ch, agent, port):
        super().__init__(daemon=True)
        self.rig, self.ch, self.agent, self.port, self.end = rig, ch, agent, port, threading.Event()
        self.delay, self.queue, self.memory = [], [], []
        self.start()

    def run(self):
        while not self.end.wait(2):
            now = time.time()
            try:
                self.delay.append((now, float(self.ch.q(STORE_DELAY))))
            except Exception:  # noqa: BLE001 - the store is stopped in one run
                pass
            try:
                self.queue += [(now, l["exporter"], l.get("data_type", ""), v) for n, l, v in L.telemetry(self.port)
                               if n == "otelcol_exporter_queue_size" and l.get("exporter", "").startswith("otlp_grpc/export")]
            except OSError:
                pass
            m = re.match(r"([0-9.]+)(KiB|MiB|GiB)", L.sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.agent, check=False).stdout.strip())
            if m:
                self.memory.append((now, float(m[1]) * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[m[2]]))

    def stop(self):
        self.end.set()
        self.join(60)

    def delays(self, a, b):
        got = sorted(d for t, d in self.delay if a <= t < b)
        return got[min(len(got) - 1, math.ceil(0.95 * len(got)) - 1)] if got else math.inf, len(got)


def export_up(rig, image, take_mib=None):
    """The collector in the place of the export. A container that does nothing holds the address and the name; the collector lives in its network, so it can go
    and come back at the same address, as behind a Service."""
    work, out = rig.tmpdir(), rig.tmpdir(True)
    cfg = json.loads(json.dumps(EXPORT_CFG))
    if take_mib:
        for r in cfg["receivers"].values():
            r["protocols"]["grpc"]["max_recv_msg_size_mib"] = take_mib
    (work / "export.yaml").write_text(yaml.safe_dump(cfg))
    holder = rig.run("export-address", L.PY_IMAGE, "sleep", "100000", alias=L.EXPORT_HOST)
    name = f"{rig.id}-export"
    L.sh("docker", "run", "-d", "--name", name, "--network", f"container:{holder}", "--user", "10001:10001", "-v", f"{work}:/cfg:ro", "-v", f"{out}:/out", image, "--config=/cfg/export.yaml")
    rig.containers.append(name)
    return name, out


def arrived(out):
    """{kind: {number: how often}} of what the export wrote down."""
    got = {k: {} for k in KINDS}

    def one(kind, n):
        got[kind][n] = got[kind].get(n, 0) + 1
    for f in ("main.jsonl", "audit.jsonl"):
        for line in (out / f).read_text().splitlines() if (out / f).exists() else ():
            d = json.loads(line)
            for sl in (sl for rl in d.get("resourceLogs", []) for sl in rl.get("scopeLogs", [])):
                for lr in sl.get("logRecords", []):
                    body = (lr.get("body") or {}).get("stringValue", "")
                    t = next((a["value"].get("stringValue", "") for a in lr.get("attributes", []) if a["key"] == "t"), "")
                    if t.startswith("a-"):
                        one("audit", int(t[2:]))
                    elif body.startswith("fl-"):
                        one("lines", int(body.split(" ")[0][3:]))
            for m in (m for rm in d.get("resourceMetrics", []) for sm in rm.get("scopeMetrics", []) for m in sm.get("metrics", [])):
                if m["name"] == "export.test.gauge":
                    for dp in m["gauge"]["dataPoints"]:
                        one("points", int(dp["asDouble"]))
    return got


def agent_up(root, rig, ch, before=False):
    """The node agent as rendered with the copy on, cut to three pipelines, with the memory limit and GOMEMLIMIT of its pod."""
    relay, image, docs = L.render_chart(root, "otel-collector-" + CHART, L.export_values())
    pod = next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]["containers"][0]
    limit = pod["resources"]["limits"]["memory"]
    gomem = next(e["value"] for e in pod["env"] if e["name"] == "GOMEMLIMIT")
    check(limit == f"{POD_MIB}Mi", f"the agent's container has the memory of its pod ({limit}, GOMEMLIMIT {gomem})")
    cfg = L.reduce_config(relay, AWAY_PIPES)
    want = L.export_exporter("otel-collector-" + CHART, L.EXPORT_HOST + ":4317")
    check(cfg["exporters"]["otlp_grpc/export"] == want and {L.export_route(cfg, p)[0] for p in AWAY_PIPES} == {"shield"}, "the export exporter and the way to it are as rendered")
    if before:
        settings_before(cfg)
    work, pods = rig.tmpdir(), rig.tmpdir()
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    agent = rig.run("agent", image, "--config=/cfg/otel.yaml", ports=(4318, 8888), env=dict(L.collector_env(ch), GOMEMLIMIT=gomem), mounts=[f"{work}:/cfg:ro", f"{pods}:/var/log/pods:ro"],
                    extra=["--memory", f"{POD_MIB}m", "--memory-swap", f"{POD_MIB}m"])
    port, tel = rig.host_port(agent, 4318), rig.host_port(agent, 8888)
    L.wait_until(lambda: L.port_open(port), "the agent's OTLP port", 60)
    time.sleep(3)
    return agent, image, port, tel, pods


def sender_counts(tel):
    """({kind: (given up, no room)}, refused by the otlp receiver, waiting)"""
    rows = L.telemetry(tel)
    pick = lambda e, what, s: round(sum(v for n, l, v in rows if n.startswith(f"otelcol_exporter_{what}_{s}") and l.get("exporter") == e))  # noqa: E731
    return ({k: (pick(e, "send_failed", s), pick(e, "enqueue_failed", s)) for k, (e, s) in KINDS.items()},
            sum(v for n, l, v in rows if n.startswith("otelcol_receiver_refused_")),
            sum(v for n, l, v in rows if n == "otelcol_exporter_queue_size" and l.get("exporter", "").startswith("otlp_grpc/export")))


def run_away(root, label, seconds, freeze=False, before=False, fill=400, store=False):
    print(f"--- {label}", flush=True)
    long = seconds >= 300
    with L.Rig("expaway") as rig:
        ch = L.ClickHouse(rig)
        ch.make_tables(root)
        _, image, _ = L.render_chart(root, "otel-collector-" + CHART, L.export_values())
        export, out = export_up(rig, image)
        agent, _, port, tel, pods = agent_up(root, rig, ch, before)
        client = Client(port)
        load = Load(client, pods, fill)
        watch = Watch(rig, ch, agent, tel)
        store_gone = 0.0
        try:
            time.sleep(70 if long else 25)
            check(all(min(len(v), load.sent[k]) > 0 for k, v in arrived(out).items()), f"[{label}] before the interruption records of all three kinds arrive at the export")
            if store:
                store_gone = time.time()
                rig.stop(ch.container)
                time.sleep(5)
            a = time.time()
            L.sh("docker", *(("pause", export) if freeze else ("stop", "-t", "30", export)))
            down = time.time()
            time.sleep(seconds)
            L.sh("docker", "unpause" if freeze else "start", export)
            b = time.time()
            if store:
                time.sleep(30)
                L.sh("docker", "start", ch.container)
                L.wait_until(lambda: ch.q("SELECT 1") == "1", "the store again", 120)
            print(f"     the export was away for {b - down:.0f} s ({'frozen' if freeze else 'stopped'})", flush=True)
            time.sleep(30)
            load.stop()
            sent = dict(load.sent)

            def stored():
                n = [int(x) for x in ch.q(STORE_ROWS).split()]
                return {k: (n[2 * i], n[2 * i + 1]) for i, k in enumerate(KINDS)}

            def complete():
                return all(stored()[k][1] == sent[k] for k in KINDS)
            for what, fn, limit in (("the store to have every record", complete, 240), ("the export queues to be empty", lambda: sender_counts(tel)[2] == 0, 420)):
                try:
                    L.wait_until(fn, what, limit, 2)
                except SystemExit as e:
                    print(f"     NOTE {e}", flush=True)
            time.sleep(8)
            counts, refused, waiting = sender_counts(tel)
            watch.stop()
            rows = stored()
            state = json.loads(L.sh("docker", "inspect", "-f", "{{json .State}}", agent).stdout)
            L.sh("docker", "stop", "-t", "30", export)
            got = arrived(out)
            peak = max((m for _, m in watch.memory), default=0)
            check(client.gave_up == 0 and client.retries == 0 and refused == 0, f"[{label}] the agent refused nothing and no client sent anything again (refused {refused:.0f}, sent again {client.retries}, gave up {client.gave_up})")
            check(len(watch.memory) >= 10 and 0 < peak < 0.9 * POD_MIB and state["Running"] and not state["OOMKilled"],
                  f"[{label}] the agent's memory stayed at {peak:.0f} MiB at most, below 90 % of {POD_MIB} ({len(watch.memory)} readings), and it was never ended")
            check(waiting == 0, f"[{label}] nothing waits for the export at the end ({waiting:.0f} bytes)")
            for k in KINDS:
                n, (up, full) = sent[k], counts[k]
                missing = n - len(got[k])
                twice = sum(c - 1 for c in got[k].values())
                print(f"     numbers [{label}] {k}: sent {n}; store {rows[k][0]} rows, {rows[k][1]} different; export {len(got[k])} different, {twice} extra copies, {missing} missing; "
                      f"counted by the sender: given up {up}, no room {full}", flush=True)
                check(n >= 500 and rows[k][1] == n, f"[{label}] {k}: the store has all {n} records ({rows[k][1]})")
                if store:
                    # An insert that the stop of the store itself cut off is repeated by the store's own exporter; only rows of that moment may be there twice.
                    late = twice_in_store(ch, k, store_gone - 15, a + 5)
                    check(late == 0, f"[{label}] {k}: nothing is in the store twice, but for an insert that the store's own stop cut off ({rows[k][0] - rows[k][1]} rows twice, {late} of another time)")
                else:
                    check(rows[k][0] == rows[k][1], f"[{label}] {k}: nothing is in the store twice ({rows[k][0]} rows, {rows[k][1]} different)")
                check(not set(got[k]) - set(range(1, n + 1)), f"[{label}] {k}: nothing arrived that was not sent")
                if before:
                    check(missing > 0, f"[{label}] CONTROL {k}: with the settings of before {missing} are missing at the export ({up + full} counted)")
                elif not long:
                    check(missing == 0 and up == full == 0, f"[{label}] {k}: 0 missing at the export and 0 counted by the sender ({missing}, {up}, {full})")
                elif freeze:
                    check(0 < missing <= up + full and full > 0, f"[{label}] {k}: every one of the {missing} missing records is counted ({up + full}; {up + full - missing} of the counted ones did arrive)")
                else:
                    check(missing == up + full and full > 0, f"[{label}] {k}: what is missing is exactly what was counted ({missing} missing, {up} given up, {full} without room)")
            sizes = {}
            for _, e, t, v in watch.queue:
                sizes[(e, t)] = max(v, sizes.get((e, t), 0))
            if long:
                check(len(sizes) == 3 and all(QUEUE / 2 < v <= QUEUE for v in sizes.values()), f"[{label}] each of the three queues filled up and stayed within its {QUEUE} bytes ({ {' '.join(k): int(v) for k, v in sizes.items()} })")
                delay_there, n0 = watch.delays(load.start + 20, a)
                delay_away, n1 = watch.delays(a, b)
                check(n0 >= 10 and n1 >= 100 and delay_away <= delay_there + 2, f"[{label}] the store's delay is as before: {delay_away:.1f} s with the export away, {delay_there:.1f} s with it there (95 % of {n1} and {n0} readings; 2 s more are allowed)")
            elif not before:
                check(sizes and max(sizes.values()) <= QUEUE, f"[{label}] at most {max(sizes.values(), default=0) / 1048576:.1f} of 4 MiB waited in a queue ({b - down:.0f} s away, about 50 records a second for each kind)")
        finally:
            watch.end.set()
            load.end.set()
            if os.environ.get("KEEP_LOGS"):
                print(rig.logs(agent, 40)[-5000:])


def twice_in_store(ch, kind, a, b):
    """Rows that are there more than once and were written outside [a, b]."""
    key, table, where, t = {"audit": ("LogAttributes['t']", "krateo_audit", "LogAttributes['t'] LIKE 'a-%'", "Timestamp"),
                            "points": ("Value", "otel_metrics_gauge", "MetricName = 'export.test.gauge'", "TimeUnix"),
                            "lines": ("splitByChar(' ', Body)[1]", "otel_logs", "Body LIKE 'fl-%'", "Timestamp")}[kind]
    return int(ch.q(f"SELECT count() FROM (SELECT {key} AS k, min({t}) AS at FROM {table} WHERE {where} GROUP BY k HAVING count() > 1 AND (at < toDateTime({int(a)}) OR at > toDateTime({int(b)})))"))


def run_large(root, label):
    """Requests stay below 3 MiB: the export here takes no more than that. A record that is larger by itself is left out, the ones beside it are not."""
    print(f"--- {label}", flush=True)
    with L.Rig("explarge") as rig:
        ch = L.ClickHouse(rig)
        ch.make_tables(root)
        _, image, _ = L.render_chart(root, "otel-collector-" + CHART, L.export_values())
        export, out = export_up(rig, image, take_mib=3)
        agent, _, port, tel, _ = agent_up(root, rig, ch)
        client = Client(port)

        def send(ids, size):
            lrs = [dict(x, attributes=x["attributes"] + [L.kv("fill", "x" * size)]) for x in (L.audit_lr(f"a-{n}") for n in ids)]
            client.send("/v1/logs", L.log_req("core-provider", "github.com/krateo-platformops/core-provider/audit", lrs))
        send(range(1, 41), 90000)                  # 3.6 MB: over 3 MiB together, below the 4 MiB of the queue
        time.sleep(9)
        send(range(41, 46), 100)
        send([46], int(3.4 * 1048576))             # over 3 MiB by itself
        send(range(47, 52), 100)
        L.wait_until(lambda: int(ch.q("SELECT uniqExact(LogAttributes['t']) FROM krateo_audit WHERE LogAttributes['t'] LIKE 'a-%'")) == 51, "the store to have all 51 records", 60)
        time.sleep(12)
        counts, refused, _ = sender_counts(tel)
        log = rig.logs(agent)
        L.sh("docker", "stop", "-t", "30", export)
        got = set(arrived(out)["audit"])
        check(set(range(1, 41)) <= got, f"[{label}] 40 records of 90 kB, sent as one request, arrive at an export that takes 3 MiB ({len(got & set(range(1, 41)))} of 40)")
        check(got == set(range(1, 52)) - {46}, f"[{label}] the record of 3.4 MiB does not arrive, every other one does (missing: {sorted(set(range(1, 52)) - got)})")
        check("Failed to split request." in log, f"[{label}] the collector's log says so")
        check(counts["audit"] == (0, 0) and refused == 0 and client.gave_up == 0, f"[{label}] and no counter does, as docs/export.md says ({counts['audit']}): if this turns red, the collector counts it now and the text can go")


AWAY = {
    "away-30s": lambda r: run_away(r, "export away for 30 s", 30),
    "away-30s-before": lambda r: run_away(r, "CONTROL export away for 30 s, the settings of before", 30, before=True),
    "away-30s-store": lambda r: run_away(r, "export away for 30 s while the store is away", 30, store=True),
    "away-10m": lambda r: run_away(r, "export away for 10 minutes", 600, fill=6000),
    "frozen-10m": lambda r: run_away(r, "export frozen for 10 minutes", 600, freeze=True, fill=6000),
    "large": lambda r: run_large(r, "large records"),
}
SCENARIOS = {
    "off": ("export off", "off", "normal"),
    "refused": ("export on, endpoint refusing", "refused", "normal"),
    "blackhole": ("export on, endpoint black hole", "blackhole", "normal"),
    "stress-refused": ("STRESS export on, endpoint refusing", "refused", "stress"),
    "stress-blackhole": ("STRESS export on, endpoint black hole", "blackhole", "stress"),
    "falsifier": ("FALSIFIER stress black hole, no batch on logs/gateway", "blackhole", "falsifier"),
}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    names = sys.argv[2].split(",") if len(sys.argv) > 2 else [*SCENARIOS, *AWAY]
    unknown = [n for n in names if n not in SCENARIOS and n not in AWAY]
    if unknown:
        raise SystemExit(f"no such run: {unknown}")
    only = [n for n in names if n in SCENARIOS]
    if only and only[0] != "off":
        only = ["off"] + only  # the export-off run is the baseline every other run is compared with
    for key in only:
        run_scenario(root, *SCENARIOS[key])
    for key in (n for n in names if n in AWAY):
        AWAY[key](root)
    print("\nsummary (rows found / expected, enqueue failures, send failures):")
    for r in RESULTS:
        print(f"  {r['label']:42s} audit {r['audit'][0]}/{REQS * PER_REQ} gw {r['gateway'][0]}/{REQS * PER_REQ} metric {r['metric'][0]}/{REQS * PER_REQ} "
              f"file {r['file'][0]}/{FILE_LINES} scrape {r['scrape'][0]}/{r['scrape_served']}  enqueue_failed {r['enqueue_failed']:.0f}  send_failed {r['send_failed']:.0f}")
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
