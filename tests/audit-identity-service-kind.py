#!/usr/bin/env python3
"""A sender's audit record gets the same fields through the replicated audit collector as through its node's agent (otel-collector-daemonset).

kind, one control-plane node and two workers, A and B. The CNI is chosen with CNI=kindnet|canal|calico|cilium (kindnet is kind's own; canal is flannel with Calico's
policy engine; cilium is set up by CILIUM_SETUP_DIR/setup.sh (with kind.yaml and cilium-values.yaml beside it; not part of this repository): Cilium 1.20.5 with kube-proxy replacement, no kube-proxy, envoy as a daemonset). The test runs on three network plugins: kindnet, canal and cilium (calico is accepted too). The test prints the CNI that is
really running (a line of evidence, and for cilium the settings of the ConfigMap cilium-config, compared key by key with the expected production settings) and fails when it is not the one asked for. Installed: a ClickHouse, and the chart (CHART_REF: a git tag of this repository, default
otel-collector-daemonset-0.1.62, the version the installer pins; CHART_REF=work uses the checkout's own chart) with auditCollector.enabled.
The node agents run as they do on a platform (hostPort 4318 and the node-local Service). Two copies of the audit collector, one on A, one on B.

The senders send hand-built OTLP/JSON audit records (event.name audit, scope core/audit). They are NOT written by the audit library (no Go here):
the pipelines read only event.name and the resource, so what is compared is the resource identity and the record as the collector stores it.

  1. identity. A pod in namespace ns-send on node A sends the same record (a) to its node's agent through the hostPort, http://$(HOST_IP):4318,
     (b) to the node-local Service, and (c) 40 times, through the Service of the audit collector. Every row of krateo_audit is compared with (a),
     column by column, resource attribute by resource attribute, record attribute by attribute (the tag t and the sequence number seq are
     the only attributes allowed to differ). Every difference is printed by name. krateo.identity.unverified must be absent in all of them.
     Both copies must have received records (their own receiver counters, read from each pod).
  2. controls, each sent through (a), (b) and the audit Service:
     forge    claims namespace ns-b          -> stored with the real namespace, no marker, no krateo.tmp.*
     ipuid    claims the name, uid and IP of a pod on node B in ns-c  -> nothing of the victim is stored
     host     hostNetwork on A, claims ns-b  -> marker "true", the claim kept; the same through every path
     nat      a source NAT (iptables MASQUERADE on node A, from the sender's address to the copies' addresses): the Service path must give
              the marker (fail closed), the agent path (no NAT there) must still be verified. Not built when iptables refuses: printed as NOT BUILT.
  3. churn. A sender sends 20 records a second for 60 s through the Service; 15 s in, a copy is replaced (rollout restart; delete of one pod). Counted
     exactly: sent, http errors, stored (distinct), duplicates, difference (sent minus stored), rows marked krateo.identity.unverified. A calibration run without an event
     comes first: its counts are the baseline of the counting itself.
  4. kill. The same, with one copy deleted at once (grace period 0); the counts are reported, not asserted.
  6. gRPC (phases grpc, grpc-conn, grpc-gw; the gateway and the PAM hop send over port 4317 on one long-lived connection):
     grpc       the same identity cases over gRPC through the agent and the Service; the gateway's own access-log form (tests/fixtures/gateway-access-log.otlp.jsonl)
                through each way, rows of krateo_audit and otel_logs compared field by field, differences by name.
     grpc-conn  20 records a second for 60 s over ONE connection to the Service; the copy that holds it is deleted (graceful, then grace 0): sent, errors,
                stored, duplicates, difference, and the seconds at which the sender saw the state change.
     grpc-gw    the real agentgateway (v1.8.1) with its access log over OTLP/gRPC to the Service: 200 requests give 200 rows; again with its copy deleted.
                Best effort: the gateway's config syntax is from memory, and a gateway that does not start is reported as NOT MEASURED.
  7. kill9   SIGKILL (from the node: crictl to find the process, kill -9) at the audit copy that holds the sender's connection and at the node agent on the sender's
             node, 20 a second for 60 s, over HTTP (central, hostPort, node-local Service) and gRPC (central, hostPort). "grace 0" in Kubernetes still gives the
             program a SIGTERM and about two seconds; this is the number for a crash. Counts only, nothing asserted but that the sender finished.
  8. churn10 (chart 0.1.66 and later, CHART_REF=work): one sender, 10 records a second for 10 minutes through the Service; one copy is deleted ten times, each
             time after both copies are Ready again. Counted: sent, stored, difference, rows marked krateo.identity.unverified (want 0 in all ten).
  9. slowapi (chart 0.1.66 and later, CHART_REF=work): the API server is slow for the audit copies only (a small TCP proxy in the cluster holds every new
             connection for 8 s; the copies' Deployment is patched to reach the API server through it, by a name the proxy passes through, so the certificate
             still verifies). Control: with the wait removed from the config, a copy that restarts takes records before it knows the senders' pods and rows are
             marked. With the wait (the chart's default), none are marked and the new copy is Ready only after the proxy's delay. Both are counted.
  5. MODE=nock (for chart 0.1.64 and later, run with ds-tol's checkout): no ClickHouse at all. The chart is installed, the audit Deployment and
     the agents must be Ready with no restart; 100 records are sent through the Service; ClickHouse and its tables are created later; exactly
     100 must arrive, once each.

Run: CNI=kindnet python3 tests/audit-identity-service-kind.py [repo-root] [--keep]
     env CNI, CHART_REF, MODE (main | nock), PHASES (comma list of identity,controls,churn,kill; default all), CALICO_VERSION, KIND_NODE_IMAGE
Needs docker, kind, kubectl, helm, git. Own kubeconfig, never the caller's. Exit 0 = every check passed. Every count is printed as a number.
"""
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
from fetch_url import fetch  # noqa: E402  (a few tries for a busy server, then red)

NS, REL = "krateo-system", "idt"
CNI = os.environ.get("CNI", "kindnet")
CHART_REF = os.environ.get("CHART_REF", "otel-collector-daemonset-0.1.62")
MODE = os.environ.get("MODE", "main")
PHASES = [p for p in os.environ.get("PHASES", "identity,controls,churn,kill,churn-old,kill-old").split(",") if p]
CALICO_VERSION = os.environ.get("CALICO_VERSION", "v3.29.3")
CNI_SHA256 = {("v3.29.3", "calico"): "9a575859428b822a224dedafc4238555b6b0f910f2abf12983f20f871860914e",   # of the two manifests, read 2026-12-26;
              ("v3.29.3", "canal"): "16775a130f4460a92a90043b7c57af080be0bca1093120e873f275a66b83aab2"}     # another CALICO_VERSION has none
CILIUM_VERSION = os.environ.get("CILIUM_VERSION", "1.20.5")
# What each way is KNOWN to give, per CNI: "verified" (the sender's pod is found) or "marked" (krateo.identity.unverified). None = no expectation yet:
# the state is reported, never failed. kindnet's node port replaces the sender's address (seen in iptables).
EXPECT = {"kindnet": {"agent-host": "marked", "agent-local": "verified", "central": "verified"},
          "canal": {"agent-host": "verified", "agent-local": "verified", "central": "verified"},
          "calico": {"agent-host": None, "agent-local": None, "central": None},
          "cilium": {"agent-host": "verified", "agent-local": "verified", "central": None}}[CNI if CNI in ("kindnet", "canal", "calico", "cilium") else "calico"]
CLUSTER = "idt-" + uuid.uuid4().hex[:6]
IMG = "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0"
CH = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.3.7")
PY = "python:3.12-alpine"
MARK = "krateo.identity.unverified"
WORK = pathlib.Path(tempfile.mkdtemp(prefix="idt-svc-"))
KC = str(WORK / "kubeconfig")
FAILS = []
RESULTS = []


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def result(line):
    RESULTS.append(line)
    print("RESULT " + line, flush=True)


def sh(*a, check=True, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def helm(*a, **kw):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, *a, **kw)


def node_exec(node, *a, **kw):
    return sh("docker", "exec", node, *a, **kw)


# ---------------------------------------------------------------------------------------------------- the senders
SENDER = r"""
import json, os, sys, time, urllib.request
mode, tag = os.environ["MODE"], os.environ["TAG"]
time.sleep(float(os.environ.get("START_DELAY", "25")))   # lets every collector learn this pod first (the first-seconds case is the churn phase)
claim = json.loads(os.environ.get("CLAIM", "{}"))
if os.environ.get("OWN") == "1":
    claim = {"k8s.namespace.name": os.environ["POD_NS"], "k8s.pod.name": os.environ["POD_NAME"], "k8s.pod.uid": os.environ["POD_UID"], "k8s.pod.ip": os.environ["POD_IP"]}
def kv(k, v): return {"key": k, "value": {"stringValue": v}}
def body(t, seq=None):
    now = str(time.time_ns())
    attrs = [kv("t", t), kv("event.name", "audit"), kv("krateo.audit.schema_version", "1")] + ([kv("seq", str(seq))] if seq is not None else [])
    rec = {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": "audit idt"},
           "eventName": "audit", "attributes": attrs}
    res = [kv("service.name", "idt-test")] + [kv(k, v) for k, v in claim.items()]
    return json.dumps({"resourceLogs": [{"resource": {"attributes": res}, "scopeLogs": [{"scope": {"name": "core/audit"}, "logRecords": [rec]}]}]}).encode()
def post(url, b, timeout):
    urllib.request.urlopen(urllib.request.Request(url, b, {"Content-Type": "application/json"}), timeout=timeout).read()
if mode == "once":
    for name, url, count in json.loads(os.environ["TARGETS"]):
        for i in range(count):
            for attempt in range(10 if name.startswith("agent") else 40):
                try:
                    post(url, body(tag + "." + name, i), 5); break
                except Exception as e:
                    time.sleep(2)
            else:
                print("could not send", name, flush=True)
                if name.startswith("agent"): break
                sys.exit(1)
            time.sleep(0.05)
        print("sent", name, count, flush=True)
    for name, url in json.loads(os.environ.get("ECHOS", "[]")):
        seen = "no answer"
        for attempt in range(5):
            try:
                seen = urllib.request.urlopen(url.replace("{HOST_IP}", os.environ["HOST_IP"]), timeout=5).read().decode().strip()[:64]; break
            except Exception:
                time.sleep(1)
        print("ECHO", name, "saw", seen, "own", os.environ["POD_IP"], "node", os.environ["HOST_IP"], flush=True)
    time.sleep(3)
else:
    rate, secs, url = int(os.environ["RATE"]), int(os.environ["SECS"]), os.environ["URL"].replace("{HOST_IP}", os.environ["HOST_IP"])
    n, err, first = rate * secs, 0, []
    print("streaming", flush=True)
    t0 = time.monotonic()
    for i in range(n):
        d = t0 + i / rate - time.monotonic()
        if d > 0: time.sleep(d)
        try:
            post(url, body(tag, i), 2)
        except Exception as e:
            err += 1
            if len(first) < 3: first.append(type(e).__name__ + " " + str(e)[:80])
    print("done sent", n, "errors", err, first, flush=True)
    time.sleep(3)
"""


def pod_manifest(name, ns, node, env, host=False):
    env = [{"name": "TAG", "value": name}] + [{"name": k, "value": v} for k, v in env.items()] + \
          [{"name": n, "valueFrom": {"fieldRef": {"fieldPath": f}}} for n, f in
           (("POD_IP", "status.podIP"), ("POD_NS", "metadata.namespace"), ("POD_NAME", "metadata.name"), ("POD_UID", "metadata.uid"), ("HOST_IP", "status.hostIP"))]
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns, "labels": {"app": "idt-sender"}},
            "spec": {"restartPolicy": "Never", "nodeName": node, "hostNetwork": host, "dnsPolicy": "ClusterFirstWithHostNet" if host else "ClusterFirst",
                     "containers": [{"name": "s", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", SENDER], "env": env}]}}


def wait_phase(name, ns, want=("Succeeded", "Failed"), tries=240):
    for _ in range(tries):
        ph = kc("get", "pod", name, "-o", "jsonpath={.status.phase}", ns=ns, check=False).strip()
        if ph in want:
            return ph
        time.sleep(2)
    return ph


def infra(pw):
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
---
apiVersion: v1
kind: Service
metadata: {{name: krateo-clickstack-clickhouse-clickhouse-headless}}
spec: {{selector: {{app: ch}}, ports: [{{port: 9000}}]}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: ch}}
spec:
  selector: {{matchLabels: {{app: ch}}}}
  template:
    metadata: {{labels: {{app: ch}}}}
    spec:
      containers:
        - name: ch
          image: {CH}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: otel_writer}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: otel-clickhouse-credentials, key: password}}}}}}
          readinessProbe: {{tcpSocket: {{port: 9000}}, periodSeconds: 2}}
"""


ECHO_SERVER = r"""
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = self.client_address[0].encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("0.0.0.0", 18080), H).serve_forever()
"""


def echo_manifests():
    """A tiny echo (answers with the address it was reached from) behind a hostPort and behind two Services, on every worker."""
    ds = {"apiVersion": "apps/v1", "kind": "DaemonSet", "metadata": {"name": "idt-echo", "namespace": "ns-send"},
          "spec": {"selector": {"matchLabels": {"app": "idt-echo"}}, "template": {"metadata": {"labels": {"app": "idt-echo"}}, "spec": {
              "containers": [{"name": "e", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", ECHO_SERVER],
                              "ports": [{"containerPort": 18080, "hostPort": 18080}]}]}}}}
    svc = lambda n, pol: {"apiVersion": "v1", "kind": "Service", "metadata": {"name": n, "namespace": "ns-send"},
                          "spec": {"selector": {"app": "idt-echo"}, "internalTrafficPolicy": pol, "ports": [{"port": 18080, "targetPort": 18080}]}}
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": [ds, svc("idt-echo-local", "Local"), svc("idt-echo-cluster", "Cluster")]})


def secret_only(pw):
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
"""


def ch(q, fmt=None):
    cmd = 'clickhouse-client -u otel_writer --password="$CLICKHOUSE_PASSWORD" -q "$1"' + (f" --format {fmt}" if fmt else "")
    return kc("exec", "deploy/ch", "--", "sh", "-c", cmd, "x", q).strip()


def ch_rows(q):
    return [json.loads(l) for l in ch(q, "JSONEachRow").splitlines() if l.strip()]


def n_of(q):
    return int(ch(q) or 0)


# ---------------------------------------------------------------------------------------------------- the cluster
def create_cluster():
    if CNI == "cilium":
        return cilium_setup()
    cfg = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "nodes": [{"role": "control-plane"}, {"role": "worker"}, {"role": "worker"}]}
    net = {}
    if CNI != "kindnet":
        net["disableDefaultCNI"] = True
        net["podSubnet"] = "192.168.0.0/16" if CNI == "calico" else "10.244.0.0/16"
    if net:
        cfg["networking"] = net
    (WORK / "kind.yaml").write_text(yaml.safe_dump(cfg))
    args = ["kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--config", str(WORK / "kind.yaml")]
    args += ["--wait", "180s"] if CNI == "kindnet" else ["--wait", "0s"]
    if os.environ.get("KIND_NODE_IMAGE"):
        args += ["--image", os.environ["KIND_NODE_IMAGE"]]
    sh(*args)


def cilium_setup():
    """The kind + Cilium setup script (setup.sh in CILIUM_SETUP_DIR: kind with three nodes, no kube-proxy, a resolver for the nodes,
    Cilium 1.20.5 from its values file). It writes into this test's own kubeconfig (KUBECONFIG) and names the cluster CLUSTER."""
    d = os.environ.get("CILIUM_SETUP_DIR", "/tmp/idt3")
    for f in ("setup.sh", "kind.yaml", "cilium-values.yaml"):
        if not pathlib.Path(d, f).is_file():
            raise SystemExit(f"{d}/{f} is missing (CILIUM_SETUP_DIR)")
    env = dict(os.environ, KUBECONFIG=KC)
    r = subprocess.run(["bash", str(pathlib.Path(d, "setup.sh")), CLUSTER], capture_output=True, text=True, env=env)
    print((r.stdout + r.stderr)[-3000:], flush=True)
    if r.returncode:
        raise SystemExit(f"setup.sh rc={r.returncode}")


def install_cni():
    if CNI == "kindnet":
        return
    if CNI == "cilium":
        return
    url = f"https://raw.githubusercontent.com/projectcalico/calico/{CALICO_VERSION}/manifests/{CNI}.yaml"
    f = str(WORK / "cni.yaml")
    pathlib.Path(f).write_bytes(fetch(url, sha256=CNI_SHA256.get((CALICO_VERSION, CNI))))
    sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "apply", "-f", f)
    sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=420s")


def cni_evidence(nodes):
    """A line of evidence of which CNI runs: the CNI configuration file on a node and the daemonsets of kube-system."""
    conf = node_exec(nodes[0], "sh", "-c", "ls /etc/cni/net.d/ | tr '\\n' ' '").strip()
    ds = kc("get", "ds", "-o", "name", ns="kube-system").replace("daemonset.apps/", "").split()
    print(f"CNI evidence: asked {CNI}; /etc/cni/net.d on {nodes[0]}: {conf}; daemonsets in kube-system: {' '.join(ds)}", flush=True)
    want = {"kindnet": "kindnet", "canal": "canal", "calico": "calico", "cilium": "cilium"}[CNI]
    check(want in conf and want in " ".join(ds) or (CNI == "kindnet" and "kindnet" in conf), f"the CNI that runs is {CNI} (config files '{conf}', daemonsets {ds})")
    if CNI == "cilium":
        check("cilium-envoy" in ds, f"cilium: envoy runs as a daemonset (daemonsets {ds})")
        check("kube-proxy" not in ds, "cilium: there is no kube-proxy")
        cm = json.loads(kc("get", "cm", "cilium-config", "-o", "json", ns="kube-system")).get("data", {})
        platform = {"kube-proxy-replacement": "true", "routing-mode": "tunnel", "tunnel-protocol": "vxlan", "enable-ipv4-masquerade": "true", "bpf-lb-sock": "false",
                    "bpf-lb-external-clusterip": "false", "enable-local-redirect-policy": "true"}
        unset = ("enable-bpf-masquerade", "cni-chaining-mode", "bpf-lb-mode", "enable-host-port", "enable-node-port", "bpf-lb-sock-hostns-only", "enable-endpoint-routes")
        for k, v in platform.items():
            check(cm.get(k) == v, f"cilium-config {k} = {v} as expected (here: {cm.get(k, '(absent)')})")
        for k in unset:
            if k in cm:
                print(f"KNOWN DIFFERENCE: cilium-config writes {k}={cm[k]} here; it is not set in the expected production settings", flush=True)
        print("CILIUM SETTINGS (cilium-config): " + ", ".join(f"{k}={cm.get(k, '(absent)')}" for k in list(platform) + list(unset) + ["enable-l7-proxy", "enable-envoy-config", "datapath-mode"]), flush=True)
        img = kc("get", "ds", "cilium", "-o", "jsonpath={.spec.template.spec.containers[0].image}", ns="kube-system").split("@")[0]
        print(f"CILIUM AGENT IMAGE: {img}", flush=True)
        result("cilium settings: " + ", ".join(f"{k}={cm.get(k, '-')}" for k in list(platform) + list(unset)))


def worker_nodes():
    out = kc("get", "nodes", "-l", "!node-role.kubernetes.io/control-plane", "-o", "jsonpath={.items[*].metadata.name}").split()
    assert len(out) == 2, out
    return sorted(out)


def copies():
    items = json.loads(kc("get", "pods", "-l", "component=audit-collector", "-o", "json"))["items"]
    return {p["metadata"]["name"]: (p["spec"].get("nodeName"), p["status"].get("podIP"), p["status"].get("phase")) for p in items if not p["metadata"].get("deletionTimestamp")}


def ensure_copies_on(a, b):
    for _ in range(8):
        kc("rollout", "status", f"deploy/{REL}-audit", "--timeout=180s")
        time.sleep(5)
        c = copies()
        nodes = sorted(v[0] for v in c.values())
        if len(c) == 2 and nodes == sorted([a, b]) and all(v[2] == "Running" for v in c.values()):
            return c
        if len(c) == 2 and nodes[0] == nodes[1]:
            kc("delete", "pod", sorted(c)[0])
        time.sleep(10)
    return copies()


def accepted(ip):
    """The audit records this copy's receiver has accepted (its own counter), read from inside the cluster."""
    out = kc("exec", "probe", "--", "python3", "-c",
             f"import urllib.request,re;t=urllib.request.urlopen('http://{ip}:8888/metrics',timeout=5).read().decode();"
             "print(sum(float(l.split()[-1]) for l in t.splitlines() if l.startswith('otelcol_receiver_accepted_log_records')))", ns="ns-send")
    return int(float(out.strip() or 0))


# ---------------------------------------------------------------------------------------------------- comparing rows
def audit_rows(tag_like):
    rows = ch_rows(f"SELECT * FROM default.krateo_audit WHERE startsWith(LogAttributes['t'], '{tag_like}')")
    return rows


def normal(row):
    """A row without what may differ by design: the times, the tag t and the sequence number seq."""
    r = {k: v for k, v in row.items() if not k.startswith("Timestamp")}
    la = dict(r.get("LogAttributes") or {})
    la.pop("t", None)
    la.pop("seq", None)
    r["LogAttributes"] = la
    return r


def diff_names(a, b):
    """Every difference between two normalised rows, by name."""
    out = []
    for col in sorted(set(a) | set(b)):
        va, vb = a.get(col), b.get(col)
        if isinstance(va, dict) or isinstance(vb, dict):
            va, vb = va or {}, vb or {}
            for key in sorted(set(va) | set(vb)):
                if va.get(key) != vb.get(key):
                    out.append(f"{col}[{key}]: {'absent' if key not in va else 'differs'} vs {'absent' if key not in vb else 'differs'}")
        elif va != vb:
            out.append(f"{col}: differs")
    return out


def wait_rows(tag_like, want, timeout=150):
    end = time.time() + timeout
    rows = []
    while time.time() < end:
        rows = audit_rows(tag_like)
        if len(rows) >= want:
            break
        time.sleep(4)
    return rows


# ---------------------------------------------------------------------------------------------------- the phases
def ep_agent_host():
    return "http://$(HOST_IP):4318/v1/logs"


def run_once_sender(case, node, claim=None, host=False, own=False, svc_count=1, nat_hook=None):
    """One pod that sends one record through the node agent's hostPort, one through the node-local Service, svc_count through the audit Service."""
    tag = f"{case}-{uuid.uuid4().hex[:6]}"
    targets = [["agent-host", f"http://{{HOST_IP}}:4318/v1/logs", 1], ["agent-local", f"http://{REL}-local.{NS}.svc.cluster.local:4318/v1/logs", 1],
               ["central", f"http://{REL}-audit.{NS}.svc.cluster.local:4318/v1/logs", svc_count]]
    env = {"TARGETS": "@TARGETS@", "MODE": "once"}
    pm = pod_manifest(tag, "ns-send", node, env, host)
    # HOST_IP is a downward-API variable: the sender expands it itself
    senderenv = {e["name"]: e for e in pm["spec"]["containers"][0]["env"]}
    senderenv["TARGETS"] = {"name": "TARGETS", "value": json.dumps(targets)}
    senderenv["ECHOS"] = {"name": "ECHOS", "value": json.dumps([["agent-host", "http://{HOST_IP}:18080/"], ["agent-local", "http://idt-echo-local.ns-send.svc.cluster.local:18080/"],
                                                                 ["central", "http://idt-echo-cluster.ns-send.svc.cluster.local:18080/"]])}
    if own:
        senderenv["OWN"] = {"name": "OWN", "value": "1"}
    elif claim is not None:
        senderenv["CLAIM"] = {"name": "CLAIM", "value": json.dumps(claim)}
    pm["spec"]["containers"][0]["env"] = list(senderenv.values())
    script = pm["spec"]["containers"][0]["command"][2]
    pm["spec"]["containers"][0]["command"][2] = script.replace('for name, url, count in json.loads(os.environ["TARGETS"]):',
                                                              'for name, url, count in json.loads(os.environ["TARGETS"]):\n        url = url.replace("{HOST_IP}", os.environ["HOST_IP"])')
    kc("apply", "-f", "-", ns="ns-send", input=json.dumps(pm))
    if nat_hook:
        for _ in range(60):
            ip = kc("get", "pod", tag, "-o", "jsonpath={.status.podIP}", ns="ns-send").strip()
            if ip:
                break
            time.sleep(1)
        nat_hook(ip)
    ph = wait_phase(tag, "ns-send")
    log = kc("logs", tag, ns="ns-send", check=False).strip().splitlines()
    check(ph == "Succeeded", f"sender {tag} finished ({ph}; {log[-1] if log else 'no log'})")
    for l in log:
        if l.startswith("ECHO "):
            result(f"{CNI} {case}{' (hostNetwork)' if host else ''}: {l}")
        if l.startswith("could not send"):
            print(f"NOTE {case}: {l}", flush=True)
    ident = json.loads(kc("get", "pod", tag, "-o", "json", ns="ns-send"))
    return tag, {"name": tag, "uid": ident["metadata"]["uid"], "ip": ident["status"].get("podIP", "")}


def label():
    return CNI + ""


def state(rs):
    """rs: a list of ResourceAttributes. verified (no marker), marked (all marked), mixed, or no rows."""
    if not rs:
        return "no rows"
    m = [r.get(MARK) == "true" for r in rs]
    return "marked" if all(m) else ("verified" if not any(m) else "mixed")


def judge(case, way, rs, true_ok):
    """The state of one way for one case, against the table EXPECT (None = reported only). A verified row must carry the TRUE identity, on every CNI."""
    st, exp = state(rs), EXPECT[way]
    result(f"{label()} {case} / {way}: {st} ({len(rs)} rows)" + (f", expected {exp}" if exp else ", no expectation (reported)"))
    if st == "verified":
        ok = all(true_ok(r) for r in rs)
        check(ok, f"{case} / {way}: verified rows carry the true identity ({len(rs)} rows)" + ("" if ok else f" {rs[:1]}"))
    if exp is not None:
        check(st == exp, f"{case} / {way}: the state is {exp} as known for {label()} (it is {st}, {len(rs)} rows)")


def phase_identity(a, b):
    tag, ident = run_once_sender("honest", a, claim={}, svc_count=40)
    rows = wait_rows(tag + ".", 42)
    by = {"agent-host": [], "agent-local": [], "central": []}
    for r in rows:
        by[r["LogAttributes"]["t"].split(".", 1)[1]].append(r)
    result(f"{label()} identity honest: rows agent-host {len(by['agent-host'])} (want 1), agent-local {len(by['agent-local'])} (want 1), central {len(by['central'])} (want 40)")
    check(len(by["central"]) == 40 and len(by["agent-local"]) == 1, f"every record arrived: central {len(by['central'])} of 40, agent-local {len(by['agent-local'])} of 1 (agent-host {len(by['agent-host'])} of 1: reported)")
    true_ok = lambda r: (r.get("k8s.namespace.name") == "ns-send" and r.get("k8s.pod.name") == tag and r.get("k8s.pod.uid") == ident["uid"] and r.get("k8s.node.name") == a)
    for way in ("agent-host", "agent-local", "central"):
        judge("honest", way, [r["ResourceAttributes"] for r in by[way]], true_ok)
    ref_name = next((w for w in ("agent-host", "agent-local") if by[w] and state([r["ResourceAttributes"] for r in by[w]]) == "verified"), None)
    if ref_name is None:
        print("NOT MEASURED the comparison: no agent way gave a verified row to compare against", flush=True)
    else:
        ref = normal(by[ref_name][0])
        for way, rs in by.items():
            names = {}
            for r in rs:
                for d in diff_names(ref, normal(r)):
                    names.setdefault(d, []).append(way)
            st = state([r["ResourceAttributes"] for r in rs])
            print(f"DIFFERENCES of {way} ({st}) against {ref_name}'s row, by name: {sorted(names) if names else 'none'}", flush=True)
            result(f"{label()} identity honest: {way} ({st}) differs from {ref_name} in {len(names)} name(s): {sorted(names)}")
            if st == "verified":
                check(not names, f"{way}: every column and attribute is identical to {ref_name}'s ({len(names)} differences)")
    c = copies()
    got = {p: accepted(v[1]) for p, v in c.items()}
    result(f"{label()} identity honest: audit records accepted per copy {got} on nodes { {p: v[0] for p, v in c.items()} }")
    check(len(got) == 2 and all(n > 0 for n in got.values()), f"both copies have received records ({got})")
    return tag


def stored_rows_by_path(tag):
    out = {"agent-host": [], "agent-local": [], "central": []}
    for r in audit_rows(tag + "."):
        out[r["LogAttributes"]["t"].split(".", 1)[1]].append(r["ResourceAttributes"])
    return out


def await_paths(tag):
    paths, end = None, time.time() + 120
    while time.time() < end:
        paths = stored_rows_by_path(tag)
        if all(paths[p] for p in ("agent-local", "central")):
            break
        time.sleep(4)
    return paths


def phase_controls(a, b):
    victim = json.loads(kc("get", "pod", "victim", "-o", "json", ns="ns-c"))
    v = {"k8s.namespace.name": "ns-b", "k8s.pod.name": "victim", "k8s.pod.ip": victim["status"]["podIP"], "k8s.pod.uid": victim["metadata"]["uid"]}
    for case, claim in (("forge", {"k8s.namespace.name": "ns-b"}), ("ipuid", v)):
        tag, ident = run_once_sender(case, a, claim=claim)
        paths = await_paths(tag)

        def true_ok(r, tag=tag, ident=ident, case=case):
            return (r.get("k8s.namespace.name") == "ns-send" and r.get("k8s.pod.name") == tag and r.get("k8s.pod.uid") == ident["uid"] and MARK not in r
                    and not any(k.startswith("krateo.tmp.") for k in r)
                    and (case != "ipuid" or all("victim" not in json.dumps(r) and v["k8s.pod.uid"] not in json.dumps(r) and v["k8s.pod.ip"] not in json.dumps(r) for _ in [0])))
        for path, rs in paths.items():
            judge(case, path, rs, true_ok)
    # hostNetwork: unresolvable in every way: the claim is kept and the record is marked
    tag, ident = run_once_sender("host", a, claim={"k8s.namespace.name": "ns-b"}, host=True)
    paths = await_paths(tag)
    for path, rs in paths.items():
        result(f"{label()} host / {path}: {state(rs)} ({len(rs)} rows)")
        if not rs and path == "agent-host":
            print("NOT MEASURED host through agent-host (nothing arrived)", flush=True)
            continue
        ok = len(rs) >= 1 and all(r.get("k8s.namespace.name") == "ns-b" and r.get(MARK) == "true" for r in rs)
        check(ok, f"host / {path}: its claim ns-b is kept and {MARK} is \"true\" ({len(rs)} rows)" + ("" if ok else f" {rs[:1]}"))
    # source NAT on the Service path
    c = copies()
    rules = []

    def nat_hook(ip):
        for _, (node, cip, _) in c.items():
            r = ["iptables", "-t", "nat", "-I", "POSTROUTING", "1", "-s", ip, "-d", cip, "-p", "tcp", "--dport", "4318", "-j", "MASQUERADE"]
            p = subprocess.run(["docker", "exec", a, *r], capture_output=True, text=True)
            if p.returncode:
                print(f"NOT BUILT source NAT: {p.stderr.strip()[:200]}", flush=True)
                return
            rules.append(r)
    tag, ident = run_once_sender("nat", a, claim={}, nat_hook=nat_hook)
    try:
        paths = await_paths(tag)
        if not rules:
            print("NOT BUILT source NAT: no rule was added, so the case is not measured", flush=True)
            result(f"{label()} controls nat: NOT BUILT")
        else:
            cen = paths["central"]
            result(f"{label()} nat / central: {state(cen)} ({len(cen)} rows)")
            if CNI == "cilium":
                print("NOTE nat on cilium: an iptables rule on the node may not touch eBPF-handled packets; reported, not asserted", flush=True)
            else:
                check(cen and all(r.get(MARK) == "true" for r in cen), f"nat / central: the source address is a node's, so the record is marked {MARK} ({len(cen)} rows, marked {sum(r.get(MARK) == 'true' for r in cen)})")
            true_ok = lambda r: r.get("k8s.pod.name") == tag and MARK not in r
            for way in ("agent-host", "agent-local"):
                judge("nat (no NAT on the agent ways)", way, paths[way], true_ok)
    finally:
        for r in rules:
            subprocess.run(["docker", "exec", a, *[x if x != "-I" else "-D" for x in r if x != "1"]], capture_output=True, text=True)


def stream(name, node, secs, event=None, rate=20, url=None, grpc=False):
    """A sender sends rate records a second for secs seconds through the Service; at 15 s event() runs. Exact counts afterwards."""
    tag = f"{name}-{uuid.uuid4().hex[:6]}"
    env = {"MODE": "stream", "RATE": str(rate), "SECS": str(secs), "URL": url or f"http://{REL}-audit.{NS}.svc.cluster.local:4318/v1/logs", "START_DELAY": "25", "CLAIM": "{}"}
    if grpc:
        env = {"MODE": "stream", "RATE": str(rate), "SECS": str(secs), "URL": url or f"{REL}-audit.{NS}.svc.cluster.local:4317", "START_DELAY": "25", "CLAIM": "{}"}
        kc("apply", "-f", "-", ns="ns-send", input=json.dumps(grpc_pod(tag, node, env)))
    else:
        kc("apply", "-f", "-", ns="ns-send", input=json.dumps(pod_manifest(tag, "ns-send", node, env)))
    for _ in range(180):
        if "streaming" in kc("logs", tag, ns="ns-send", check=False):
            break
        time.sleep(1)
    time.sleep(15)
    if event:
        event()
    ph = wait_phase(tag, "ns-send", tries=int(secs) + 200)
    log = kc("logs", tag, ns="ns-send", check=False).strip().splitlines()
    n = rate * secs
    # nothing new for 25 s
    prev, quiet = -1, time.monotonic()
    end = time.monotonic() + 240
    got = 0
    while time.monotonic() < end and time.monotonic() - quiet < 25:
        got = n_of(f"SELECT uniqExact(LogAttributes['seq']) FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}'")
        if got != prev:
            prev, quiet = got, time.monotonic()
        time.sleep(3)
    rows = n_of(f"SELECT count() FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}'")
    marked = n_of(f"SELECT countIf(ResourceAttributes['{MARK}'] = 'true') FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}'")
    errs = re.search(r"errors (\d+)", log[-1] if log else "")
    trans = [l for l in log if l.startswith("TRANS ")]
    return {"tag": tag, "phase": ph, "sent": n, "transitions": trans, "http_errors": int(errs.group(1)) if errs else None, "stored": got, "rows": rows,
            "duplicates": rows - got, "difference": n - got, "marked": marked}


def phase_churn(a, b):
    r = stream("calib", a, 10)
    result(f"churn calibration (no event, 20/s for 10 s): {r}")
    check(r["difference"] == 0 and r["marked"] == 0 and r["phase"] == "Succeeded", f"calibration: sent {r['sent']}, stored {r['stored']}, difference {r['difference']}, marked {r['marked']}")
    r = stream("roll", a, 60, event=lambda: kc("rollout", "restart", f"deploy/{REL}-audit"))
    result(f"churn rollout restart (both copies replaced, one after the other), 20/s for 60 s: {r}")
    check(r["difference"] == 0, f"rollout restart: sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}")
    check(r["marked"] == 0, f"rollout restart: rows marked {MARK}: {r['marked']} of {r['rows']} (want 0)")
    ensure_copies_on(*worker_nodes())
    r = stream("one", a, 60, event=lambda: kc("delete", "pod", sorted(copies())[0], "--wait=false"))
    result(f"churn one copy deleted (graceful), 20/s for 60 s: {r}")
    check(r["difference"] == 0, f"one copy replaced: sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}")
    check(r["marked"] == 0, f"one copy replaced: rows marked {MARK}: {r['marked']} of {r['rows']} (want 0)")
    ensure_copies_on(*worker_nodes())


def agent_pod(node):
    items = json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/instance={REL},component=agent-collector", "-o", "json"))["items"]
    names = [p["metadata"]["name"] for p in items if p["spec"].get("nodeName") == node and not p["metadata"].get("deletionTimestamp")]
    assert len(names) == 1, names
    return names[0]


def wait_agent(node):
    kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=300s")
    time.sleep(10)


def phase_churn_old(a, b):
    """The old way: senders on node A use the node's agent; the agent on A is replaced while they send (the gap of the node-agent way)."""
    for way, url in (("host", "http://{HOST_IP}:4318/v1/logs"), ("local", f"http://{REL}-local.{NS}.svc.cluster.local:4318/v1/logs")):
        r = stream(f"oldroll-{way}", a, 60, event=lambda: kc("delete", "pod", agent_pod(a), "--wait=false"), url=url)
        result(f"{label()} old way ({way}): agent on the sender's node deleted (graceful), 20/s for 60 s: {r}")
        check(r["phase"] == "Succeeded", f"old way ({way}) graceful: sender finished; sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}, marked {r['marked']} (reported)")
        wait_agent(a)


def phase_kill_old(a, b):
    for way, url in (("host", "http://{HOST_IP}:4318/v1/logs"), ("local", f"http://{REL}-local.{NS}.svc.cluster.local:4318/v1/logs")):
        r = stream(f"oldkill-{way}", a, 60, event=lambda: kc("delete", "pod", agent_pod(a), "--grace-period=0", "--force", "--wait=false"), url=url)
        result(f"{label()} old way ({way}): agent on the sender's node killed at once, 20/s for 60 s: {r}")
        check(r["phase"] == "Succeeded", f"old way ({way}) kill: sender finished; sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}, marked {r['marked']} (reported)")
        wait_agent(a)


def phase_kill(a, b):
    r = stream("kill", a, 60, event=lambda: kc("delete", "pod", sorted(copies())[0], "--grace-period=0", "--force", "--wait=false"))
    result(f"kill one copy at once (grace 0), 20/s for 60 s: {r}")
    check(r["rows"] >= 1 and r["stored"] <= r["sent"], f"kill: sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}, marked {r['marked']} (reported, not asserted)")
    ensure_copies_on(*worker_nodes())



# ---------------------------------------------------------------------------------------------------- gRPC (port 4317): the gateway and the PAM hop use ONE long-lived connection
GRPC_SENDER = r"""
import json, os, sys, time
import grpc
from google.protobuf import json_format
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as pb, logs_service_pb2_grpc as pbg
mode, tag, host_ip = os.environ["MODE"], os.environ["TAG"], os.environ["HOST_IP"]
time.sleep(float(os.environ.get("START_DELAY", "25")))
claim = json.loads(os.environ.get("CLAIM", "{}"))
def kv(k, v): return {"key": k, "value": {"stringValue": v}}
def audit(t, seq=None):
    now = str(time.time_ns())
    attrs = [kv("t", t), kv("event.name", "audit"), kv("krateo.audit.schema_version", "1")] + ([kv("seq", str(seq))] if seq is not None else [])
    rec = {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": "audit idt"}, "eventName": "audit", "attributes": attrs}
    res = [kv("service.name", "idt-test")] + [kv(k, v) for k, v in claim.items()]
    r = pb.ExportLogsServiceRequest(); json_format.Parse(json.dumps({"resourceLogs": [{"resource": {"attributes": res}, "scopeLogs": [{"scope": {"name": "core/audit"}, "logRecords": [rec]}]}]}), r)
    return r
def addr(a): return a.replace("{HOST_IP}", host_ip)
if mode == "once":
    for name, a, count in json.loads(os.environ["TARGETS"]):
        ch = grpc.insecure_channel(addr(a)); stub = pbg.LogsServiceStub(ch)
        for i in range(count):
            for attempt in range(10 if name.startswith("agent") else 40):
                try:
                    stub.Export(audit(tag + "." + name, i), timeout=5); break
                except Exception:
                    time.sleep(2)
            else:
                print("could not send", name, flush=True); break
            time.sleep(0.05)
        print("sent", name, count, flush=True)
    fx = os.environ.get("FIXTURE", "")
    for name, a, base in json.loads(os.environ.get("FIXTURE_TARGETS", "[]")):
        ch = grpc.insecure_channel(addr(a)); stub = pbg.LogsServiceStub(ch)
        for i, line in enumerate([l for l in fx.splitlines() if l.strip()]):
            r = pb.ExportLogsServiceRequest(); json_format.Parse(line, r)
            for rl in r.resource_logs:
                for sl in rl.scope_logs:
                    for lr in sl.log_records:
                        lr.time_unix_nano = base + i * 1000; lr.observed_time_unix_nano = base + i * 1000
            for attempt in range(10):
                try:
                    stub.Export(r, timeout=5); break
                except Exception:
                    time.sleep(2)
            else:
                print("could not send fixture", name, flush=True); break
        print("sent fixture", name, flush=True)
    time.sleep(3)
else:
    rate, secs, a = int(os.environ["RATE"]), int(os.environ["SECS"]), addr(os.environ["URL"])
    ch = grpc.insecure_channel(a); stub = pbg.LogsServiceStub(ch)
    n, err, state, first = rate * secs, 0, None, []
    print("streaming", flush=True)
    t0 = time.monotonic()
    for i in range(n):
        d = t0 + i / rate - time.monotonic()
        if d > 0: time.sleep(d)
        try:
            stub.Export(audit(tag, i), timeout=2); s = "ok"
        except Exception as e:
            err += 1; s = "fail"
            if len(first) < 2: first.append(type(e).__name__ + " " + str(getattr(e, "code", lambda: "")())[:40])
        if s != state:
            print("TRANS %.1f %s" % (time.monotonic() - t0, s), flush=True); state = s
    print("done sent", n, "errors", err, first, flush=True)
    time.sleep(3)
"""


def grpc_pod(name, node, env, host=False):
    pm = pod_manifest(name, "ns-send", node, env, host)
    c = pm["spec"]["containers"][0]
    c["command"] = ["sh", "-c", 'pip install -q --no-cache-dir grpcio opentelemetry-proto >/tmp/pip.log 2>&1 || { echo "pip failed"; tail -3 /tmp/pip.log; exit 3; }; exec python3 -c "$GRPC_SCRIPT"']
    c["env"] = [e for e in c["env"]] + [{"name": "GRPC_SCRIPT", "value": GRPC_SENDER}]
    return pm


def run_grpc_once(case, node, claim=None, host=False, targets=None, fixture=None):
    tag = f"{case}-{uuid.uuid4().hex[:6]}"
    env = {"MODE": "once", "TARGETS": json.dumps(targets or []), "CLAIM": json.dumps(claim or {}), "START_DELAY": "25"}
    if fixture:
        env["FIXTURE"] = fixture[0]
        env["FIXTURE_TARGETS"] = json.dumps(fixture[1])
    kc("apply", "-f", "-", ns="ns-send", input=json.dumps(grpc_pod(tag, node, env, host)))
    ph = wait_phase(tag, "ns-send", tries=300)
    log = kc("logs", tag, ns="ns-send", check=False).strip().splitlines()
    check(ph == "Succeeded", f"grpc sender {tag} finished ({ph}; {' | '.join(log[-3:])})")
    ident = json.loads(kc("get", "pod", tag, "-o", "json", ns="ns-send"))
    return tag, {"uid": ident["metadata"]["uid"], "ip": ident["status"].get("podIP", "")}


def compare_ways(case, by):
    """Field by field: every way's rows against the first verified agent way's first row, differences by name."""
    ref_name = next((w for w in ("agent-host", "agent-local") if by[w] and state([r["ResourceAttributes"] for r in by[w]]) == "verified"), None)
    if ref_name is None:
        print(f"NOT MEASURED the comparison for {case}: no agent way gave a verified row", flush=True)
        return
    ref = normal(by[ref_name][0])
    for way, rs in by.items():
        names = {}
        for r in rs:
            for d in diff_names(ref, normal(r)):
                names.setdefault(d, []).append(way)
        st = state([r["ResourceAttributes"] for r in rs])
        print(f"DIFFERENCES {case}: {way} ({st}) against {ref_name}, by name: {sorted(names) if names else 'none'}", flush=True)
        result(f"{label()} {case}: {way} ({st}) differs from {ref_name} in {len(names)} name(s): {sorted(names)}")
        if st == "verified":
            check(not names, f"{case}: {way} is identical to {ref_name} ({len(names)} differences)")


def phase_grpc(a, b):
    tg = [["agent-host", "{HOST_IP}:4317", 20], ["agent-local", f"{REL}-local.{NS}.svc.cluster.local:4317", 20], ["central", f"{REL}-audit.{NS}.svc.cluster.local:4317", 20]]
    for case, claim in (("grpc-honest", {}), ("grpc-forge", {"k8s.namespace.name": "ns-b"})):
        tag, ident = run_grpc_once(case, a, claim=claim, targets=tg)
        end, by = time.time() + 120, None
        while time.time() < end:
            rows = audit_rows(tag + ".")
            by = {"agent-host": [], "agent-local": [], "central": []}
            for r in rows:
                by[r["LogAttributes"]["t"].split(".", 1)[1]].append(r)
            if len(by["agent-local"]) >= 20 and len(by["central"]) >= 20:
                break
            time.sleep(4)
        result(f"{label()} {case}: rows agent-host {len(by['agent-host'])}, agent-local {len(by['agent-local'])}, central {len(by['central'])} (want 20 each)")
        check(len(by["central"]) == 20 and len(by["agent-local"]) == 20, f"{case}: every record arrived (central {len(by['central'])} of 20, agent-local {len(by['agent-local'])} of 20, agent-host {len(by['agent-host'])} of 20 reported)")
        true_ok = lambda r, tag=tag, ident=ident: (r.get("k8s.namespace.name") == "ns-send" and r.get("k8s.pod.name") == tag and r.get("k8s.pod.uid") == ident["uid"] and MARK not in r)
        for way in by:
            judge(case, way, [r["ResourceAttributes"] for r in by[way]], true_ok)
        if case == "grpc-honest":
            compare_ways(case, {w: [r for r in rs[:1]] for w, rs in by.items()})
    # the gateway's own form: the three access-log records of tests/fixtures/gateway-access-log.otlp.jsonl, through each way, with their own time
    fx = pathlib.Path(__file__).resolve().parent / "fixtures" / "gateway-access-log.otlp.jsonl"
    base = time.time_ns() - 3 * 86400 * 10**9
    ways = {"agent-host": base, "agent-local": base + 3600 * 10**9, "central": base + 7200 * 10**9}
    ft = [[w, dict((n, ad) for n, ad, _ in tg)[w], ways[w]] for w in ways]
    tag, ident = run_grpc_once("grpc-gwform", a, claim={}, fixture=(fx.read_text(), ft))
    time.sleep(20)
    out = {}
    for tbl in ("krateo_audit", "otel_logs"):
        out[tbl] = {}
        for w, bs in ways.items():
            out[tbl][w] = ch_rows(f"SELECT * FROM default.{tbl} WHERE toUnixTimestamp64Nano(Timestamp) BETWEEN {bs} AND {bs + 10000} ORDER BY Timestamp")
        counts = {w: len(v) for w, v in out[tbl].items()}
        result(f"{label()} gateway form in {tbl}: rows per way {counts} (3 records sent per way)")
        check(counts["agent-local"] == counts["central"], f"gateway form in {tbl}: the node agent and the central collector kept the same number of rows ({counts['agent-local']} and {counts['central']})")
        check(counts["central"] > 0 or tbl == "krateo_audit", f"gateway form in {tbl}: rows arrived through the central collector ({counts['central']})")
        ref = out[tbl]["agent-local"]
        for w in ("central", "agent-host"):
            names = {}
            for r1, r2 in zip(ref, out[tbl][w]):
                for d in diff_names(normal(r1), normal(r2)):
                    names.setdefault(d, []).append(w)
            print(f"DIFFERENCES gateway form in {tbl}: {w} against agent-local, by name: {sorted(names) if names else 'none'} ({min(len(ref), len(out[tbl][w]))} row pairs)", flush=True)
            result(f"{label()} gateway form in {tbl}: {w} differs from agent-local in {len(names)} name(s): {sorted(names)}")
            if w == "central":
                check(not names, f"gateway form in {tbl}: central is identical to agent-local, field by field ({len(names)} differences)")


def phase_grpc_conn(a, b):
    for name, grace in (("gconn-graceful", []), ("gconn-kill", ["--grace-period=0", "--force"])):
        info = {}

        def event(grace=grace, info=info):
            c = copies()
            c1 = {p: accepted(v[1]) for p, v in c.items()}
            time.sleep(5)
            c2 = {p: accepted(v[1]) for p, v in c.items()}
            holder = max(c, key=lambda p: c2[p] - c1[p])
            info.update({"holder": holder, "rate_per_copy": {p: c2[p] - c1[p] for p in c}, "before": c2})
            kc("delete", "pod", holder, "--wait=false", *grace)
        r = stream(name, a, 60, event=event, grpc=True)
        c = copies()
        info["after"] = {p: accepted(v[1]) for p, v in c.items()}
        result(f"{label()} grpc one connection, holder deleted ({'grace 0' if grace else 'graceful'}), 20/s for 60 s: {r}; counters {info}")
        check(r["phase"] == "Succeeded" and r["stored"] > 0, f"{name}: sent {r['sent']}, errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}, duplicates {r['duplicates']}, marked {r['marked']} (reported); transitions {r.get('transitions')}")
        ensure_copies_on(*worker_nodes())


GW_CONFIG = """
frontendPolicies:
  accessLog:
    otlp:
      host: %s
      protocol: grpc
binds:
- port: 3000
  listeners:
  - routes:
    - policies:
        directResponse:
          body: ok
          status: 200
"""


def phase_grpc_gw(a, b):
    """The real sender: agentgateway v1.8.1 with its access log over OTLP/gRPC to the Service. Best effort: the config syntax is from memory; a gateway that does not start is NOT MEASURED."""
    img = os.environ.get("GATEWAY_IMAGE", "cr.agentgateway.dev/agentgateway:v1.8.1")
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "idt-gw", "namespace": "ns-send"}, "data": {"config.yaml": GW_CONFIG % f"{REL}-audit.{NS}.svc.cluster.local:4317"}}
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "idt-gw", "namespace": "ns-send", "labels": {"app": "idt-gw"}},
           "spec": {"nodeName": a, "containers": [{"name": "g", "image": img, "imagePullPolicy": "IfNotPresent", "args": ["-f", "/config/config.yaml"],
                                                   "volumeMounts": [{"name": "c", "mountPath": "/config"}]}], "volumes": [{"name": "c", "configMap": {"name": "idt-gw"}}]}}
    kc("apply", "-f", "-", ns="ns-send", input=json.dumps({"apiVersion": "v1", "kind": "List", "items": [cm, pod]}))
    ip = ""
    for _ in range(120):
        ph = kc("get", "pod", "idt-gw", "-o", "jsonpath={.status.phase}", ns="ns-send", check=False).strip()
        ip = kc("get", "pod", "idt-gw", "-o", "jsonpath={.status.podIP}", ns="ns-send", check=False).strip()
        if ph == "Running" and ip:
            break
        time.sleep(2)
    time.sleep(5)
    glog = kc("logs", "idt-gw", ns="ns-send", check=False).strip().splitlines()
    ph = kc("get", "pod", "idt-gw", "-o", "jsonpath={.status.phase}", ns="ns-send", check=False).strip()
    if ph != "Running":
        print(f"NOT MEASURED the real gateway: it is {ph}; its log: " + " | ".join(l[:200] for l in glog[-5:]), flush=True)
        result(f"{label()} real gateway: NOT MEASURED (pod {ph})")
        return
    def hits(prefix):
        # the gateway's own field for the path is url.path (1.8.1, read in a real record); older versions wrote http.path
        path = "if(LogAttributes['url.path'] != '', LogAttributes['url.path'], LogAttributes['http.path'])"
        return n_of(f"SELECT uniqExact({path}) FROM default.otel_logs WHERE LogAttributes['gateway'] != '' AND startsWith({path}, '/{prefix}/')")

    def drive(prefix, n, event=None):
        kc("exec", "probe", "--", "python3", "-c",
           f"import urllib.request,time\nfor i in range({n}):\n    urllib.request.urlopen('http://{ip}:3000/{prefix}/'+str(i),timeout=5).read()\n    time.sleep(0.1)\n", ns="ns-send") if event is None else None
    # 200 requests, then count the rows
    p1 = "gw" + uuid.uuid4().hex[:6]
    drive(p1, 200)
    end, got = time.time() + 90, 0
    while time.time() < end:
        got = hits(p1)
        if got >= 200:
            break
        time.sleep(4)
    result(f"{label()} real gateway: 200 requests, access-log rows with their own path {got}")
    check(got == 200, f"real gateway: 200 requests give 200 access-log rows in otel_logs ({got})")
    # again, with the copy it hangs on deleted in the middle (graceful)
    p2 = "gw" + uuid.uuid4().hex[:6]
    c = copies(); c1 = {p: accepted(v[1]) for p, v in c.items()}
    import threading
    th = threading.Thread(target=lambda: drive(p2, 200)); th.start()
    time.sleep(8)
    c2 = {p: accepted(v[1]) for p, v in c.items()}
    holder = max(c, key=lambda p: c2[p] - c1[p])
    kc("delete", "pod", holder, "--wait=false")
    th.join()
    end, got2, prev, quiet = time.time() + 120, 0, -1, time.time()
    while time.time() < end and time.time() - quiet < 25:
        got2 = hits(p2)
        if got2 != prev:
            prev, quiet = got2, time.time()
        time.sleep(3)
    glog = kc("logs", "idt-gw", ns="ns-send", check=False).strip().splitlines()
    errs = [l[:200] for l in glog if any(k in l.lower() for k in ("otlp", "export", "grpc")) and any(k in l.lower() for k in ("error", "warn", "fail"))]
    result(f"{label()} real gateway: copy it hangs on ({holder}) deleted in the middle: 200 requests, rows {got2}, difference {200 - got2}; gateway log lines about export trouble: {len(errs)} {errs[:3]}")
    check(got2 > 0, f"real gateway with a copy deleted: rows {got2} of 200 (reported), difference {200 - got2}")
    ensure_copies_on(*worker_nodes())


def sigkill(node, pod):
    """SIGKILL the pod's main process from the node (no SIGTERM, no preStop, no drain): the container runtime then restarts it."""
    pid = node_exec(node, "sh", "-c",
                    f"p=$(crictl pods --name '^{pod}$' -q | head -1); c=$(crictl ps --pod $p -q | head -1); crictl inspect -o go-template --template '{{{{.info.pid}}}}' $c").strip()
    assert pid.isdigit(), f"no pid for {pod} on {node}: {pid!r}"
    node_exec(node, "kill", "-9", pid)
    return pid


def phase_kill9(a, b):
    """SIGKILL at the collector's process while senders send 20/s for 60 s: central copy (HTTP and gRPC), node agent on the sender's node (HTTP by hostPort and by the node-local Service, gRPC by hostPort)."""
    def central_event(info):
        def ev():
            c = copies()
            c1 = {p: accepted(v[1]) for p, v in c.items()}
            time.sleep(5)
            c2 = {p: accepted(v[1]) for p, v in c.items()}
            holder = max(c, key=lambda p: c2[p] - c1[p])
            info.update({"killed": holder, "rate_per_copy": {p: c2[p] - c1[p] for p in c}})
            info["pid"] = sigkill(c[holder][0], holder)
        return ev

    def agent_event(info):
        def ev():
            pod = agent_pod(a)
            info.update({"killed": pod}); info["pid"] = sigkill(a, pod)
        return ev
    cases = [("k9-central-http", None, False, central_event), ("k9-central-grpc", None, True, central_event),
             ("k9-agent-http-host", "http://{HOST_IP}:4318/v1/logs", False, agent_event),
             ("k9-agent-http-local", f"http://{REL}-local.{NS}.svc.cluster.local:4318/v1/logs", False, agent_event),
             ("k9-agent-grpc-host", "{HOST_IP}:4317", True, agent_event)]
    for name, url, g, ev in cases:
        info = {}
        r = stream(name, a, 60, event=ev(info), url=url, grpc=g)
        result(f"{label()} SIGKILL {name}, 20/s for 60 s: {r}; {info}")
        check(r["phase"] == "Succeeded", f"{name}: sender finished; sent {r['sent']}, errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}, duplicates {r['duplicates']}, marked {r['marked']} (reported); transitions {r.get('transitions')}")
        ensure_copies_on(*worker_nodes())
        wait_agent(a)


PODLIST_PROXY = r"""
import os, socket, threading, time
D = float(os.environ["DELAY"]); H, P = os.environ["TARGET"].rsplit(":", 1)
def pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except Exception:
        pass
    for s in (a, b):
        try:
            s.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
def serve(c):
    time.sleep(D)
    u = socket.create_connection((H, int(P)))
    threading.Thread(target=pump, args=(c, u), daemon=True).start()
    pump(u, c)
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", 6443)); s.listen(64)
print("proxy up", flush=True)
while True:
    c, _ = s.accept(); threading.Thread(target=serve, args=(c,), daemon=True).start()
"""


def ready_copies():
    items = json.loads(kc("get", "pods", "-l", "component=audit-collector", "-o", "json"))["items"]
    return [p["metadata"]["name"] for p in items if not p["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))]


def wait_ready_copies(n=2, timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        if len(ready_copies()) == n and len(copies()) == n:
            return True
        time.sleep(3)
    return False


def seconds_to_ready():
    """For every copy now running: seconds from its container's start to the Ready condition (one-second clocks)."""
    from datetime import datetime
    f = "%Y-%m-%dT%H:%M:%SZ"
    out = {}
    for p in json.loads(kc("get", "pods", "-l", "component=audit-collector", "-o", "json"))["items"]:
        if p["metadata"].get("deletionTimestamp"):
            continue
        st = (p["status"].get("containerStatuses") or [{}])[0].get("state", {}).get("running", {}).get("startedAt")
        rd = next((c["lastTransitionTime"] for c in p["status"].get("conditions", []) if c["type"] == "Ready" and c["status"] == "True"), None)
        if st and rd:
            out[p["metadata"]["name"]] = int((datetime.strptime(rd, f) - datetime.strptime(st, f)).total_seconds())
    return out


def phase_churn10(a, b):
    """One copy deleted ten times in a row under a steady stream: every row stored, none marked."""
    if CHART_REF != "work":
        result("churn10: NOT MEASURED (needs CHART_REF=work, the chart with auditCollector.waitForPods)")
        return
    done = {"n": 0}

    def event():
        for i in range(10):
            names = sorted(ready_copies())
            if not names:
                break
            kc("delete", "pod", names[i % len(names)], "--wait=false")
            time.sleep(3)
            if not wait_ready_copies():
                break
            done["n"] += 1
            time.sleep(5)

    r = stream("ten", a, 600, event=event, rate=10)
    result(f"churn10 one copy deleted ten times (graceful), 10/s for 600 s: {r}; deletions completed {done['n']}")
    check(done["n"] == 10, f"ten deletions each followed by two Ready copies ({done['n']} done)")
    check(r["difference"] == 0, f"ten deletions: sent {r['sent']}, http errors {r['http_errors']}, stored {r['stored']}, difference {r['difference']}")
    check(r["marked"] == 0, f"ten deletions: rows marked {MARK}: {r['marked']} of {r['rows']} (want 0)")
    ensure_copies_on(*worker_nodes())


def phase_slowapi(a, b):
    """The API server is slow for the audit copies only. Control without the wait, then the chart's default."""
    if CHART_REF != "work":
        result("slowapi: NOT MEASURED (needs CHART_REF=work, the chart with auditCollector.waitForPods)")
        return
    delay = 8
    kc("apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "apislow", "labels": {"app": "apislow"}},
        "spec": {"restartPolicy": "Always", "containers": [{"name": "p", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", PODLIST_PROXY],
                 "env": [{"name": "DELAY", "value": str(delay)}, {"name": "TARGET", "value": "kubernetes.default.svc:443"}]}]}}))
    kc("wait", "--for=condition=Ready", "pod/apislow", "--timeout=180s")
    ip = kc("get", "pod", "apislow", "-o", "jsonpath={.status.podIP}").strip()
    name = f"{REL}-audit"
    cm = json.loads(kc("get", "cm", name, "-o", "json"))
    original = json.dumps(cm)
    cfg = yaml.safe_load(cm["data"]["relay"])
    ka = cfg["processors"]["k8sattributes"]
    check(ka.get("wait_for_metadata") is True and bool(ka.get("wait_for_metadata_timeout")), f"the audit config has the wait ({ka.get('wait_for_metadata')}, {ka.get('wait_for_metadata_timeout')})")
    patch = {"spec": {"template": {"spec": {"hostAliases": [{"ip": ip, "hostnames": ["kubernetes.default.svc"]}],
             "containers": [{"name": "collector", "env": [{"name": "KUBERNETES_SERVICE_HOST", "value": "kubernetes.default.svc"}, {"name": "KUBERNETES_SERVICE_PORT", "value": "6443"}]}]}}}}
    kc("patch", "deploy", name, "--type=strategic", "-p", json.dumps(patch))
    kc("rollout", "status", f"deploy/{name}", "--timeout=300s")
    check(wait_ready_copies(), "both copies Ready through the slowed API server (with the wait)")
    ensure_copies_on(*worker_nodes())

    def restart():
        kc("rollout", "restart", f"deploy/{name}")

    # with the wait (default)
    r = stream("slowfix", a, 90, event=restart)
    wait_ready_copies()
    ready = seconds_to_ready()
    result(f"slowapi WITH the wait: API server held {delay} s per connection; 20/s for 90 s, both copies replaced: {r}; seconds from start to Ready per copy {ready}")
    check(r["marked"] == 0, f"with the wait: rows marked {MARK}: {r['marked']} of {r['rows']} (want 0)")
    check(r["difference"] == 0, f"with the wait: sent {r['sent']}, stored {r['stored']}, difference {r['difference']}, http errors {r['http_errors']} (want 0)")
    check(bool(ready) and max(ready.values()) >= delay - 1, f"with the wait: a new copy became Ready only after the API server's delay (seconds per copy {ready}, delay {delay})")
    # control: the same config with the wait removed
    del ka["wait_for_metadata"]
    ka.pop("wait_for_metadata_timeout", None)
    cm2 = json.loads(original)
    for k in ("resourceVersion", "uid", "creationTimestamp"):
        cm2["metadata"].pop(k, None)
    cm2["data"]["relay"] = yaml.safe_dump(cfg)
    kc("apply", "-f", "-", input=json.dumps(cm2))
    kc("rollout", "restart", f"deploy/{name}")
    kc("rollout", "status", f"deploy/{name}", "--timeout=300s")
    wait_ready_copies()
    r = stream("slowctl", a, 90, event=restart)
    wait_ready_copies()
    ready = seconds_to_ready()
    result(f"slowapi CONTROL without the wait: the same, 20/s for 90 s: {r}; seconds from start to Ready per copy {ready}")
    check(r["marked"] > 0, f"control: without the wait the rows are marked {MARK} ({r['marked']} of {r['rows']}); a control with none would prove nothing")
    check(r["difference"] == 0, f"control: sent {r['sent']}, stored {r['stored']}, difference {r['difference']} (reported)")
    # put everything back
    cm3 = json.loads(original)
    for k in ("resourceVersion", "uid", "creationTimestamp"):
        cm3["metadata"].pop(k, None)
    kc("apply", "-f", "-", input=json.dumps(cm3))
    kc("patch", "deploy", name, "--type=strategic", "-p", json.dumps({"spec": {"template": {"spec": {"hostAliases": None,
       "containers": [{"name": "collector", "env": [{"name": "KUBERNETES_SERVICE_HOST", "$patch": "delete"}, {"name": "KUBERNETES_SERVICE_PORT", "$patch": "delete"}]}]}}}}))
    kc("rollout", "status", f"deploy/{name}", "--timeout=300s")
    kc("delete", "pod", "apislow", "--wait=false", check=False)
    ensure_copies_on(*worker_nodes())


def make_tables(root):
    try:
        sys.path.insert(0, str(root / "tests"))
        import chart_schema  # noqa
    except ImportError:
        print("NOTE no tests/chart_schema.py in this checkout: the exporters of this chart create the tables themselves", flush=True)
        return
    rc, log = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "-i", "deploy/ch", "--"], root, "otel_writer")
    check(rc == 0, f"the schema Job's script made the tables ({log.strip()[-200:]})")


def phase_nock(root):
    """The Deployment and the agents without ClickHouse at all (chart 0.1.64 and later)."""
    pw = secrets.token_hex(12)  # ONE password: the running collectors keep what the Secret held when they started
    kc("apply", "-f", "-", input=secret_only(pw))
    install_chart(root)
    time.sleep(90)
    st = json.loads(kc("get", "pods", "-o", "json"))["items"]
    rep = {p["metadata"]["name"]: (p["status"].get("phase"), [c["ready"] for c in p["status"].get("containerStatuses", [])], [c["restartCount"] for c in p["status"].get("containerStatuses", [])])
           for p in st if p["metadata"]["name"].startswith(REL)}
    print(f"pods without ClickHouse after 90 s: {rep}", flush=True)
    check(rep and all(v[0] == "Running" and all(v[1]) and all(x == 0 for x in v[2]) for v in rep.values()),
          f"without ClickHouse, {len(rep)} collector pods are Running, Ready and have restarted 0 times")
    kc("create", "ns", "ns-send", ns="default", check=False)
    kc("run", "probe", "--image", PY, "--image-pull-policy=IfNotPresent", "--restart=Never", "--command", "--", "sleep", "100000", ns="ns-send")
    a, _ = worker_nodes()
    tag, ident = run_once_sender("outage", a, claim={}, svc_count=100)
    time.sleep(10)
    kc("apply", "-f", "-", input=infra(pw))
    kc("rollout", "status", "deploy/ch", "--timeout=180s")
    make_tables(root)
    end = time.time() + 420
    got = 0
    while time.time() < end:
        got = n_of(f"SELECT uniqExact(LogAttributes['seq']) FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}.central'")
        if got >= 100:
            break
        time.sleep(10)
    rows = n_of(f"SELECT count() FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}.central'")
    if got != 100:
        print(kc("logs", "-l", "app.kubernetes.io/instance=" + REL, "--all-containers", "--prefix", "--tail=15", check=False)[-6000:], flush=True)
    result(f"nock: 100 records sent through the Service while ClickHouse did not exist; stored distinct {got}, rows {rows}")
    check(got == 100 and rows == 100, f"exactly 100 records arrived, once each (distinct {got}, rows {rows})")


def install_chart(root):
    chart = WORK / "chart" / "charts" / "otel-collector-daemonset" if CHART_REF != "work" else root / "charts" / "otel-collector-daemonset"
    values = {"opentelemetry-collector": {"config": {}}}
    (WORK / "values.yaml").write_text(yaml.safe_dump(values))
    helm("install", REL, str(chart), "--set", "auditCollector.enabled=true", "-f", str(WORK / "values.yaml"))
    kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=300s", check=False)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    if CHART_REF != "work":
        (WORK / "chart").mkdir()
        subprocess.run(["tar", "-x", "-C", str(WORK / "chart")], input=subprocess.run(["git", "-C", str(root), "archive", CHART_REF, "charts/otel-collector-daemonset"],
                                                                                       capture_output=True, check=True).stdout, check=True)
        require_vendored(str(WORK / "chart" / "charts" / "otel-collector-daemonset"))
    else:
        require_vendored(str(root / "charts" / "otel-collector-daemonset"))
    print(f"cni={CNI} chart={CHART_REF} mode={MODE} phases={PHASES}", flush=True)
    if not PHASES:
        raise SystemExit("PHASES names no phase: nothing would be tested")
    for i in (IMG, CH, PY):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    try:
        create_cluster()
        install_cni()
        for n, i in enumerate((IMG, CH, PY)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        for n in (NS, "ns-send", "ns-b", "ns-c"):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", n)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=300s")
        a, b = worker_nodes()
        cni_evidence([a])
        if MODE == "nock":
            phase_nock(root)
        else:
            kc("apply", "-f", "-", input=infra(secrets.token_hex(12)))
            kc("rollout", "status", "deploy/ch", "--timeout=180s")
            make_tables(root)
            install_chart(root)
            kc("rollout", "status", f"deploy/{REL}-audit", "--timeout=240s")
            ds = json.loads(kc("get", "ds", f"{REL}-opentelemetry-collector-agent", "-o", "json"))["status"]
            check(ds["numberReady"] == ds["desiredNumberScheduled"] == 3, f"the node agents are up on every node ({ds['numberReady']} of {ds['desiredNumberScheduled']}, want 3)")
            c = ensure_copies_on(a, b)
            check(sorted(v[0] for v in c.values()) == sorted([a, b]), f"one copy on {a}, one on {b} ({ {p: v[0] for p, v in c.items()} })")
            kc("run", "probe", "--image", PY, "--image-pull-policy=IfNotPresent", "--restart=Never", "--command", "--", "sleep", "100000", ns="ns-send")
            kc("run", "victim", "--image", PY, "--image-pull-policy=IfNotPresent", "--restart=Never", "--overrides", json.dumps({"spec": {"nodeName": b}}),
               "--command", "--", "sleep", "100000", ns="ns-c")
            kc("apply", "-f", "-", input=echo_manifests(), ns="ns-send")
            kc("rollout", "status", "ds/idt-echo", "--timeout=180s", ns="ns-send")
            kc("wait", "--for=condition=Ready", "pod/victim", "--timeout=120s", ns="ns-c")
            kc("wait", "--for=condition=Ready", "pod/probe", "--timeout=120s", ns="ns-send")
            time.sleep(20)
            for ph in PHASES:
                print(f"--- phase {ph}", flush=True)
                {"identity": phase_identity, "controls": phase_controls, "churn": phase_churn, "kill": phase_kill, "churn-old": phase_churn_old, "kill-old": phase_kill_old, "grpc": phase_grpc, "grpc-conn": phase_grpc_conn, "grpc-gw": phase_grpc_gw, "kill9": phase_kill9, "churn10": phase_churn10, "slowapi": phase_slowapi}[ph](a, b)
    finally:
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print("=== RESULTS (exact counts)")
    for r in RESULTS:
        print(r)
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
