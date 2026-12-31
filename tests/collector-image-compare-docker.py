#!/usr/bin/env python3
"""The same input, the same charts, two collector images: the stored rows are the same (otel-collector-daemonset, -tailsampling, -gateway, the tenant shipper).

A collector update can change what is stored without a word in our charts: a processor writes an attribute under another name, a receiver starts to name itself,
a function treats a missing value differently. This test stores the same input through the image the charts ship and through the one before it (PREVIOUS)
and compares the WHOLE rows of every table: otel_logs, krateo_audit, otel_traces and the metric tables. Only the image differs; both run the config the
charts of this revision render. A difference is a failure unless it is in DECLARED, with its reason.

WHEN THE IMAGE IS UPDATED: set PREVIOUS to the tag that is replaced, empty DECLARED, run, and settle each difference: keep the stored form with a rule in
the chart, or declare it.

Each side has a docker network of its own with a ClickHouse (tables from the chart's schema Job), a stand-in for the Kubernetes API, the kubelet and the
scraped pods, the node agent, the tail sampler (the agent's spans go through it), the gateway and one tenant shipper. The rendered configs are changed only
where a container needs it (adapt()): how the API and the kubelet are reached, the scrape targets, the tenant's ClickHouse, shorter intervals, no checkpoints on disk.

Input, the same bytes for each side: audit records, the agent gateway's access log in both of its shapes, spans (gateway, model call, browser, plain), metrics; and for
EVERY attribute of a record one variant without it, one with an empty text and one with an empty value, because that is where versions differ. Container log
files, host and kubelet metrics and two scrapes besides.

Compared: what was sent, as whole rows; what a collector measures itself (host, kubelet, scrape, span metrics, its own statistics), without values and times.
CONTROL: a third side runs the new image without the chart's rules for the stored names and with one `set` from a missing attribute. All three effects
must be found, or the comparison sees nothing.

TWO CHARTS: with CHARTS_FROM=<git revision> the previous side runs the charts of that revision, with the image they name (PREVIOUS still overrides it).
Each side runs every statement as its own charts render it, with the context in the paths (log.attributes["a"]) or without it (attributes["a"]).
That is the way to show what a chart change does to the stored rows, or, from the released revision, what a whole release does.

Run: python3 tests/collector-image-compare-docker.py [repo-root]   env PREVIOUS = another tag to compare with, CHARTS_FROM = a revision (see above)
Needs docker and helm. Exit 0 = passed."""
import collections
import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
import export_senders_lib as L  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
PREVIOUS = os.environ.get("PREVIOUS", "0.158.0")
CHARTS_FROM = os.environ.get("CHARTS_FROM", "")
UID, TENANT_UID = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000"
TS_HOST = "otel-collector-tailsampling-opentelemetry-collector.krateo-system.svc.cluster.local"
TENANT_CH = "clickhouse.tenant-a.svc:9000"  # the shipper takes only a Service of the tenant's namespace; adapt() points it to the one ClickHouse
TABLES = ("otel_logs", "krateo_audit", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary")
FAILS = []

# Differences that are meant: (name, where(table, row side, column, key, old value, new value) -> bool, reason). `key` is the attribute for a map column.
# A whole row that only one side has is column "row". An entry that explains nothing is refused.
DECLARED = [
    ("the schema URL of the kubelet's metrics",
     lambda table, case, col, key, old, new: table in ("otel_metrics_gauge", "otel_metrics_sum") and case.startswith(("k8s.", "container.")) and col == "ResourceSchemaUrl"
     and old == "" and str(new).startswith("https://opentelemetry.io/schemas/"),
     "the kubelet receiver now names the version of the OpenTelemetry conventions; no query, view, sort key or partition of ours reads ResourceSchemaUrl, and no processor can change it"),
]
# With CHARTS_FROM: differences between the charts of that revision and this one. Not every revision shows each of them.
DECLARED_CHARTS = [
    ("a sender's container.image.tags without a value", lambda table, case, col, key, old, new: (col, key, old, new) == ("ResourceAttributes", "container.image.tags", "", None) and case.endswith("an empty value"),
     "0.1.70: the rule for container.image.tag takes the list away and gives back only one that has a value; an attribute without a value says nothing"),
    ("our own key for the moved list, set by a sender", lambda table, case, col, key, old, new: (col, key, new) == ("ResourceAttributes", "krateo.tmp.claim.container.image.tags", None) and case.endswith("a marker"),
     "0.1.70: the name belongs to transform/image-tag-claim, which removes what a sender puts there"),
    ("the copy of a label name nothing writes", lambda table, case, col, key, old, new: (col, key, old, new) == ("LogAttributes", "krateo.io/composition-id", "comp-9", None) and case.endswith("a label under the old name"),
     "0.1.70: the copy is gone; it could only run for a sender that sets k8s.pod.labels.krateo.io/composition-id itself. The label of a pod is krateo.io/composition-id on the resource"),
]


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


# ------------------------------------------------------------------------------------------------ the stand-in --
FAKE = r'''
import json, sys, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
S = json.load(open("/fake/state.json")); BEGIN = time.time()
KINDS = {"pods": "Pod", "namespaces": "Namespace", "nodes": "Node", "replicasets": "ReplicaSet", "deployments": "Deployment", "statefulsets": "StatefulSet",
         "daemonsets": "DaemonSet", "jobs": "Job", "cronjobs": "CronJob", "services": "Service", "endpoints": "Endpoints"}
def iso(t): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def cpu(cores):
    return {"time": iso(time.time()), "usageNanoCores": int(cores * 1e9), "usageCoreNanoSeconds": int(cores * 1e9 * (time.time() - BEGIN + 1000))}
def mem(): return {"time": iso(time.time()), "availableBytes": 9000000, "usageBytes": 5000000, "workingSetBytes": 4000000, "rssBytes": 3000000, "pageFaults": 5, "majorPageFaults": 1}
def fs(): return {"time": iso(time.time()), "availableBytes": 700, "capacityBytes": 1000, "usedBytes": 300, "inodesFree": 7, "inodes": 10, "inodesUsed": 3}
def summary():
    pods = []
    for p in S["pods"]:
        m = p["metadata"]; c = p["spec"]["containers"][0]["name"]
        pods.append({"podRef": {"name": m["name"], "namespace": m["namespace"], "uid": m["uid"]}, "startTime": iso(BEGIN - 1000), "cpu": cpu(0.25), "memory": mem(),
                     "network": {"time": iso(time.time()), "name": "eth0", "rxBytes": 10, "rxErrors": 0, "txBytes": 20, "txErrors": 0}, "ephemeral-storage": fs(),
                     "containers": [{"name": c, "startTime": iso(BEGIN - 1000), "cpu": cpu(0.25), "memory": mem(), "rootfs": fs(), "logs": fs()}],
                     "volume": [{**fs(), "name": "data", "pvcRef": {"name": "data-0", "namespace": m["namespace"]}}]})
    return {"node": {"nodeName": "node-a", "startTime": iso(BEGIN - 5000), "cpu": cpu(1.5), "memory": mem(), "fs": fs(),
                     "network": {"time": iso(time.time()), "name": "eth0", "rxBytes": 10, "rxErrors": 0, "txBytes": 20, "txErrors": 0}}, "pods": pods}
METRICS = ("# HELP agentgateway_requests_total Requests.\n# TYPE agentgateway_requests_total counter\nagentgateway_requests_total{route=\"a/b\",status=\"200\"} 3\n"
           "# TYPE agentgateway_xds_connections gauge\nagentgateway_xds_connections 2\n# TYPE agw_seconds histogram\nagw_seconds_bucket{le=\"1\"} 2\nagw_seconds_bucket{le=\"+Inf\"} 3\nagw_seconds_sum 4\nagw_seconds_count 3\n"
           "# TYPE ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes gauge\nClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes 7\n"
           "# TYPE ClickHouseAsyncMetrics_FilesystemMainPathTotalBytes gauge\nClickHouseAsyncMetrics_FilesystemMainPathTotalBytes 9\n")
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path); q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path == "/metrics": return self.send(200, METRICS, "text/plain; version=0.0.4")
        if u.path == "/stats/summary": return self.send(200, summary())
        if u.path == "/pods": return self.send(200, {"kind": "PodList", "apiVersion": "v1", "metadata": {}, "items": S["pods"]})
        parts = [x for x in u.path.split("/") if x]
        gv = "v1" if parts[:1] == ["api"] else "/".join(parts[1:3]); rest = parts[2:] if parts[:1] == ["api"] else parts[3:]
        ns = None
        if len(rest) >= 3 and rest[0] == "namespaces": ns, rest = rest[1], rest[2:]
        if not rest or rest[0] not in KINDS: return self.send(404, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404})
        plural = rest[0]; items = [i for i in S.get(plural, []) if ns is None or i["metadata"].get("namespace") == ns]
        if len(rest) > 1:
            one = [i for i in items if i["metadata"]["name"] == rest[1]]
            return self.send(200, {"apiVersion": gv, "kind": KINDS[plural], **one[0]}) if one else self.send(404, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404})
        for f in q.get("fieldSelector", "").split(","):
            if f.startswith("metadata.name="): items = [i for i in items if i["metadata"]["name"] == f.split("=", 1)[1]]
        if q.get("watch") in ("true", "1"):
            if "sendInitialEvents" in q:
                return self.send(422, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "Invalid", "code": 422, "message": "sendInitialEvents is not served"})
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Transfer-Encoding", "chunked"); self.end_headers(); self.wfile.flush()
            time.sleep(3600); return
        partial = "as=PartialObjectMetadataList" in self.headers.get("Accept", "")
        out = {"kind": "PartialObjectMetadataList" if partial else KINDS[plural] + "List", "apiVersion": "meta.k8s.io/v1" if partial else gv, "metadata": {"resourceVersion": "1"},
               "items": [({"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1", "metadata": i["metadata"]} if partial else i) for i in items]}
        self.send(200, out)
for port in (8080, 10255):
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 9363), H).serve_forever()
'''


def cluster_state(sender_ip):
    """The objects of the stand-in: the sender's pod (its address is the network's gateway, where the test's own requests come from) and a tenant's pod."""
    def pod(name, ns, uid, ip, image, labels, annotations, owner):
        return {"metadata": {"name": name, "namespace": ns, "uid": uid, "resourceVersion": "1", "creationTimestamp": "2026-01-01T00:00:00Z", "labels": labels, "annotations": annotations, "ownerReferences": owner},
                "spec": {"nodeName": "node-a", "containers": [{"name": "app", "image": image, "resources": {"limits": {"cpu": "1", "memory": "10M"}, "requests": {"cpu": "500m", "memory": "8M"}}}],
                         "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "data-0"}}]},
                "status": {"phase": "Running", "podIP": ip, "podIPs": [{"ip": ip}], "startTime": "2026-01-01T00:00:00Z",
                           "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0, "image": image, "imageID": "sha256:" + "a" * 64, "containerID": "containerd://" + "b" * 64,
                                                  "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}}}]}}
    rs = [{"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "talker-6d5f4c7b8", "uid": "rs-uid-1", "controller": True}]
    return {"pods": [pod("talker-6d5f4c7b8-abcde", "ns-a", UID, sender_ip, "registry.example.com/team/app:1.2.3", {"app": "talker", "krateo.io/composition-id": "comp-1", "app.kubernetes.io/name": "talker"},
                         {"resource.opentelemetry.io/deployment.environment.name": "test"}, rs),
                     pod("web-x-default-x-child", "tenant-a", TENANT_UID, "10.250.0.9", "registry.example.com/team/web:9.9", {"app": "web"},
                         {"vcluster.loft.sh/object-name": "web", "vcluster.loft.sh/object-namespace": "default"}, [])],
            "namespaces": [{"metadata": {"name": "kube-system", "uid": "cluster-uid-1", "resourceVersion": "1"}},
                           {"metadata": {"name": "ns-a", "uid": "ns-uid-1", "resourceVersion": "1", "labels": {"krateo.io/tenant-user": "tenant-label", "krateo.io/sandbox-run-id": "run-1"},
                                         "annotations": {"krateo.io/tenant-username": "tenant-one", "krateo.io/blueprint": "bp-1"}}}],
            "nodes": [{"metadata": {"name": "node-a", "uid": "node-uid-1", "resourceVersion": "1"}}],
            "replicasets": [{"metadata": {"name": "talker-6d5f4c7b8", "namespace": "ns-a", "uid": "rs-uid-1", "resourceVersion": "1",
                                          "ownerReferences": [{"apiVersion": "apps/v1", "kind": "Deployment", "name": "talker", "uid": "dep-uid-1", "controller": True}]}}],
            "deployments": [{"metadata": {"name": "talker", "namespace": "ns-a", "uid": "dep-uid-1", "resourceVersion": "1"}}]}


KUBECONFIG = {"apiVersion": "v1", "kind": "Config", "current-context": "t", "contexts": [{"name": "t", "context": {"cluster": "t", "user": "t"}}],
              "clusters": [{"name": "t", "cluster": {"server": "http://fake:8080"}}], "users": [{"name": "t", "user": {}}]}


# ------------------------------------------------------------------------------------------------ the configs --
def adapt(relay):
    """The rendered config with what a container without a cluster needs changed, and nothing else."""
    cfg = copy.deepcopy(relay)
    for name, p in cfg["processors"].items():
        if name.split("/")[0] == "k8sattributes":
            p["auth_type"] = "kubeConfig"
    for name, r in cfg["receivers"].items():
        kind = name.split("/")[0]
        if kind == "filelog":
            r.pop("storage", None)
            r["start_at"] = "beginning"  # without saved positions the rendered value is `end`
        elif kind == "kubeletstats":
            r.update(auth_type="none", endpoint="fake:10255", collection_interval="5s")
        elif kind == "hostmetrics":
            r["collection_interval"] = "5s"
        elif kind == "prometheus":
            for job in r["config"]["scrape_configs"]:
                job.pop("kubernetes_sd_configs", None)
                job["scrape_interval"] = job["scrape_timeout"] = "5s"
                job["static_configs"] = [{"targets": ["fake:9363"], "labels": {"__meta_kubernetes_pod_annotation_prometheus_io_scrape": "true", "__meta_kubernetes_pod_ip": "fake",
                                          "__meta_kubernetes_pod_annotation_prometheus_io_port": "9363", "__meta_kubernetes_pod_annotation_prometheus_io_path": "/metrics",
                                          "__meta_kubernetes_pod_container_port_name": "prometheus", "__meta_kubernetes_pod_label_app_kubernetes_io_name": job["job_name"]}}]
    for name, c in (cfg.get("connectors") or {}).items():
        if name.split("/")[0] in ("span_metrics", "spanmetrics"):
            c["metrics_flush_interval"] = "5s"
    for e in cfg["exporters"].values():
        q = (e or {}).get("sending_queue") if isinstance(e, dict) else None
        if q:
            q.pop("storage", None)
        if isinstance(e, dict) and TENANT_CH in str(e.get("endpoint", "")):
            e["endpoint"] = e["endpoint"].replace(TENANT_CH, L.CH_HOST + ":9000")
    ext = {k: v for k, v in (cfg.get("extensions") or {}).items() if k.split("/")[0] != "file_storage"}
    cfg["extensions"] = ext
    cfg["service"]["extensions"] = [x for x in cfg["service"].get("extensions", []) if x in ext]
    return cfg


def loosened(relay):
    """The control's config: without the rules that keep the stored names, and with one `set` from an attribute that is missing."""
    cfg = L.undo_stored_names(relay)
    cfg["processors"]["transform"]["log_statements"].append({"context": "log", "statements": ['set(attributes["reason"], attributes["not.there"])']})
    return cfg


# -------------------------------------------------------------------------------------------------- the input --
def av(v):
    if v is None:
        return {}
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [av(x) for x in v]}}
    if isinstance(v, dict):
        return {"kvlistValue": {"values": [{"key": k, "value": av(x)} for k, x in v.items()]}}
    return {"stringValue": v}


def attrs(d):
    return [{"key": k, "value": av(v)} for k, v in d.items()]


def variants(name, d):
    """(case, attributes): the record as it is, and for every attribute one without it, one with an empty text, one with an empty value."""
    yield name, d
    for k in d:
        yield f"{name} without {k}", {x: v for x, v in d.items() if x != k}
        yield f"{name} {k} = ''", {**d, k: ""}
        yield f"{name} {k} = (empty value)", {**d, k: None}


GATEWAY = {"gateway": "krateo-system/krateo-agent-gateway", "route": "krateo-system/agentgateway-policies-mcp-tools", "protocol": "mcp", "endpoint": "10.1.2.3:8080", "backend_host": "tools.example.com",
           "http.method": "POST", "http.host": "gw.example.com", "http.path": "/mcp?token=abc", "http.status": 200, "http.version": "HTTP/1.1", "src.addr": "203.0.113.7:5511", "raw_peer_address": "198.51.100.9:77",
           "source_xff": "203.0.113.7, 10.0.0.4,2001:db8:1:2::3", "user": "alice", "groups": '["devs","ops"]', "team": "devs,ops", "principal": "human", "act": '{"sub":"agent-1","principal":"agent","act":{"sub":"ctl","act":null}}',
           "agent": "helper", "tool": "k8s_get", "mcp.method.name": "tools/call", "mcp.session.id": "session-0001", "mcp.resource.uri": "res://x", "a2a.method": "", "gen_ai.tool.name": "k8s_get", "gen_ai.prompt.name": "p",
           "gen_ai.request.model": "m-1", "agw.ai.original_model": "m-0", "baggage_session": "sess-1", "user_agent": "u" * 1100, "url.query": "q=1", "http.referer": "https://x.example.com/?a=b", "reason": "Upstream",
           "error": "e" * 1100, "duration": "3ms", "traceparent": "x"}
GATEWAY_NEW = {**{k: v for k, v in GATEWAY.items() if k not in ("http.method", "http.status", "src.addr", "http.host", "http.path", "http.version")}, "http.request.method": "POST", "http.response.status_code": 403,
               "client.address": "203.0.113.7", "server.address": "gw.example.com", "server.port": 443, "url.path": "/mcp", "url.scheme": "https", "network.protocol.version": "1.1", "reason": "Authorization"}
AUDIT = {"event.name": "audit", "krateo.audit.schema_version": "1", "user.name": "alice", "user.roles": ["devs", "ops"], "krateo.action": "helm.upgrade", "krateo.audit.outcome": "success", "krateo.audit.verb": "update",
         "krateo.audit.object_ref.resource": "secrets", "krateo.audit.object_ref.api_group": "", "krateo.audit.object_ref.name": "s", "krateo.audit.object_ref.namespace": "ns-a", "krateo.request.client_address": "203.0.113.7",
         "krateo.request.source_ips": ["203.0.113.7", "10.0.0.4", "2001:db8:1:2::3"], "user_agent.original": "ua", "krateo.audit.dry_run": False, "authorization": "Bearer abc", "source_xff": "203.0.113.7"}
SPAN_GATEWAY = {**GATEWAY, "client.address": "203.0.113.7", "network.peer.address": "198.51.100.9", "http.response.status_code": 502, "url.path": "/mcp", "http.request.header.authorization": "x"}
SPAN_MODEL = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": "p", "gen_ai.request.model": "m", "gen_ai.input.messages": "secret text", "gen_ai.output.messages": "secret text", "gen_ai.usage.input_tokens": 3,
              "mcp.method.name": "tools/call", "gen_ai.tool.name": "t", "error.type": "x"}
SPAN_SERVER = {"http.request.method": "GET", "http.response.status_code": 500, "http.route": "/x", "url.query": "a=b", "client.address": "2001:db8:1:2::3", "server.address": "s", "url.full": "https://u:p@x.example.com/?t=1",
               "snowplow.stages.failed": 1}
POINT = {"route": "a", "status": "200", "k8s.volume.name": "v"}
RESOURCES = {"nothing": {}, "a namespace": {"k8s.namespace.name": "ns-b"}, "an address": {"k8s.pod.ip": "10.250.0.9", "k8s.pod.uid": TENANT_UID}, "its own tag": {"container.image.tag": "mine"},
             "its own list of tags": {"container.image.tags": ["mine", "also"]}, "both": {"container.image.tag": "mine", "container.image.tags": ["a"]}, "an empty tag": {"container.image.tag": ""},
             "an empty value": {"container.image.tag": None, "container.image.tags": None}, "a label under the old name": {"k8s.pod.labels.krateo.io/composition-id": "comp-9"},
             "a marker": {"krateo.identity.unverified": "false", "krateo.tmp.claim.container.image.tags": ["x"]}}


class Input:
    """Every request of the test, made once, so the sides get the same bytes. names: trace id -> case."""

    def __init__(self):
        self.t, self.n, self.names, self.logs, self.spans, self.metrics = time.time_ns() // 10**9 * 10**9, 0, {}, [], [], []
        for shape, scope, base in (("gateway", "request", GATEWAY), ("gateway 1.6", "agentgateway.access", GATEWAY_NEW)):
            for case, a in variants(shape, base):
                self.log(case, "krateo-agent-gateway", scope, a)
        for reason, status in (("JwtAuth", 401), ("RateLimit", 429), ("Overload", 503), ("NoHealthy", 500), ("Authorization", "no number")):
            for user in ("", "alice"):
                self.log(f"gateway reason {reason} user {user!r}", "krateo-agent-gateway", "request", {**GATEWAY, "reason": reason, "http.status": status, "user": user})
        for proto, extra in (("a2a", {"a2a.method": "message/send", "route": "krateo-system/agentgateway-policies-a2a"}), ("llm", {"route": "krateo-system/agentgateway-policies-llm"}), ("http", {}), ("mcp", {"mcp.method.name": "tools/list"})):
            self.log(f"gateway protocol {proto}", "krateo-agent-gateway", "request", {**GATEWAY, "protocol": proto, **extra})
        for act in ("{}", '{"sub":null}', '{"sub":""}', "null", "not json", '{"act":{"sub":"x"}}'):
            self.log(f"gateway act {act}", "krateo-agent-gateway", "request", {**GATEWAY, "act": act})
        for groups in ("[]", "devs", '["a", 1]', ["x", "y"], []):
            self.log(f"gateway groups {groups!r}", "krateo-agent-gateway", "request", {**GATEWAY, "groups": groups})
        many = [f"203.0.113.{i}" for i in range(1, 13)]
        self.log("gateway long chain", "krateo-agent-gateway", "request", {**GATEWAY, "source_xff": ",".join(many)})
        for case, a in variants("audit", AUDIT):
            self.log(case, "snowplow", "github.com/krateo-platformops/snowplow", a, event="audit")
        self.log("audit long chain", "snowplow", "s", {**AUDIT, "krateo.request.source_ips": many}, event="audit")
        self.log("audit denied", "snowplow", "s", {**AUDIT, "krateo.audit.outcome": "denied"}, event="audit")
        self.log("audit event name only", "snowplow", "s", {k: v for k, v in AUDIT.items() if k != "event.name"}, event="audit")
        for body in (None, {"a": 1, "b": None}, ["x"], "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.abcdefghijklmnopqrstuvwxyz"):
            self.log(f"audit body {type(body).__name__}", "snowplow", "s", AUDIT, event="audit", body=body)
        for case, r in RESOURCES.items():
            self.log(f"audit from a sender with {case}", "snowplow", "s", AUDIT, event="audit", resource=r)
            self.log(f"gateway from a sender with {case}", "krateo-agent-gateway", "request", GATEWAY, resource=r)
            self.span(f"span from a sender with {case}", "snowplow", "s", SPAN_SERVER, resource=r)
            self.metric(f"cmp.resource.{case}", POINT, resource=r)
        for name, svc, scope, base in (("span gateway", "krateo-agent-gateway", "agentgateway", SPAN_GATEWAY), ("span model", "agent", "gen", SPAN_MODEL), ("span server", "snowplow", "otelhttp", SPAN_SERVER),
                                       ("span browser", "krateo-frontend", "snowplow/rum-ingest", SPAN_SERVER)):
            for case, a in variants(name, base):
                self.span(case, svc, scope, a)
        for msg in ("", "forbidden: user x", "context deadline exceeded", "something else"):
            self.span(f"span model message {msg!r}", "agent", "gen", SPAN_MODEL, message=msg)
        for case, a in variants("cmp.point", POINT):
            self.metric(case, a)

    def new(self, case):
        self.n += 1
        tid = hashlib.sha256(case.encode()).hexdigest()[:32]
        if tid in self.names:
            raise SystemExit(f"two cases are called {case}")
        self.names[tid] = case
        return tid, str(self.t + self.n * 1000)

    def res(self, svc, r):
        return {"attributes": attrs({"service.name": svc, **(r or {})})}

    def log(self, case, svc, scope, a, event=None, body="a text", resource=None):
        tid, t = self.new(case)
        rec = {"timeUnixNano": t, "observedTimeUnixNano": t, "severityNumber": 9, "severityText": "INFO", "body": av(body), "traceId": tid, "spanId": tid[:16], "attributes": attrs(a)}
        if event:
            rec["eventName"] = event
        self.logs.append({"resource": self.res(svc, resource), "scopeLogs": [{"scope": {"name": scope}, "logRecords": [rec]}]})

    def span(self, case, svc, scope, a, message="failed", resource=None):
        tid, t = self.new(case)
        ev = [{"timeUnixNano": t, "name": "exception", "attributes": attrs({"exception.message": "forbidden", "exception.type": "E", "client.address": "203.0.113.7"})}]
        self.spans.append({"resource": self.res(svc, resource), "scopeSpans": [{"scope": {"name": scope, "version": "1"}, "spans": [
            {"traceId": tid, "spanId": tid[:16], "name": "GET /x", "kind": 2, "startTimeUnixNano": t, "endTimeUnixNano": str(int(t) + 10**6), "status": {"code": 2, "message": message}, "events": ev, "attributes": attrs(a)}]}]})

    def metric(self, case, a, resource=None):
        _, t = self.new(case)
        p = {"timeUnixNano": t, "startTimeUnixNano": str(self.t - 10**9), "attributes": attrs(a)}
        self.metrics.append({"resource": self.res("cmp", resource), "scopeMetrics": [{"scope": {"name": "cmp", "version": "1"}, "metrics": [
            {"name": case, "unit": "1", "gauge": {"dataPoints": [{**p, "asDouble": 1.5}]}},
            {"name": case, "unit": "1", "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": [{**p, "asInt": "7"}]}},
            {"name": case, "unit": "s", "histogram": {"aggregationTemporality": 2, "dataPoints": [{**p, "count": "3", "sum": 4.5, "bucketCounts": ["1", "2"], "explicitBounds": [1]}]}}]}]})

    def files(self):
        """{path under /var/log/pods: text}: what a container runtime writes."""
        def lines(rows):
            return "".join(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.t // 10**9)) + f".{i:09d}Z {stream} F {text}\n" for i, (stream, text) in enumerate(rows, 1))
        rows = [("stdout", '{"level":"info","msg":"hello","user":"alice"}'), ("stderr", "plain text"), ("stdout", ""), ("stdout", "\x1b[31mred\x1b[0m"),
                ("stdout", '{"authorization":"Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.abcdefghijklmnopqrstuvwxyz"}'), ("stdout", '{"error_full":"x","msg":"y"}'),
                ("stdout", "info\trequest gateway=krateo-system/gw route=r src.addr=203.0.113.7:55 http.path=/mcp?token=abc source_xff=\"203.0.113.7, 10.0.0.4\"")]
        return {f"ns-a_talker-6d5f4c7b8-abcde_{UID}/app/0.log": lines(rows), f"tenant-a_web-x-default-x-child_{TENANT_UID}/app/0.log": lines(rows)}


# --------------------------------------------------------------------------------------------------- one side --
class Side:
    def __init__(self, label, image, charts, inp, change=lambda r: r):
        self.label, self.image, self.version = label, image, image.rsplit(":", 1)[1]
        self.charts, self.inp, self.change, self.error = charts, inp, change, None

    def __enter__(self):
        self.rig = L.Rig("imgcmp").__enter__()
        return self

    def __exit__(self, *exc):
        self.rig.__exit__(*exc)

    def collector(self, name, chart, alias, ports, env, mounts=()):
        d = self.rig.tmpdir()
        relay, texts = self.charts[chart]
        (d / "relay.yaml").write_text(as_rendered(adapt(self.change(relay) if name == "agent" else relay), texts))
        (d / "kubeconfig").write_text(yaml.safe_dump(KUBECONFIG))
        for f in d.iterdir():
            os.chmod(f, 0o644)
        return self.rig.run(name, self.image, "--config=/cfg/relay.yaml", alias=alias, ports=ports, env={**L.collector_env(self.ch), "KUBECONFIG": "/cfg/kubeconfig", **env}, user="0:0",
                            mounts=[f"{d}:/cfg:ro", *mounts])

    def start(self):
        rig = self.rig
        self.ch = L.ClickHouse(rig)
        self.ch.make_tables(ROOT)
        self.shipper_pw = L.secrets.token_hex(12)
        self.ch.q(f"CREATE USER `chlog-writer` IDENTIFIED BY '{self.shipper_pw}'")
        self.ch.q("GRANT SELECT, INSERT, SHOW ON default.* TO `chlog-writer`")
        sender = L.sh("docker", "network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", rig.net).stdout.strip()
        fake = rig.tmpdir()
        (fake / "fake.py").write_text(FAKE)
        (fake / "state.json").write_text(json.dumps(cluster_state(sender)))
        rig.run("fake", L.PY_IMAGE, "python", "/fake/fake.py", alias="fake", mounts=[f"{fake}:/fake:ro"])
        pods = rig.tmpdir()
        for path, text in self.inp.files().items():
            (pods / path).parent.mkdir(parents=True)
            (pods / path).write_text(text)
        L.sh("chmod", "-R", "a+rX", pods)
        logs = f"{pods}:/var/log/pods:ro"
        self.c = {}
        self.c["sampler"] = self.collector("sampler", "otel-collector-tailsampling", TS_HOST, (), {})
        self.c["agent"] = self.collector("agent", "otel-collector-daemonset", "agent", (4318,), {}, [logs, "/:/hostfs:ro"])
        login = f"tcp://{self.ch.user}:{self.ch.password}@{L.CH_HOST}:9000"
        self.c["gateway"] = self.collector("gateway", "otel-collector-gateway", "gateway", (4318,), {"CH_ENDPOINT": login})
        self.c["shipper"] = self.collector("shipper", "shipper", "shipper", (), {"CH_PASSWORD": self.shipper_pw}, [logs])
        port = {n: rig.host_port(self.c[n], 4318) for n in ("agent", "gateway")}

        def send(which, kind, key, items, size=50):
            for i in range(0, len(items), size):
                L.wait_until(lambda: L.post(port[which], f"/v1/{kind}", {key: items[i:i + size]}) == 200, f"{self.label}: {which} takes {kind}", 90, 1)
        # the first records tell whether the agent knows the sender's pod; the input goes out only then
        L.wait_until(self.ready(port), f"{self.label}: the agent finds the sender's pod", 120, 2)
        send("agent", "logs", "resourceLogs", self.inp.logs)
        send("agent", "traces", "resourceSpans", self.inp.spans)
        send("agent", "metrics", "resourceMetrics", self.inp.metrics)
        send("gateway", "metrics", "resourceMetrics", [json.loads(json.dumps(m).replace("cmp.", "gw.cmp.")) for m in self.inp.metrics])

    def ready(self, port):
        def probe():
            L.post(port["agent"], "/v1/metrics", L.gauge_req("probe.agent", 1))
            L.post(port["gateway"], "/v1/metrics", L.gauge_req("probe.gateway", 1))
            return (self.ch.q("SELECT count() FROM otel_metrics_gauge WHERE MetricName = 'probe.agent' AND ResourceAttributes['k8s.pod.uid'] != ''") != "0"
                    and self.ch.q("SELECT count() FROM otel_metrics_gauge WHERE MetricName = 'probe.gateway'") != "0")
        return probe

    def run(self):
        try:
            self.start()
        except BaseException as e:  # noqa: BLE001 - told by the main thread
            self.error = f"{self.label}: {type(e).__name__}: {str(e)[:500]}"

    def rows(self):
        """{table: Counter of rows}, a row as a sorted tuple of (column, attribute key or "", value)."""
        out = {}
        for table in TABLES:
            r = L.sh("docker", "exec", self.ch.container, "clickhouse-client", "--user", self.ch.user, "--password", self.ch.password, "-q",
                     f"SELECT * FROM default.{table} FORMAT JSONEachRow SETTINGS output_format_json_quote_64bit_integers = 1").stdout
            out[table] = collections.Counter(x for x in (self.normal(table, json.loads(l)) for l in r.splitlines()) if x)
        return out

    def normal(self, table, row):
        name = row.get("MetricName", "")
        if name.startswith("probe."):
            return None
        own = table.startswith("otel_metrics") and not name.startswith(("cmp.", "gw.cmp."))
        cells = []
        for col, v in row.items():
            if own and col not in ("ResourceAttributes", "ScopeName", "ScopeVersion", "ScopeAttributes", "MetricName", "MetricDescription", "MetricUnit", "Attributes", "ServiceName", "AggregationTemporality", "IsMonotonic",
                                   "ResourceSchemaUrl", "ScopeSchemaUrl", "AggTemp"):
                continue  # measured by a collector: values and times are not the same twice
            if own and col == "Attributes" and name.startswith(("system.", "otelcol_", "krateo_collector")):
                v = {k: "*" for k in v}  # a machine's devices, a collector's own labels: the names only
            if own and col == "ResourceAttributes" and "service.instance.id" in v and name.startswith(("otelcol_", "krateo_collector")):
                v = {**v, "service.instance.id": "*"}
            for k, x in (v.items() if isinstance(v, dict) else [("", v)]):
                x = x if isinstance(x, str) else json.dumps(x, sort_keys=True)
                cells.append((col, k, "<the collector's version>" if x == self.version else x))
        return tuple(sorted(cells))


# ------------------------------------------------------------------------------------------------ the comparison --
def case_of(table, row, names):
    d = {(c, k): v for c, k, v in row}
    if ("TraceId", "") in d:
        return names.get(d["TraceId", ""], "") or f"{d.get(('ServiceName', ''), '')} {d.get(('Body', ''), '')[:60]}"
    return f"{d.get(('MetricName', ''), '')}"


def differences(a, b, names):
    """[(table, case, column, key, old, new)]: rows of one side only, each paired with the closest row of the other side with the same case."""
    out = []
    for table in TABLES:
        old, new = [], []
        for rows, gone in ((a[table] - b[table], old), (b[table] - a[table], new)):
            for r, n in rows.items():
                # a measured series counts once, however often it was stored
                own = table.startswith("otel_metrics") and not case_of(table, r, names).startswith(("cmp.", "gw.cmp."))
                if own and r in a[table] and r in b[table]:
                    continue
                gone += [r] * (1 if own else n)
        for r in old:
            c = case_of(table, r, names)
            near = [s for s in new if case_of(table, s, names) == c]
            if not near:
                out.append((table, c, "row", "", "stored", "not stored"))
                continue
            s = max(near, key=lambda x: len(set(x) & set(r)))
            new.remove(s)
            x, y = {(col, k): v for col, k, v in r}, {(col, k): v for col, k, v in s}
            out += [(table, c, col, k, x.get((col, k)), y.get((col, k))) for col, k in sorted(set(x) | set(y)) if x.get((col, k)) != y.get((col, k))]
        out += [(table, case_of(table, s, names), "row", "", "not stored", "stored") for s in new]
    return out


def undeclared(diffs, used, declared):
    rest = []
    for d in diffs:
        hit = [i for i, (_, where, _) in enumerate(declared) if where(*d)]
        used.update(hit)
        if not hit:
            rest.append(d)
    return rest


def show(diffs, limit=40):
    by = collections.OrderedDict()
    for table, case, col, k, x, y in diffs:
        by.setdefault((table, col, k, x if len(str(x)) < 90 else str(x)[:90], y if len(str(y)) < 90 else str(y)[:90]), []).append(case)
    for (table, col, k, x, y), cases in list(by.items())[:limit]:
        print(f"     {table} {col}{f'[{k}]' if k else ''}: {x!r} -> {y!r}  ({len(cases)} rows, for example: {', '.join(cases[:2])})")
    if len(by) > limit:
        print(f"     and {len(by) - limit} more kinds")


def groups(cfg):
    """(processor, context, group) of every group of statements in the transform processors."""
    for pid, p in cfg["processors"].items():
        if pid.split("/")[0] == "transform":
            for key, found in p.items():
                if key.endswith("_statements"):
                    for g in found:
                        if isinstance(g, dict) and g.get("context") and g.get("statements"):
                            yield pid, g["context"], g


def rendered_texts(docs):
    """{(processor, context, statement in the short form): the statement as the chart renders it}"""
    raw = [yaml.safe_load(d["data"]["relay"]) for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {})][0]
    pairs = {((p, c, s), text) for (p, c, g), (_, _, h) in zip(groups(ottl_text.short(raw)), groups(raw)) for s, text in zip(g["statements"], h["statements"])}
    check(len(pairs) == len(dict(pairs)), f"a processor has the same statement in one form only ({len(pairs)} statements)")
    return dict(pairs)


def as_rendered(cfg, texts):
    """The config as text, each statement as the chart renders it; one that the test adds gets its context."""
    cfg = copy.deepcopy(cfg)
    for p, c, g in groups(cfg):
        g["statements"] = [texts.get((p, c, s)) or ottl_text.lengthen(s, c) for s in g["statements"]]
    return yaml.safe_dump(cfg, sort_keys=False)


def render_all(root):
    """({chart: (relay in the short form, its statements as rendered)}, image) of the charts under root; every one of them must run the same image."""
    charts, images = {}, set()
    for chart in ("otel-collector-daemonset", "otel-collector-tailsampling", "otel-collector-gateway"):
        relay, img, docs = L.render_chart(root, chart)
        charts[chart] = (relay, rendered_texts(docs))
        images.add(img)
    ship = {"hostAgent": {"enabled": False}, "global": {"compositionId": "c0ffee"}, "tenantShipper": {"enabled": True, "name": "child-a", "tenantNamespace": "tenant-a", "childName": "a",
            "endpoint": TENANT_CH, "secretName": "tenant-a-credentials"}}
    relay, img, docs = L.render_chart(root, "otel-collector-daemonset", ship)
    charts["shipper"] = (relay, rendered_texts(docs))
    images.add(img)
    check(len(images) == 1, f"the collector charts run one image: {sorted(images)}")
    return charts, sorted(images)[0]


def main():
    charts, image = render_all(ROOT)
    old_charts, old_image = charts, image.rsplit(":", 1)[0] + ":" + PREVIOUS
    declared = DECLARED
    if CHARTS_FROM:
        with tempfile.TemporaryDirectory(prefix="imgcmp-charts-") as d:
            tar = subprocess.run(["git", "-C", str(ROOT), "archive", CHARTS_FROM, "charts"], capture_output=True, check=True).stdout
            subprocess.run(["tar", "-x", "-C", d], input=tar, check=True)
            old_charts, old_image = render_all(d)
        if "PREVIOUS" in os.environ:
            old_image = old_image.rsplit(":", 1)[0] + ":" + PREVIOUS
        declared = DECLARED_CHARTS + (DECLARED if old_image != image else [])
        check(old_charts != charts, f"two revisions of the charts are compared: {CHARTS_FROM} with {old_image.rsplit(':', 1)[1]}, this one with {image.rsplit(':', 1)[1]}; "
              f"statements that differ as text: {({c: sum(1 for k in set(old_charts[c][1]) | set(charts[c][1]) if old_charts[c][1].get(k) != charts[c][1].get(k)) for c in charts})}")
    else:
        check(old_image != image, f"two images are compared: {PREVIOUS} and {image.rsplit(':', 1)[1]}")
    if FAILS:
        return 1
    inp = Input()
    print(f"input: {len(inp.logs)} log records, {len(inp.spans)} spans, {len(inp.metrics)} x 3 metric points (twice: agent and gateway), {len(inp.files())} log files", flush=True)
    used = set()
    with Side("previous", old_image, old_charts, inp) as a, Side("shipped", image, charts, inp) as b, Side("control", image, charts, inp, loosened) as c:
        sides = (a, b, c)
        ts = [threading.Thread(target=s.run) for s in sides]
        [t.start() for t in ts]
        [t.join() for t in ts]
        for s in sides:
            check(s.error is None, s.error or f"{s.label} ({s.version}): the input was taken")
        if FAILS:
            for s in sides:
                for n, name in getattr(s, "c", {}).items():
                    print(f"--- {s.label} {n}\n{s.rig.logs(name, 15)[-3000:]}")
            return 1
        # everything is in when the sent rows of each side stop growing (the sampler decides after its wait, the exporters flush every 5 s) and the sides agree, or the time is up
        t0, last, diffs = time.time(), None, []
        while time.time() - t0 < 240:
            time.sleep(10)
            ra, rb, rc = (s.rows() for s in sides)
            size = [sum(sum(r[t].values()) for t in TABLES[:3]) for r in (ra, rb, rc)]
            diffs = differences(ra, rb, inp.names)
            if time.time() - t0 > 75 and size == last and (not undeclared(diffs, set(), declared) or time.time() - t0 > 150):
                break
            last = size
        # ---- the input reached every table, or the comparison would compare nothing
        for label, r in (("previous", ra), ("shipped", rb)):
            n = {t: sum(r[t].values()) for t in TABLES}
            got = {case_of(t, x, inp.names) for t in TABLES[:3] for x in r[t]}
            kinds = {p: sum(1 for x in got if x.startswith(p)) for p in ("gateway", "audit", "span gateway", "span model", "span server", "span browser")}
            names = {case_of(t, x, inp.names) for t in TABLES[3:] for x in r[t]}
            check(all(kinds.values()) and kinds["gateway"] > 200 and kinds["audit"] > 40 and kinds["span gateway"] > 100, f"{label}: rows of every kind that was sent ({kinds}; {n})")
            files = [x for x in r["otel_logs"] if ("ServiceName", "", "") in x or not dict(((c_, k_), v_) for c_, k_, v_ in x).get(("TraceId", ""))]
            hosts = [x for x in files if any(c_ == "ResourceAttributes" and k_ == "host.pod.name" for c_, k_, _ in x)]
            check(len(files) > 7 and hosts, f"{label}: lines of the log files, from the agent and from the tenant shipper ({len(files)}, {len(hosts)})")
            want = ("cmp.point", "gw.cmp.point", "system.cpu.time", "k8s.pod.cpu.usage", "container.cpu.time", "k8s.node.cpu.usage", "agentgateway_requests_total", "ClickHouseAsyncMetrics_FilesystemMainPathAvailableBytes")
            missing = [w for w in want if w not in names]
            check(not missing and any("krateo_collector" in x or x.startswith("otelcol_") for x in names) and n["otel_metrics_histogram"] > 0, f"{label}: metrics of every source ({len(names)} names; missing {missing})")
            tags = sum(1 for t in TABLES[:3] for x in r[t] if ("ResourceAttributes", "container.image.tag", "1.2.3") in x)
            check(tags > 100, f"{label}: the rows carry the pod's image tag as container.image.tag ({tags})")
            raw = [x for t in ("otel_logs", "otel_traces") for x in r[t] if case_of(t, x, inp.names) and any("203.0.113.7" in v for c_, k_, v in x if c_ in ("LogAttributes", "SpanAttributes") and k_ in ("source_xff", "src.addr", "client.address"))]
            check(not raw, f"{label}: no visitor's address stands whole in the row of a gateway or a span ({len(raw)}: {[case_of('otel_logs', x, inp.names) for x in raw[:3]]})")
        # ---- the comparison
        rest = undeclared(diffs, used, declared)
        show(rest)
        check(not rest, f"{a.version}{f' with the charts of {CHARTS_FROM}' if CHARTS_FROM else ''} and {b.version} store the same rows, less {len(diffs) - len(rest)} declared differences ({len(rest)} others)")
        for i in sorted(used):
            print(f"     declared: {declared[i][0]} ({sum(1 for d in diffs if declared[i][1](*d))} cells): {declared[i][2]}")
        stale = [d[0] for i, d in enumerate(declared) if i not in used]
        if CHARTS_FROM:
            print(f"     declared and not seen against {CHARTS_FROM}: {stale or 'none'}")
        else:
            check(not stale, f"every declared difference was seen ({stale or len(declared)})")
        # ---- the control
        ctl = differences(ra, rc, inp.names)
        for what, ok in (("the image tag under another name", any(d[2:4] == ("ResourceAttributes", "container.image.tag") and d[5] is None for d in ctl)),
                         ("a file's line with a scope", any(d[2] == "ScopeName" and d[4] == "" and d[5] for d in ctl)),
                         ("an attribute emptied by a set from a missing one", any(d[2:4] == ("LogAttributes", "reason") and d[4] and d[5] == "" for d in ctl))):
            check(ok, f"control: without the chart's rules the comparison finds {what}")
        if FAILS:
            for s in (a, b):
                for n, name in s.c.items():
                    bad = [x for x in s.rig.logs(name).splitlines() if "\terror\t" in x or "\twarn\t" in x or "Error" in x]
                    print(f"--- {s.label} {n}: {len(bad)} warnings and errors\n" + "\n".join(x[:400] for x in bad[:6]))
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
