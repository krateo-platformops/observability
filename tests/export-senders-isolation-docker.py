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

Run: python3 tests/export-senders-isolation-docker.py [repo-root]   (env: KEEP_LOGS=1 prints the agent's log tail)
Needs docker and helm. Exit 0 = all passed.
"""
import itertools
import json
import os
import pathlib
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


def drive(client, kind, root, counter):
    """One kind of OTLP input: REQS requests, RATE per second, PER_REQ records each, ids from the shared counter."""
    fixture = L.gateway_fixture(root)
    start = time.time()
    for i in range(REQS):
        due = start + i / RATE
        time.sleep(max(0.0, due - time.time()))
        ids = [next(counter) for _ in range(PER_REQ)]
        if kind == "audit":
            body = L.log_req("core-provider", "github.com/krateo-platformops/core-provider/audit", [L.audit_lr(f"a-{n}") for n in ids])
            client.send("/v1/logs", body)
        elif kind == "gateway":
            # the three real records in turn: one refused hop, two acting hops (which logs/gateway-audit projects)
            rls = []
            for j, n in enumerate(ids):
                res, scope, lr = fixture[(i * PER_REQ + j) % 3]
                rls.append({"resource": res, "scopeLogs": [{"scope": scope, "logRecords": [L.gateway_lr(lr, f"g-{n}")]}]})
            client.send("/v1/logs", {"resourceLogs": rls})
        else:
            dps = [{"timeUnixNano": L.now_ns(), "asDouble": float(n), "attributes": [L.kv("seq", str(n))]} for n in ids]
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
            check(("batch" not in route[3]) == gone and (gone or route[3] == ["batch"]),
                  f"[{label}] pipeline {p}: its export pipeline {route[2]} has processors {route[3]}" + (" (the falsifier took the batch out)" if gone else " (batch, as rendered)"))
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
            threads = [threading.Thread(target=drive, args=(client, k, root, counter)) for k in ("audit", "gateway", "metric")]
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
            if want_export:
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
            refused_by_receiver = sum(v for n, l, v in rows if n.startswith("otelcol_receiver_refused_") and l.get("receiver", "").startswith("otlp"))
            n_audit = REQS * PER_REQ
            r = {"label": label, "mode": mode, "kind": kind, "load_s": load_s, "requests": client.sent, "retries": client.retries,
                 "gave_up": client.gave_up, "records_otlp": 3 * REQS * PER_REQ, "rate": 3 * REQS * PER_REQ / load_s,
                 "enqueue_failed": total(ctr, "otelcol_exporter_enqueue_failed_"), "send_failed": total(ctr, "otelcol_exporter_send_failed_"),
                 "enqueue_failed_audit": total(ctr, "otelcol_exporter_enqueue_failed_", "otlp_grpc/export-audit"),
                 "send_failed_audit": total(ctr, "otelcol_exporter_send_failed_", "otlp_grpc/export-audit"),
                 "sent_ok": total(ctr, "otelcol_exporter_sent_"), "receiver_refused": refused_by_receiver, "counters": ctr}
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
          f"sent_ok {r['sent_ok']:.0f}; receiver_refused {r['receiver_refused']:.0f}; client resends {r['retries']}"
          + (f"; sink accepted {r['accepted']} connections" if 'accepted' in r else "")
          + f"; rows audit {r['audit']}, gateway {r['gateway']}, metric {r['metric']}, file {r['file']}, scrape {r['scrape']}", flush=True)
    if r["mode"] == "off":
        check(not r["counters"], f"[{lab}] there is no otlp_grpc/export exporter: no counter for it ({len(r['counters'])})")
        return
    check(r["send_failed"] > 0, f"[{lab}] the exporter did try and fail: send_failed {r['send_failed']:.0f} (a run that never reached the exporter proves nothing)")
    if r["mode"] == "blackhole":
        check(r.get("accepted", 0) > 0, f"[{lab}] the black hole accepted connections ({r.get('accepted', 0)}), so the exports waited rather than being refused")
    if kind == "normal":
        check(r["enqueue_failed"] == 0, f"[{lab}] otelcol_exporter_enqueue_failed_* for otlp_grpc/export stayed 0 ({r['enqueue_failed']:.0f})")
        check(r["receiver_refused"] == 0, f"[{lab}] the agent's otlp receiver refused nothing, so no client was told to resend ({r['receiver_refused']:.0f})")
    elif kind == "stress":
        # The stress batches arrive faster than a black hole can take them (consumers / timeout = 5 per second per signal), so the
        # export queue DOES overflow there: that is what makes the run a test. What must hold is that it stays the export's problem.
        if r["mode"] == "blackhole":
            check(r["enqueue_failed"] > 0, f"[{lab}] the stress really overflowed the export queue ({r['enqueue_failed']:.0f} records refused at enqueue)")
        else:
            check(r["enqueue_failed"] == 0, f"[{lab}] a refusing endpoint never fills the queue, even at stress ({r['enqueue_failed']:.0f})")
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
    only = (sys.argv[2].split(",") if len(sys.argv) > 2 else list(SCENARIOS))
    if only[0] != "off":
        only = ["off"] + only  # the export-off run is the baseline every other run is compared with
    for key in only:
        run_scenario(root, *SCENARIOS[key])
    print("\nsummary (rows found / expected, enqueue failures, send failures):")
    for r in RESULTS:
        print(f"  {r['label']:42s} audit {r['audit'][0]}/{REQS * PER_REQ} gw {r['gateway'][0]}/{REQS * PER_REQ} metric {r['metric'][0]}/{REQS * PER_REQ} "
              f"file {r['file'][0]}/{FILE_LINES} scrape {r['scrape'][0]}/{r['scrape_served']}  enqueue_failed {r['enqueue_failed']:.0f}  send_failed {r['send_failed']:.0f}")
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
