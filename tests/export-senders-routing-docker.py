#!/usr/bin/env python3
"""Where the export copy goes, with a healthy export endpoint, and what each forwarded pipeline carries.

A stand-in for the export collector (a plain collector: an otlp receiver on 4317 and an otlp/audit receiver on 4319, each
writing a file) is given the service name the senders dial. The node agent's config, as the chart renders it with
exportCollector set (endpoint and auditEndpoint) and extraOtlpLogSources listing one producer, runs in the chart's image
with the same edits as tests/export-senders-isolation-docker.py (k8sattributes out, host scrapers out, file discovery for
the two scrapes, ClickHouse and the tail-sampler exporter replaced by `nop`, the span-metrics flush shortened to 2 s).
Inputs of every kind are sent and the test reads what each port of the stand-in received:

  1. each forwarded pipeline's data arrives on the right port: logs, gateway access logs, listed OTLP sources, file logs,
     OTLP metrics, both scrapes, the SLO span metrics and the two gateway counters on 4317; the audit records and the
     gateway's projected audit records on 4319 and nowhere else; a record no pipeline keeps arrives nowhere;
  2. audit never reaches the logs port, and nothing but audit reaches the audit port;
  3. the resource attribute k8s.namespace.name, which the export collector filters on: for each forwarded pipeline, whether
     the data that arrives carries it, as far as the pipeline itself puts it there (k8sattributes cannot run here: it
     needs the API server, so for the pipelines that have it the test reads the rendered processor instead). Each pipeline
     is classified, the classification is asserted, and the ones that cannot carry it are the findings;
  4. otel-collector-tailsampling with the key set forwards the traces it keeps, and the resource attributes arrive intact;
  5. every rendered config is valid for the image its chart ships (otelcol validate), and the Krateo collector image that
     otel-collector-deployment ships carries the otlp exporter its export copy names.

Run: python3 tests/export-senders-routing-docker.py [repo-root]
Needs docker and helm. Exit 0 = all passed.
"""
import copy
import json
import os
import pathlib
import sys
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
import export_senders_lib as L  # noqa: E402

FAILS = []
NS = "testns"
FORGED = "forged-ns"
MARK = "krateo.identity.unverified"
FORWARDED = ["logs", "logs/gateway", "logs/otlp-sources", "metrics/otlp", "metrics/slo", "metrics/agentgateway", "metrics/clickhouse",
             "metrics/gateway-audit-excluded", "metrics/gateway-refused-hop"]
AUDIT = ["logs/audit", "logs/gateway-audit"]
PIPES = FORWARDED + AUDIT + ["logs/gateway-audit-excluded", "logs/gateway-refused-hop", "traces/slo"]
SOURCES = {"opentelemetry-collector": {"config": {"extraOtlpLogSources": [{"serviceName": "krateo-llm-relay", "scopeName": "krateo.llm.relay"}]}}}
AUDIT_SCOPE = "github.com/krateo-platformops/observability/gateway-audit"

STAND_IN = {
    "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317"}}},
                  "otlp/audit": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4319"}}}},
    "exporters": {"file/main": {"path": "/out/main.jsonl", "flush_interval": "1s"},
                  "file/audit": {"path": "/out/audit.jsonl", "flush_interval": "1s"}},
    "service": {"pipelines": {
        "logs": {"receivers": ["otlp"], "exporters": ["file/main"]},
        "metrics": {"receivers": ["otlp"], "exporters": ["file/main"]},
        "traces": {"receivers": ["otlp"], "exporters": ["file/main"]},
        "logs/audit": {"receivers": ["otlp/audit"], "exporters": ["file/audit"]}}},
}
METRICS_SRC = r"""
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = ("# TYPE ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes gauge\n"
             "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes 7\n"
             "# TYPE agw_test_requests gauge\nagw_test_requests 3\n").encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("0.0.0.0", 9363), H).serve_forever()
"""


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def nopify(cfg):
    """clickhouse* and loadbalancing exporters become `nop`: ClickHouse is not what this test is about."""
    cfg["exporters"] = {k: v for k, v in cfg["exporters"].items() if k.startswith("otlp_grpc/export")}
    cfg["exporters"]["nop"] = {}
    for p in cfg["service"]["pipelines"].values():
        p["exporters"] = [e if (e.startswith("otlp_grpc/export") or e in cfg.get("connectors", {})) else "nop" for e in p["exporters"]]
        p["exporters"] = list(dict.fromkeys(p["exporters"]))


# ------------------------------------------------------------------------------------------ OTLP output --
def read_jsonl(path):
    """(logs, metrics, spans): logs = [(resource attrs, scope, record attrs, body)], metrics = [(resource attrs, name)]."""
    logs, metrics, spans = [], [], []
    if not path.exists():
        return logs, metrics, spans

    def flat(attrs):
        return {a["key"]: next(iter(a["value"].values()), None) for a in attrs or []}
    for line in path.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
        if not line.strip():
            continue
        doc = json.loads(line)
        for rl in doc.get("resourceLogs", []):
            res = flat(rl.get("resource", {}).get("attributes"))
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    body = lr.get("body", {})
                    logs.append((res, sl.get("scope", {}).get("name", ""), flat(lr.get("attributes")), next(iter(body.values()), None) if body else None))
        for rm in doc.get("resourceMetrics", []):
            res = flat(rm.get("resource", {}).get("attributes"))
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    metrics.append((res, m["name"]))
        for rs in doc.get("resourceSpans", []):
            res = flat(rs.get("resource", {}).get("attributes"))
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    spans.append((res, sp["name"]))
    return logs, metrics, spans


def has_ns(res):
    return "k8s.namespace.name" in res


def k8sattributes_sets_namespace(relay, pipeline):
    """True when the pipeline names a k8sattributes processor that extracts k8s.namespace.name."""
    for p in relay["service"]["pipelines"][pipeline].get("processors", []):
        if p.split("/")[0] == "k8sattributes" and "k8s.namespace.name" in relay["processors"][p].get("extract", {}).get("metadata", []):
            return True
    return False


def run_sender(root):
    print("--- node agent (otel-collector-daemonset) -> stand-in export collector", flush=True)
    values = {**L.export_values(audit=L.EXPORT_HOST + ":4319")}
    values = {"opentelemetry-collector": {"config": {**values["opentelemetry-collector"]["config"], **SOURCES["opentelemetry-collector"]["config"]}}}
    relay, image, _ = L.render_chart(root, "otel-collector-daemonset", values)
    cfg = L.reduce_config(relay, PIPES, file_sd={"prometheus/clickhouse": "2s", "prometheus/agentgateway": "2s"})
    nopify(cfg)
    cfg["connectors"]["span_metrics"]["metrics_flush_interval"] = "2s"
    with L.Rig("exprout") as rig:
        work, out, pods = rig.tmpdir(), rig.tmpdir(True), rig.tmpdir()
        (work / "otel.yaml").write_text(ottl_text.dump(cfg))
        (work / "targets-prometheus-clickhouse.json").write_text(json.dumps([{"targets": ["metrics-src:9363"], "labels": {
            "__meta_kubernetes_pod_ip": "metrics-src", "__meta_kubernetes_pod_container_port_name": "prometheus",
            "__meta_kubernetes_namespace": "krateo-system", "__meta_kubernetes_pod_name": "ch-0"}}]))
        (work / "targets-prometheus-agentgateway.json").write_text(json.dumps([{"targets": ["metrics-src:9363"], "labels": {
            "__meta_kubernetes_pod_ip": "metrics-src", "__meta_kubernetes_pod_annotation_prometheus_io_scrape": "true",
            "__meta_kubernetes_pod_annotation_prometheus_io_port": "9363", "__meta_kubernetes_pod_label_app_kubernetes_io_name": "agentgateway",
            "__meta_kubernetes_namespace": "krateo-system", "__meta_kubernetes_pod_name": "gw-0"}}]))
        sdir = rig.tmpdir()
        (sdir / "stand-in.yaml").write_text(yaml.safe_dump(STAND_IN))
        rig.run("stand-in", image, "--config=/cfg/stand-in.yaml", alias=L.EXPORT_HOST, mounts=[f"{sdir}:/cfg:ro", f"{out}:/out"],
                user="10001")
        rig.run("metrics-src", L.PY_IMAGE, "python3", "-c", METRICS_SRC, alias="metrics-src")
        agent = rig.run("agent", image, "--config=/cfg/otel.yaml", ports=(4318,), env=L.collector_env(None),
                        mounts=[f"{work}:/cfg:ro", f"{pods}:/var/log/pods:ro"])
        port = rig.host_port(agent, 4318)
        L.wait_until(lambda: L.port_open(port), "the agent's OTLP port", 60)
        time.sleep(5)
        fixture = L.gateway_fixture(root)
        sent = {}

        def logs(tid, service, scope, records, res_attrs=()):
            L.post(port, "/v1/logs", L.log_req(service, scope, records, res_attrs))
            sent[tid] = True
        # gateway records: the refused hop, two acting hops, and an acting hop turned into an MCP tools/list (excluded)
        for i, (res, scope, lr) in enumerate(fixture):
            L.post(port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": scope, "logRecords": [L.gateway_lr(lr, f"g{i}")]}]}]})
        res, scope, lr = fixture[1]
        ex = L.gateway_lr(lr, "gx")
        ex["attributes"] = [a for a in ex["attributes"] if a["key"] not in ("protocol", "mcp.method.name")] + [L.kv("protocol", "mcp"), L.kv("mcp.method.name", "tools/list")]
        L.post(port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": scope, "logRecords": [ex]}]}]})
        # a refusal before the caller was verified (no user, reason Authorization): the refused-hop counter
        rf = L.gateway_lr(lr, "gr")
        rf["attributes"] = [a for a in rf["attributes"] if a["key"] not in ("user", "reason", "http.status")] + [
            L.kv("user", ""), L.kv("reason", "Authorization"), {"key": "http.status", "value": {"intValue": "403"}}]
        L.post(port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": scope, "logRecords": [rf]}]}]})
        plain = {"timeUnixNano": L.now_ns(), "observedTimeUnixNano": L.now_ns(), "severityNumber": 9, "body": L.sv("reconciling"), "attributes": [L.kv("t", "p1")]}
        # senders that CLAIM an identity: another namespace, another pod's IP and uid (the agent cannot resolve any sender here:
        # k8sattributes is out, so these are unresolved senders and their claims must be kept and marked)
        claim = [L.kv("k8s.namespace.name", FORGED), L.kv("k8s.pod.ip", "10.9.9.9"), L.kv("k8s.pod.uid", "uid-forged")]
        gres = {"attributes": list(res["attributes"]) + claim}
        L.post(port, "/v1/logs", {"resourceLogs": [{"resource": gres, "scopeLogs": [{"scope": scope, "logRecords": [L.gateway_lr(lr, "gf")]}]}]})
        logs("af", "core-provider", "github.com/krateo-platformops/core-provider/audit", [L.audit_lr("af")], claim)
        logs("sf", "krateo-llm-relay", "krateo.llm.relay", [dict(plain, attributes=[L.kv("t", "sf")])], claim)
        L.post(port, "/v1/metrics", L.gauge_req("export.test.forged", 1, resource_attrs=claim))
        logs("a1", "core-provider", "github.com/krateo-platformops/core-provider/audit", [L.audit_lr("a1")])
        logs("p1", "core-provider", "github.com/krateo-platformops/core-provider", [plain])
        listed = dict(plain, attributes=[L.kv("t", "s1")])
        logs("s1", "krateo-llm-relay", "krateo.llm.relay", [listed])
        L.post(port, "/v1/metrics", L.gauge_req("export.test.gauge", 1))
        # a span the SLO pipeline keeps (snowplow, server kind), for the span-metrics connector
        now = time.time_ns()
        span = {"traceId": "0123456789abcdef0123456789abcdef", "spanId": "0123456789abcdef", "name": "GET /widgets", "kind": 2,
                "startTimeUnixNano": str(now - 5_000_000), "endTimeUnixNano": str(now),
                "attributes": [{"key": "http.route", "value": L.sv("/widgets")}, {"key": "http.response.status_code", "value": {"intValue": "200"}}],
                "status": {"code": 1}}
        L.post(port, "/v1/traces", {"resourceSpans": [{"resource": {"attributes": [L.kv("service.name", "snowplow")]}, "scopeSpans": [{"scope": {"name": "t"}, "spans": [span]}]}]})
        # file log lines in the container runtime's format, in a namespace's directory
        d = pods / f"{NS}_filepod_6f1c8a52-0b3d-4c1e-9a77-2d5e8b1f0a11" / "app"
        d.mkdir(parents=True)
        with open(d / "0.log", "a") as fh:
            for i in range(3):
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".000000000Z stdout F fl-{i}\n")
        time.sleep(14)
        main_logs, main_metrics, main_spans = read_jsonl(out / "main.jsonl")
        aud_logs, aud_metrics, aud_spans = read_jsonl(out / "audit.jsonl")
        tags = lambda recs: sorted(a.get("t") for _, _, a, _ in recs if a.get("t"))  # noqa: E731
        m_tags, a_tags = tags(main_logs), tags(aud_logs)
        names = sorted({n for _, n in main_metrics})

        # 1. routing
        for t in ("g0", "g1", "g2", "gx", "gr", "s1", "fl-0", "fl-1", "fl-2"):
            n = (m_tags.count(t) if t.startswith(("g", "s")) else sum(1 for _, _, a, b in main_logs if b == t))
            check(n == 1, f"{t} arrives on the logs port exactly once ({n})")
        check(m_tags.count("a1") == 0 and a_tags.count("a1") == 1, f"the audit record a1 arrives on the audit port once and never on the logs port (audit {a_tags.count('a1')}, logs {m_tags.count('a1')})")
        check("p1" not in m_tags + a_tags, "a record no pipeline keeps (p1) arrives on neither port")
        proj = [r for r in aud_logs if r[1] == AUDIT_SCOPE]
        check(len(proj) == 3, f"the three acting gateway hops (two real, one with a forged namespace claim) arrive on the audit port as projected audit records ({len(proj)})")
        check(not [r for r in main_logs if r[1] == AUDIT_SCOPE], "no projected audit record arrives on the logs port")
        check(not [r for r in aud_logs if not (r[2].get("t") in ("a1", "af") or r[1] == AUDIT_SCOPE)],
              f"nothing but audit reaches the audit port ({len(aud_logs)} records: {sorted({r[1] for r in aud_logs})})")
        check(not aud_metrics and not aud_spans, "no metric or span reaches the audit port")
        check("export.test.gauge" in names, "an OTLP metric arrives on the logs/metrics port (pipeline metrics)")
        check("ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes" in names, "the ClickHouse scrape arrives (pipeline metrics/clickhouse)")
        check("agw_test_requests" in names, "the agent gateway scrape arrives (pipeline metrics/agentgateway)")
        check("krateo.gateway.refused_hops" in names, "the refused-hop counter arrives (pipeline metrics/gateway-refused-hop)")
        check("krateo.gateway_audit.excluded" in names, "the excluded-hop counter arrives (pipeline metrics/gateway-audit-excluded)")
        check(any(n.startswith("traces.span.metrics") for n in names), "the SLO span metrics arrive (pipeline metrics/slo)")
        check(not main_spans, "no span arrives: traces are not forwarded by the node agent")

        # 2b. pushed identity: unresolved senders keep their claim and are marked; the gateway-audit pipelines (no k8sattributes) strip it
        def res_by_tag(tid):
            return [r[0] for r in main_logs + aud_logs if r[2].get("t") == tid]
        for tid in ("gf", "af", "sf"):
            rs = res_by_tag(tid)
            check(len(rs) == 1 and rs[0].get("k8s.namespace.name") == FORGED and rs[0].get("k8s.pod.ip") == "10.9.9.9" and rs[0].get(MARK) == "true",
                  f"{tid}: an unresolved sender's claim is kept (ClickHouse content unchanged) and marked {MARK}=true on the export copy ({rs and {k: v for k, v in rs[0].items() if k.startswith(('k8s', 'krateo'))}})")
        fm = [res for res, n in main_metrics if n == "export.test.forged"]
        check(len(fm) == 1 and fm[0].get("k8s.namespace.name") == FORGED and fm[0].get(MARK) == "true", "a metric from an unresolved sender claiming a namespace: claim kept, marked true")
        a1 = res_by_tag("a1")
        check(len(a1) == 1 and MARK in a1[0] and a1[0][MARK] == "true" and "k8s.namespace.name" not in a1[0],
              "an unresolved sender that claimed nothing is marked too (no claim to restore)")
        check(all(r.get(MARK) is None and "k8s.namespace.name" not in r and "k8s.pod.ip" not in r for r in [p_[0] for p_ in proj]),
              "logs/gateway-audit (no k8sattributes): the sender's claim is deleted, nothing is set, no marker (incl. the hop that claimed a namespace)")
        fl = [r[0] for r in main_logs if str(r[3]).startswith("fl-")]
        check(fl and all(MARK not in r for r in fl), "filelog lines are never marked (pod identity comes from the file path)")
        sc = [res for res, n in main_metrics if n.startswith("ClickHouseAsync") or n == "agw_test_requests"]
        check(sc and all(MARK not in r for r in sc), "scraped metrics are never marked")
        every = [r[0] for r in main_logs + aud_logs] + [res for res, _ in main_metrics + aud_metrics]
        check(all(not any(k.startswith("krateo.tmp.") for k in r) for r in every), "no krateo.tmp.* attribute ever leaves the agent")

        # 3. k8s.namespace.name per forwarded pipeline
        def res_of(pred_log=None, pred_metric=None):
            if pred_log:
                return [r[0] for r in main_logs if pred_log(r)]
            return [r[0] for r in main_metrics if pred_metric(r)]
        measured = {
            "logs": res_of(lambda r: str(r[3]).startswith("fl-")),
            "logs/gateway": res_of(lambda r: r[2].get("t") in ("g0", "g1", "g2", "gx", "gr")),
            "logs/otlp-sources": res_of(lambda r: r[2].get("t") == "s1"),
            "logs/audit": [r[0] for r in aud_logs if r[2].get("t") == "a1"],
            "logs/gateway-audit": [r[0] for r in proj],
            "metrics/otlp": res_of(None, lambda r: r[1] == "export.test.gauge"),
            "metrics/clickhouse": res_of(None, lambda r: r[1].startswith("ClickHouseAsync")),
            "metrics/agentgateway": res_of(None, lambda r: r[1] == "agw_test_requests"),
            "metrics/slo": res_of(None, lambda r: r[1].startswith("traces.span.metrics")),
            "metrics/gateway-refused-hop": res_of(None, lambda r: r[1] == "krateo.gateway.refused_hops"),
            "metrics/gateway-audit-excluded": res_of(None, lambda r: r[1] == "krateo.gateway_audit.excluded"),
        }
        print("     k8s.namespace.name per pipeline (measured here without k8sattributes; rendered k8sattributes read from the config):")
        for pipe in FORWARDED + AUDIT:
            if pipe not in measured:
                continue
            got = measured[pipe]
            native = bool(got) and all(has_ns(r) for r in got)
            by_k8sattr = k8sattributes_sets_namespace(relay, pipe)
            cls = "native" if native else ("k8sattributes" if by_k8sattr else "ABSENT")
            value = sorted({r.get("k8s.namespace.name") for r in got if has_ns(r)})
            print(f"       {pipe:32s} arrived {len(got)} resource(s); namespace {'present ' + str(value) if native else 'missing'}; "
                  f"k8sattributes extracts it: {by_k8sattr}  => {cls}")
            keys = sorted({k for r in got for k in r if k not in ("service.name",)})
            print(f"       {'':32s} resource attributes other than service.name that arrived: {keys}")
            EXPECT = {"logs": "native", "logs/gateway": "k8sattributes", "logs/otlp-sources": "k8sattributes", "logs/audit": "k8sattributes",
                      "metrics/otlp": "k8sattributes", "logs/gateway-audit": "ABSENT", "metrics/slo": "ABSENT", "metrics/gateway-refused-hop": "ABSENT",
                      "metrics/gateway-audit-excluded": "ABSENT", "metrics/clickhouse": "native", "metrics/agentgateway": "native"}
            check(got != [] and cls == EXPECT[pipe], f"namespace attribute of {pipe}: {cls} (expected {EXPECT[pipe]})")
        if os.environ.get("KEEP_LOGS") == "1":
            print(rig.logs(agent, 30)[-4000:])
    return relay, image


def run_tailsampling(root):
    print("--- trace tail sampler (otel-collector-tailsampling) -> stand-in export collector", flush=True)
    relay, image, _ = L.render_chart(root, "otel-collector-tailsampling", L.export_values(audit=None))
    cfg = copy.deepcopy(relay)
    cfg["receivers"] = {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}
    cfg["service"].pop("extensions", None)
    cfg.pop("extensions", None)
    cfg["processors"]["tail_sampling"]["decision_wait"] = "3s"
    cfg["exporters"] = {k: v for k, v in cfg["exporters"].items() if k.startswith("otlp_grpc/export")}
    cfg["exporters"]["nop"] = {}
    cfg["service"]["pipelines"] = {"traces": {"receivers": ["otlp"], "processors": relay["service"]["pipelines"]["traces"]["processors"],
                                              "exporters": ["nop", "otlp_grpc/export"]}}
    cfg["service"].pop("telemetry", None)
    with L.Rig("exprts") as rig:
        work, out, sdir = rig.tmpdir(), rig.tmpdir(True), rig.tmpdir()
        (work / "otel.yaml").write_text(ottl_text.dump(cfg))
        (sdir / "stand-in.yaml").write_text(yaml.safe_dump(STAND_IN))
        rig.run("stand-in", image, "--config=/cfg/stand-in.yaml", alias=L.EXPORT_HOST, mounts=[f"{sdir}:/cfg:ro", f"{out}:/out"], user="10001")
        agent = rig.run("sampler", image, "--config=/cfg/otel.yaml", ports=(4318,), env=L.collector_env(None), mounts=[f"{work}:/cfg:ro"])
        port = rig.host_port(agent, 4318)
        L.wait_until(lambda: L.port_open(port), "the sampler's OTLP port", 60)
        time.sleep(4)
        now = time.time_ns()

        def span(tid, name, status):
            return {"traceId": tid, "spanId": "0123456789abcdef", "name": name, "kind": 2, "startTimeUnixNano": str(now - 5_000_000),
                    "endTimeUnixNano": str(now), "status": {"code": status, "message": "boom" if status == 2 else ""}}
        res = {"attributes": [L.kv("service.name", "snowplow"), L.kv("k8s.namespace.name", NS)]}
        L.post(port, "/v1/traces", {"resourceSpans": [{"resource": res, "scopeSpans": [{"scope": {"name": "t"}, "spans": [span("a" * 32, "kept-error", 2)]}]}]})
        time.sleep(10)
        _, _, spans = read_jsonl(out / "main.jsonl")
        got = [s for s in spans if s[1] == "kept-error"]
        check(len(got) == 1, f"a trace the sampler keeps (an error) arrives on the traces port once ({len(got)})")
        check(bool(got) and got[0][0].get("k8s.namespace.name") == NS, "its resource attribute k8s.namespace.name arrives intact (the node agent's k8sattributes sets it before the sampler)")
        check(not read_jsonl(out / "audit.jsonl")[2], "nothing reaches the audit port")


def validate(image, cfg, label, env=True):
    with L.Rig("expval") as rig:
        d = rig.tmpdir()
        (d / "c.yaml").write_text(ottl_text.dump(cfg))
        host, store = rig.tmpdir(), rig.tmpdir(True)  # the paths the node agent's hostmetrics receiver and file_storage check exist
        # kubeletstats reads the service account's CA bundle when the pipelines are built: a throwaway self-signed one
        L.sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "k.pem"), "-out", str(d / "ca.crt"),
             "-days", "1", "-subj", "/CN=validate-only")
        (d / "token").write_text("validate-only\n")  # not a credential: a placeholder the receiver only has to find
        args = ["docker", "run", "--rm", "-v", f"{d}:/cfg:ro", "-v", f"{host}:/hostfs:ro", "-v", f"{store}:/var/lib/otelcol",
                "-v", f"{d}/ca.crt:/var/run/secrets/kubernetes.io/serviceaccount/ca.crt:ro",
                "-v", f"{d}/token:/var/run/secrets/kubernetes.io/serviceaccount/token:ro"]
        for k, v in (L.collector_env(None) if env else {}).items():
            args += ["-e", f"{k}={v}"]
        r = L.sh(*args, image, "validate", "--config=/cfg/c.yaml", check=False)
        check(r.returncode == 0, f"{label}: otelcol validate passes in {image}" + ("" if r.returncode == 0 else ": " + (r.stderr or r.stdout)[-400:]))


def run_validation(root):
    print("--- every rendered config is valid for the image it ships", flush=True)
    full = {**L.export_values(audit=L.EXPORT_HOST + ":4319")}
    relay, image, docs = L.render_chart(root, "otel-collector-daemonset", {**full, **{}})
    validate(image, relay, "otel-collector-daemonset with exportCollector (endpoint, auditEndpoint)")
    relay2, image2, docs2 = L.render_chart(root, "otel-collector-daemonset", {"opentelemetry-collector": {"config": {"exportCollector": full["opentelemetry-collector"]["config"]["exportCollector"]}}, "auditCollector": {"enabled": True}})
    validate(image2, L.relay_of(docs2, "-audit"), "the replicated audit collector's config with exportCollector")
    relay3, image3, _ = L.render_chart(root, "otel-collector-tailsampling", L.export_values(audit=None))
    validate(image3, relay3, "otel-collector-tailsampling with exportCollector")
    # otel-collector-deployment: the Krateo image it ships must carry the otlp exporter the key names (builds up to 1.0.10 did not,
    # which is why the render refuses the key on those tags)
    img = yaml.safe_load((pathlib.Path(root) / "charts/otel-collector-deployment/values.yaml").read_text())["opentelemetry-collector"]["image"]
    ref = f"{img['repository']}:{img['tag']}"
    comps = yaml.safe_load(L.sh("docker", "run", "--rm", ref, "components").stdout)
    exps = sorted(e["name"] for e in comps["exporters"])
    check("otlp" in exps, f"the shipped Krateo collector image {ref} compiles the otlp exporter the deployment chart's export copy names (exporters: {', '.join(exps)})")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    run_sender(root)
    run_tailsampling(root)
    run_validation(root)
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
