#!/usr/bin/env python3
"""The identity of telemetry pushed to the node agent is the connection's, on a real cluster (otel-collector-daemonset 0.1.53).

kind, one node. Installed: a ClickHouse, the node agent (otel-collector-daemonset, this checkout, with exportCollector pointing at a
stand-in export collector that writes what it receives to files), and the trace tail sampler (otel-collector-tailsampling, same
export key), so spans reach ClickHouse and the stand-in the way they do in a platform. Pods in namespace ns-a push OTLP over the
agent's node-local Service: an audit record, a record of a listed log source, a metric and an error span (the sampler keeps it).
Each pod claims a different identity in its resource:

  forge       claims namespace ns-b
  ipuid       claims namespace ns-b, pod name, IP and uid of `victim`, a pod of ns-c
  honest-ns   claims its real namespace
  honest-full claims its real namespace, pod name, IP and uid
  silent      claims nothing
  host        hostNetwork (the agent cannot tell it from its node), claims namespace ns-b

Asserted, for ClickHouse (otel_logs, krateo_audit, otel_metrics_gauge, otel_traces) AND for the copy the stand-in received:
  a. forge and ipuid: namespace ns-a, the pod's own name and uid, no unverified marker, nothing of the victim's, no krateo.tmp.*;
  b. honest-ns, honest-full, silent: the same identity, and, against the pre-change revision's chart installed in the same cluster
     with the same senders, the same resource attribute keys (the one difference, declared: a k8s.pod.ip an honest sender claimed
     is not kept, since k8sattributes does not set it);
  CONTROL: the same forge and ipuid senders against the base revision's agent are stored with the forged claims;
  c. host (unresolvable): its claim is kept (ns-b), krateo.identity.unverified is "true", in ClickHouse and on the export copy;
  d. kubeletstats pod metrics and filelog lines of a pod in ns-a still carry namespace ns-a, its pod name, and no marker.

Run: python3 tests/export-identity-kind.py [repo-root] [--keep]     env BASE_SHA = the pre-change revision to compare with (default: the last one before the change)
Needs docker, kind, kubectl, helm, git. Own kubeconfig, never the caller's. Exit 0 = passed.
"""
import json
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
from vendored import require as require_vendored
import chart_schema
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

NS, REL, TS_REL = "krateo-system", "idt", "otel-collector-tailsampling"
CLUSTER = "idt-" + uuid.uuid4().hex[:6]
# The last revision of this repository whose node agent keeps a sender's claimed identity: the control installs its chart.
PRE_CHANGE_REVISION = "252c2bf1a50ad1e1aa70da2bab6fad42f80552e5"
IMG = "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0"
CH = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.3.7")
PY = "python:3.12-alpine"
MARK = "krateo.identity.unverified"
WORK = pathlib.Path(tempfile.mkdtemp(prefix="idt-kind-"))
KC = str(WORK / "kubeconfig")
FAILS = []
CASES = ["forge", "ipuid", "honest-ns", "honest-full", "silent", "host"]


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def sh(*a, check=True, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def helm(*a, **kw):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, *a, **kw)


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

SENDER = r"""
import json, os, sys, time, urllib.request
tag, url = os.environ["TAG"], os.environ["URL"]
# A pod that pushes in its first moments can beat the agent's pod informer: the connection then resolves to no pod and the
# data is, correctly, unverified. That race is not what these cases are about (the hostNetwork sender covers "unresolved"),
# so every sender first lets the agent learn of its pod. Seen once in CI as a sender whose four signals all came out marked.
time.sleep(float(os.environ.get("START_DELAY", "20")))
claim = json.loads(os.environ.get("CLAIM", "{}"))
if os.environ.get("OWN") == "1":
    claim = {"k8s.namespace.name": os.environ["POD_NS"], "k8s.pod.name": os.environ["POD_NAME"], "k8s.pod.uid": os.environ["POD_UID"], "k8s.pod.ip": os.environ["POD_IP"]}
res = [{"key": "service.name", "value": {"stringValue": "idt-test"}}] + [{"key": k, "value": {"stringValue": v}} for k, v in claim.items()]
def kv(k, v): return {"key": k, "value": {"stringValue": v}}
now = str(time.time_ns())
audit = {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "body": {"stringValue": "audit " + tag}, "eventName": "audit",
         "attributes": [kv("t", tag), kv("event.name", "audit"), kv("schema.version", "1")]}
source = {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "body": {"stringValue": "source " + tag}, "attributes": [kv("t", tag)]}
def logs(scope, svc, rec):
    r = [x for x in res if x["key"] != "service.name"] + [kv("service.name", svc)]
    return {"resourceLogs": [{"resource": {"attributes": r}, "scopeLogs": [{"scope": {"name": scope}, "logRecords": [rec]}]}]}
metric = {"resourceMetrics": [{"resource": {"attributes": res}, "scopeMetrics": [{"scope": {"name": "idt"}, "metrics": [
    {"name": "idt.test.gauge", "gauge": {"dataPoints": [{"timeUnixNano": now, "asDouble": 1.0, "attributes": [kv("t", tag)]}]}}]}]}]}
tid = (tag.encode().hex() + "0" * 32)[:32]
span = {"traceId": tid, "spanId": "0123456789abcdef", "name": "idt-" + tag, "kind": 2, "startTimeUnixNano": str(time.time_ns() - 5_000_000),
        "endTimeUnixNano": now, "attributes": [kv("t", tag)], "status": {"code": 2, "message": "boom"}}
trace = {"resourceSpans": [{"resource": {"attributes": res}, "scopeSpans": [{"scope": {"name": "idt"}, "spans": [span]}]}]}
for path, body in (("/v1/logs", logs("core/audit", "core-provider", audit)), ("/v1/logs", logs("krateo.llm.relay", "krateo-llm-relay", source)),
                   ("/v1/metrics", metric), ("/v1/traces", trace)):
    for i in range(60):
        try:
            urllib.request.urlopen(urllib.request.Request(url + path, json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=5).read()
            break
        except Exception as e:
            time.sleep(2)
    else:
        print("could not send", path, flush=True); sys.exit(1)
print("sent", tag, flush=True)
time.sleep(5)
"""


def pod_manifest(name, ns, claim_env, host=False, extra_env=()):
    env = [{"name": "TAG", "value": name}, {"name": "URL", "value": f"http://{REL}-local.{NS}.svc.cluster.local:4318"}] + list(extra_env)
    if claim_env == "own":
        env.append({"name": "OWN", "value": "1"})
    elif claim_env is not None:
        env.append({"name": "CLAIM", "value": json.dumps(claim_env)})
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns, "labels": {"app": "idt-sender", "idt/case": name}},
            "spec": {"restartPolicy": "Never", "hostNetwork": host, "dnsPolicy": "ClusterFirstWithHostNet" if host else "ClusterFirst",
                     "containers": [{"name": "s", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", SENDER], "env": env}]}}


def ch(q):
    return kc("exec", "deploy/ch", "--", "sh", "-c", 'clickhouse-client -u otel_writer --password="$CLICKHOUSE_PASSWORD" -q "$1" --format JSONEachRow', "x", q).strip()


def ch_rows(q):
    out = ch(q)
    return [json.loads(l) for l in out.splitlines() if l.strip()]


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
---
apiVersion: v1
kind: ConfigMap
metadata: {{name: export-standin}}
data:
  config.yaml: |
{chr(10).join('    ' + l for l in yaml.safe_dump(STAND_IN).splitlines())}
---
apiVersion: v1
kind: Service
metadata: {{name: krateo-otel-export}}
spec: {{selector: {{app: export}}, ports: [{{name: otlp, port: 4317}}, {{name: audit, port: 4319}}]}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: export}}
spec:
  selector: {{matchLabels: {{app: export}}}}
  template:
    metadata: {{labels: {{app: export}}}}
    spec:
      containers:
        - name: collector
          image: {IMG}
          imagePullPolicy: IfNotPresent
          args: ["--config=/cfg/config.yaml"]
          volumeMounts: [{{name: cfg, mountPath: /cfg}}, {{name: out, mountPath: /out}}]
        - name: reader
          image: {PY}
          imagePullPolicy: IfNotPresent
          command: ["sleep", "100000"]
          volumeMounts: [{{name: out, mountPath: /out}}]
      volumes:
        - {{name: cfg, configMap: {{name: export-standin}}}}
        - {{name: out, emptyDir: {{}}}}
"""


def export_rows():
    """(logs, metrics, spans) the stand-in received: [(resource attrs, record attrs or name)], port tag."""
    got = {"main": [], "audit": []}
    for port in got:
        txt = kc("exec", "deploy/export", "-c", "reader", "--", "sh", "-c", f"cat /out/{port}.jsonl 2>/dev/null || true")
        for line in txt.rpartition("\n")[0].splitlines():  # whole lines only: the stand-in may be writing the last one
            if not line.strip():
                continue
            doc = json.loads(line)

            def flat(attrs):
                return {a["key"]: next(iter(a["value"].values()), None) for a in attrs or []}
            for rl in doc.get("resourceLogs", []):
                res = flat(rl["resource"].get("attributes"))
                for sl in rl["scopeLogs"]:
                    for lr in sl["logRecords"]:
                        got[port].append(("log", res, flat(lr.get("attributes"))))
            for rm in doc.get("resourceMetrics", []):
                res = flat(rm["resource"].get("attributes"))
                for sm in rm["scopeMetrics"]:
                    for m in sm["metrics"]:
                        for dp in (m.get("gauge") or m.get("sum") or {}).get("dataPoints", []):
                            got[port].append(("metric", res, dict(flat(dp.get("attributes")), __name=m["name"])))
            for rs in doc.get("resourceSpans", []):
                res = flat(rs["resource"].get("attributes"))
                for ss in rs["scopeSpans"]:
                    for sp in ss["spans"]:
                        got[port].append(("span", res, dict(flat(sp.get("attributes")), __name=sp["name"])))
    return got


def stored(tag):
    """The ResourceAttributes ClickHouse holds for each signal of one sender."""
    q = {
        "audit": f"SELECT ResourceAttributes AS r FROM default.krateo_audit WHERE LogAttributes['t'] = '{tag}'",
        "source": f"SELECT ResourceAttributes AS r FROM default.otel_logs WHERE LogAttributes['t'] = '{tag}'",
        "metric": f"SELECT ResourceAttributes AS r FROM default.otel_metrics_gauge WHERE Attributes['t'] = '{tag}'",
        "span": f"SELECT ResourceAttributes AS r FROM default.otel_traces WHERE SpanAttributes['t'] = '{tag}'",
    }
    return {sig: [row["r"] for row in ch_rows(s)] for sig, s in q.items()}


def exported(got, tag):
    out = {"audit": [], "source": [], "metric": [], "span": []}
    for kind, res, a in got["audit"]:
        if a.get("t") == tag:
            out["audit"].append(res)
    for kind, res, a in got["main"]:
        if a.get("t") == tag and kind == "log":
            out["source"].append(res)
        elif a.get("t") == tag and kind == "metric":
            out["metric"].append(res)
        elif a.get("t") == tag and kind == "span":
            out["span"].append(res)
    return out


def wait_all(tags, timeout=300):
    """Every tag has all four signals in ClickHouse."""
    end = time.time() + timeout
    while time.time() < end:
        missing = [(t, s) for t in tags for s, rows in stored(t).items() if not rows]
        if not missing:
            return []
        time.sleep(10)
    return missing


def run_senders(tags_claims, victim=None):
    """Create the sender pods, wait for them to finish. tags_claims: {tag: (claim dict or None, hostNetwork)}."""
    for tag, (claim, host) in tags_claims.items():
        extra = [{"name": n, "valueFrom": {"fieldRef": {"fieldPath": f}}} for n, f in
                 (("POD_IP", "status.podIP"), ("POD_NS", "metadata.namespace"), ("POD_NAME", "metadata.name"), ("POD_UID", "metadata.uid"))]
        kc("apply", "-f", "-", ns="ns-a", input=json.dumps(pod_manifest(tag, "ns-a", claim, host, extra)))
    for tag in tags_claims:
        for _ in range(120):
            if kc("get", "pod", tag, "-o", "jsonpath={.status.phase}", ns="ns-a").strip() in ("Succeeded", "Failed"):
                break
            time.sleep(2)
        check(kc("get", "pod", tag, "-o", "jsonpath={.status.phase}", ns="ns-a").strip() == "Succeeded", f"sender {tag} finished (logs: {kc('logs', tag, ns='ns-a', check=False)[-80:].strip()})")


def pod_identity(tag):
    p = json.loads(kc("get", "pod", tag, "-o", "json", ns="ns-a"))
    return {"name": p["metadata"]["name"], "uid": p["metadata"]["uid"], "ip": p["status"].get("podIP", "")}


def keys(res):
    return sorted(k for k in res if not k.startswith(("service.instance", "host.")))


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    for c in ("otel-collector-daemonset", "otel-collector-tailsampling"):
        require_vendored(str(root / "charts" / c))
    # The comparison and the CONTROL need an agent WITHOUT this change, so the revision is fixed: the last commit before
    # pushed identity came from the connection (otel-collector-daemonset 0.1.53). The merge base with main was right only
    # on the pull request that introduced the change; on every later one main already has it, the "old" agent is the new
    # one, and the control (the forged claim must be stored) fails for the wrong reason.
    base_sha = os.environ.get("BASE_SHA") or PRE_CHANGE_REVISION
    base = WORK / "base"
    base.mkdir()
    subprocess.run(["tar", "-x", "-C", str(base)], input=subprocess.run(["git", "-C", str(root), "archive", base_sha, "charts/otel-collector-daemonset"],
                                                                         capture_output=True, check=True).stdout, check=True)
    for i in (IMG, CH, PY):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s", *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        for n, i in enumerate((IMG, CH, PY)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        for n in (NS, "ns-a", "ns-b", "ns-c"):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", n)
        kc("apply", "-f", "-", input=infra(secrets.token_hex(12)))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        # The collectors create no table (0.1.64): the chart's own schema Job makes them, as it does on a platform. otel_writer is this server's one user.
        rc_, log_ = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "-i", "deploy/ch", "--"], root, "otel_writer")
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:]})")
        kc("rollout", "status", "deploy/export", "--timeout=180s")
        export = {"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": f"krateo-otel-export.{NS}.svc:4317", "auditEndpoint": f"krateo-otel-export.{NS}.svc:4319"}}}}
        agent_values = {"opentelemetry-collector": {"config": {
            **export["opentelemetry-collector"]["config"],
            "extraOtlpLogSources": [{"serviceName": "krateo-llm-relay", "scopeName": "krateo.llm.relay"}]}}}
        (WORK / "agent.yaml").write_text(yaml.safe_dump(agent_values))
        (WORK / "ts.yaml").write_text(yaml.safe_dump({"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": f"krateo-otel-export.{NS}.svc:4317"}}}}))
        helm("install", TS_REL, str(root / "charts/otel-collector-tailsampling"), "-f", str(WORK / "ts.yaml"))
        helm("install", REL, str(root / "charts/otel-collector-daemonset"), "-f", str(WORK / "agent.yaml"))
        kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=240s")
        kc("rollout", "status", f"deploy/{TS_REL}-opentelemetry-collector", "--timeout=240s")
        # the victim: a pod of another namespace whose identity the claimants try to borrow
        kc("run", "victim", "--image", PY, "--image-pull-policy=IfNotPresent", "--restart=Never", "--command", "--", "sleep", "100000", ns="ns-c")
        # a pod that logs, for filelog and kubeletstats (case d)
        kc("run", "talker", "--image", PY, "--image-pull-policy=IfNotPresent", "--restart=Never", "--command", "--", "sh", "-c",
           "while true; do echo idt-talker-line; sleep 2; done", ns="ns-a")
        kc("wait", "--for=condition=Ready", "pod/victim", "--timeout=120s", ns="ns-c")
        kc("wait", "--for=condition=Ready", "pod/talker", "--timeout=120s", ns="ns-a")
        time.sleep(15)
        vic = json.loads(kc("get", "pod", "victim", "-o", "json", ns="ns-c"))
        v = {"k8s.namespace.name": "ns-b", "k8s.pod.name": "victim", "k8s.pod.ip": vic["status"]["podIP"], "k8s.pod.uid": vic["metadata"]["uid"]}

        # ---- first: this checkout
        print("--- senders against this checkout's agent", flush=True)
        run_senders({"forge": ({"k8s.namespace.name": "ns-b"}, False), "ipuid": (v, False),
                     "honest-ns": ({"k8s.namespace.name": "ns-a"}, False), "honest-full": ("own", False),
                     "silent": ({}, False), "host": ({"k8s.namespace.name": "ns-b"}, True)})
        missing = wait_all(CASES)
        check(not missing, f"every sender's four signals reached ClickHouse ({missing[:6]})")
        time.sleep(15)
        got = export_rows()
        ids = {t: pod_identity(t) for t in CASES}
        for t in ("forge", "ipuid", "honest-ns", "honest-full", "silent"):
            st, ex = stored(t), exported(got, t)
            for where, data in (("ClickHouse", st), ("export copy", ex)):
                for sig, rows in data.items():
                    ok = len(rows) >= 1 and all(r.get("k8s.namespace.name") == "ns-a" and r.get("k8s.pod.name") == t and r.get("k8s.pod.uid") == ids[t]["uid"]
                                                and MARK not in r and not any(k.startswith("krateo.tmp.") for k in r) for r in rows)
                    check(ok, f"{t} / {sig} / {where}: namespace ns-a, its own pod name and uid, no marker" + ("" if ok else f" ({rows[:1]})"))
            if t == "ipuid":
                every = [r for d in (st, ex) for rows in d.values() for r in rows]
                check(every and all("victim" not in json.dumps(r) and v["k8s.pod.uid"] not in json.dumps(r) and v["k8s.pod.ip"] not in json.dumps(r) for r in every),
                      "ipuid: nothing of the victim's name, uid or IP is in any stored or exported resource")
        # the claimed IP of a sender that resolved is dropped, never kept
        for t in ("forge", "ipuid"):
            check(all("k8s.pod.ip" not in r for rows in stored(t).values() for r in rows), f"{t}: a claimed k8s.pod.ip is not kept once the connection resolved")
        st, ex = stored("host"), exported(got, "host")
        for where, data in (("ClickHouse", st), ("export copy", ex)):
            for sig, rows in data.items():
                ok = len(rows) >= 1 and all(r.get("k8s.namespace.name") == "ns-b" and r.get(MARK) == "true" for r in rows)
                check(ok, f"host (unresolvable) / {sig} / {where}: its claim ns-b is kept and {MARK} is \"true\"" + ("" if ok else f" ({rows[:1]})"))
        # d. kubeletstats and filelog
        fl = ch_rows("SELECT ResourceAttributes AS r FROM default.otel_logs WHERE Body LIKE '%idt-talker-line%' LIMIT 20")
        check(fl and all(r["r"].get("k8s.namespace.name") == "ns-a" and r["r"].get("k8s.pod.name") == "talker" and MARK not in r["r"] for r in fl),
              f"filelog lines of a pod in ns-a: namespace ns-a, pod talker, no marker ({len(fl)} rows)")
        ks = []
        for _ in range(20):
            ks = ch_rows("SELECT ResourceAttributes AS r FROM default.otel_metrics_gauge WHERE MetricName LIKE 'k8s.pod.%' AND ResourceAttributes['k8s.pod.name'] = 'talker' LIMIT 20")
            if ks:
                break
            time.sleep(10)
        check(ks and all(r["r"].get("k8s.namespace.name") == "ns-a" and MARK not in r["r"] for r in ks), f"kubeletstats pod metrics of talker: namespace ns-a, no marker ({len(ks)} rows)")
        phase1 = {t: {sig: [keys(r) for r in rows] for sig, rows in stored(t).items()} for t in ("honest-ns", "honest-full", "silent")}

        # ---- then: the same senders against the base revision's agent
        print(f"--- the same honest senders against the base revision's agent ({base_sha[:10]})", flush=True)
        base_values = yaml.safe_load((WORK / "agent.yaml").read_text())
        base_values["opentelemetry-collector"]["config"].pop("exportCollector")
        (WORK / "agent-base.yaml").write_text(yaml.safe_dump(base_values))
        helm("upgrade", REL, str(base / "charts/otel-collector-daemonset"), "-f", str(WORK / "agent-base.yaml"))
        kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=240s")
        time.sleep(10)
        run_senders({"base-honest-ns": ({"k8s.namespace.name": "ns-a"}, False), "base-honest-full": ("own", False), "base-silent": ({}, False),
                     "base-forge": ({"k8s.namespace.name": "ns-b"}, False), "base-ipuid": (v, False)})
        missing = wait_all(["base-honest-ns", "base-honest-full", "base-silent", "base-forge", "base-ipuid"])
        check(not missing, f"the base revision's agent stored the honest senders' signals ({missing[:4]})")
        # CONTROL: the attack is real against the base revision, so the passes above mean something
        for t, want in (("base-forge", {"k8s.namespace.name": "ns-b"}), ("base-ipuid", {"k8s.namespace.name": "ns-b", "k8s.pod.name": "victim"})):
            rows = [r for rs in stored(t).values() for r in rs]
            ok = rows and all(all(r.get(k_) == v_ for k_, v_ in want.items()) for r in rows)
            check(ok, f"CONTROL {t}: the base revision's agent stores the forged claim {want} ({len(rows)} rows)")
        for new, old, declared in (("honest-ns", "base-honest-ns", []), ("silent", "base-silent", []), ("honest-full", "base-honest-full", ["k8s.pod.ip"])):
            b = {sig: [keys(r) for r in rows] for sig, rows in stored(old).items()}
            same = all(phase1[new][sig] and b[sig] and phase1[new][sig][0] == [k for k in b[sig][0] if k not in declared] for sig in b)
            check(same, f"{new}: the resource attribute keys ClickHouse holds equal the base revision's" + (f" less {declared} (declared: k8sattributes does not set it, so a claim of it is not kept)" if declared else "")
                  + ("" if same else f"; new {phase1[new]} base {b}"))
    finally:
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
