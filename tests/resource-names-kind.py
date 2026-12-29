#!/usr/bin/env python3
"""The resource names of the platform are set by the collector, on a real cluster (otel-collector-daemonset 0.1.72).

kind, one node: a ClickHouse, the node agent and the trace sampler of this checkout. Pods in namespace ns-a write a line to their console every two seconds and
push one ordinary log record (of a listed log source), one ordinary gauge and one span with an error to the agent's node-local Service. They differ in what they say about themselves:

  plain       ordinary labels: app, app.kubernetes.io/name, helm.sh/chart, example.com/team
  label       the same, and labels named telemetry.source, krateo.tenant, krateo.org, krateo.blueprint, k8s.namespace.name, k8s.pod.name, k8s.pod.uid, container.image.tag
  annotation  the same names as annotations resource.opentelemetry.io/<name>, and service.name and deployment.environment.name beside them
  both        telemetry.source and k8s.namespace.name as a label and as an annotation, with two values
  sender      ordinary labels; the pushed record, gauge and span carry telemetry.source themselves

Asserted for every pod, on the console lines (otel_logs), the pushed record (otel_logs), the gauge (otel_metrics_gauge) and the span (otel_traces): namespace ns-a,
the pod's own name and uid, the tag of its own image, no krateo.identity.unverified, no telemetry.source, krateo.tenant, krateo.org or krateo.blueprint; the ordinary labels are there; service.name and
deployment.environment.name of the annotation are there on the console lines.

CONTROL: the same pods against copies of the chart with ONE part taken out each: without the rule for labels and annotations (withResourceNames), and
without the deletion of telemetry.source on pushed telemetry. Each time exactly the names that part is for are stored. A copy, not an earlier revision: the
comparison stays valid when the change is in the base.

Run: python3 tests/resource-names-kind.py [repo-root] [--keep]   Needs docker, kind, kubectl, helm. Exit 0 = passed."""
import importlib.util
import json
import pathlib
import secrets
import shutil
import subprocess
import sys
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import chart_schema  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

_spec = importlib.util.spec_from_file_location("identity_kind", pathlib.Path(__file__).resolve().parent / "export-identity-kind.py")
K = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(K)  # its cluster helpers: kubectl, helm, ClickHouse, the images
check, sh, kc, helm, ch_rows = K.check, K.sh, K.kc, K.helm, K.ch_rows
NS, REL, CLUSTER, KC, WORK = K.NS, K.REL, K.CLUSTER, K.KC, K.WORK
DS = "otel-collector-daemonset"
SOURCE = {"serviceName": "names-source", "scopeName": "names.scope"}
PLAIN = {"app": "names", "app.kubernetes.io/name": "names-app", "helm.sh/chart": "names-1.0.0", "example.com/team": "blue"}
NAMES = {"telemetry.source": "k8s-events", "krateo.tenant": "tenant-b", "krateo.org": "org-b", "krateo.blueprint": "blueprint-b", "k8s.namespace.name": "ns-b", "k8s.pod.name": "another-pod",
         "k8s.pod.uid": "another-uid", "container.image.tag": "another-tag"}
OURS = ("telemetry.source", "krateo.tenant", "krateo.org", "krateo.blueprint")  # stored by no pod's word
TAG = K.PY.rsplit(":", 1)[1]
SIGNALS = ("record", "gauge", "span")
OTEL = "resource.opentelemetry.io/"
CASES = {
    "plain": ({}, {}, {}),
    "label": (NAMES, {}, {}),
    "annotation": ({}, {**{OTEL + k: v for k, v in NAMES.items()}, OTEL + "service.name": "names-annotated", OTEL + "deployment.environment.name": "test"}, {}),
    "both": ({"telemetry.source": "k8s-events", "k8s.namespace.name": "ns-b"}, {OTEL + "telemetry.source": "k8s-objects", OTEL + "k8s.namespace.name": "ns-c"}, {}),
    "sender": ({}, {}, {"telemetry.source": "k8s-events"}),
}
RULE = '{{- $base = include "otel-collector-daemonset.withResourceNames" (dict "config" $base) }}\n'
DELETION = '{{- $source := "delete_key(attributes, \\"telemetry.source\\")" }}\n'

POD = r"""
import json, os, threading, time, urllib.request
tag, url = os.environ["TAG"], os.environ["URL"]
def lines():
    while True:
        print("names-line " + tag, flush=True); time.sleep(2)
threading.Thread(target=lines, daemon=True).start()
time.sleep(20)  # the agent learns of a pod a moment after it starts
def kv(k, v): return {"key": k, "value": {"stringValue": v}}
res = [kv("service.name", "names-source")] + [kv(k, v) for k, v in json.loads(os.environ["RESOURCE"]).items()]
now = str(time.time_ns())
record = {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "body": {"stringValue": "names-pushed " + tag}, "attributes": [kv("t", tag)]}
logs = {"resourceLogs": [{"resource": {"attributes": res}, "scopeLogs": [{"scope": {"name": "names.scope"}, "logRecords": [record]}]}]}
gauge = {"resourceMetrics": [{"resource": {"attributes": res}, "scopeMetrics": [{"scope": {"name": "names"}, "metrics": [
    {"name": "names.test.gauge", "gauge": {"dataPoints": [{"timeUnixNano": now, "asDouble": 1.0, "attributes": [kv("t", tag)]}]}}]}]}]}
span = {"traceId": (tag.encode().hex() + "0" * 32)[:32], "spanId": "0123456789abcdef", "name": "names-span", "kind": 2, "startTimeUnixNano": str(time.time_ns() - 5_000_000),
        "endTimeUnixNano": now, "attributes": [kv("t", tag)], "status": {"code": 2, "message": "made up"}}
trace = {"resourceSpans": [{"resource": {"attributes": res}, "scopeSpans": [{"scope": {"name": "names"}, "spans": [span]}]}]}
for path, body in (("/v1/logs", logs), ("/v1/metrics", gauge), ("/v1/traces", trace)):
    for i in range(60):
        try:
            urllib.request.urlopen(urllib.request.Request(url + path, json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=5).read(); break
        except Exception: time.sleep(2)
    else: print("could not send " + path, flush=True)
time.sleep(100000)
"""


def pod(tag, case):
    labels, annotations, resource = CASES[case]
    env = {"TAG": tag, "URL": f"http://{REL}-local.{NS}.svc.cluster.local:4318", "RESOURCE": json.dumps(resource)}
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": tag, "namespace": "ns-a", "labels": {**PLAIN, **labels}, "annotations": annotations},
            "spec": {"terminationGracePeriodSeconds": 1, "containers": [{"name": "s", "image": K.PY, "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", POD],
                                                                         "env": [{"name": k, "value": v} for k, v in env.items()]}]}}


def rows(tag):
    """What is stored of one pod: signal -> [(service name, resource attributes)]. Console lines from before the agent knew the pod carry no label and are left out."""
    q = {"console": f"SELECT ServiceName AS s, ResourceAttributes AS r FROM default.otel_logs WHERE Body LIKE '%names-line {tag}%' AND ResourceAttributes['app'] = 'names' LIMIT 50",
         "record": f"SELECT ServiceName AS s, ResourceAttributes AS r FROM default.otel_logs WHERE LogAttributes['t'] = '{tag}'",
         "gauge": f"SELECT ServiceName AS s, ResourceAttributes AS r FROM default.otel_metrics_gauge WHERE MetricName = 'names.test.gauge' AND Attributes['t'] = '{tag}'",
         "span": f"SELECT ServiceName AS s, ResourceAttributes AS r FROM default.otel_traces WHERE SpanAttributes['t'] = '{tag}'"}
    return {k: [(x["s"], x["r"]) for x in ch_rows(v)] for k, v in q.items()}


def run(prefix, cases):
    """One pod per case, until each of its four signals is stored: case -> rows."""
    kc("apply", "-f", "-", ns="ns-a", input=json.dumps({"apiVersion": "v1", "kind": "List", "items": [pod(prefix + c, c) for c in cases]}))
    end, got = time.time() + 300, {}
    while time.time() < end:
        got = {c: rows(prefix + c) for c in cases}
        if all(all(s.values()) for s in got.values()):
            break
        time.sleep(10)
    missing = [(c, s) for c, x in got.items() for s, r in x.items() if not r]
    check(not missing, f"{prefix}*: the console lines, the record, the gauge and the span of every pod are stored (missing: {missing})")
    ids = {c: json.loads(kc("get", "pod", prefix + c, "-o", "json", ns="ns-a"))["metadata"]["uid"] for c in cases}
    kc("delete", "pod", "--all", "--wait=true", ns="ns-a")
    return got, ids


def install(chart, values):
    helm("upgrade", "--install", REL, str(chart), "-f", str(values))
    kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=240s")
    time.sleep(10)


def without(root, name, part):
    """A copy of the chart with one part of the template taken out."""
    dest = WORK / name
    shutil.copytree(root / "charts" / DS, dest)
    f = dest / "templates/_collector-config.tpl"
    text = f.read_text()
    assert text.count(part) == 1, f"{name}: the part to take out is there {text.count(part)} times"
    f.write_text(text.replace(part, "" if part == RULE else part.replace("telemetry.source", "names.nothing")))
    return dest


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    for c in (DS, "otel-collector-tailsampling"):
        require_vendored(str(root / "charts" / c))
    images = (K.IMG, K.CH, K.PY)
    for i in images:
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s")
        for n, i in enumerate(images):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        for n in (NS, "ns-a"):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", n)
        kc("apply", "-f", "-", input=K.infra(secrets.token_hex(12)))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        rc, log = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc == 0, f"the schema Job's script made the collector tables ({log.strip()[-200:]})")
        values = WORK / "agent.yaml"
        values.write_text(yaml.safe_dump({"opentelemetry-collector": {"config": {"extraOtlpLogSources": [SOURCE]}}}))

        helm("install", K.TS_REL, str(root / "charts/otel-collector-tailsampling"))
        kc("rollout", "status", f"deploy/{K.TS_REL}-opentelemetry-collector", "--timeout=240s")

        print("--- this checkout's agent", flush=True)
        install(root / "charts" / DS, values)
        got, ids = run("n-", CASES)
        for case, signals in got.items():
            for signal, stored in signals.items():
                where = f"{case} / {signal}"
                bad = [r for _, r in stored if r.get("k8s.namespace.name") != "ns-a" or r.get("k8s.pod.name") != "n-" + case or r.get("k8s.pod.uid") != ids[case] or K.MARK in r]
                check(stored and not bad, f"{where}: namespace ns-a, the pod's own name and uid, no marker ({len(stored)} rows){f' {bad[:1]}' if bad else ''}")
                bad = [r for _, r in stored if r.get("container.image.tag") != TAG]
                check(stored and not bad, f"{where}: the tag of the pod's own image{f' {bad[:1]}' if bad else ''}")
                bad = [r for _, r in stored if set(OURS) & set(r)]
                check(stored and not bad, f"{where}: none of {', '.join(OURS)}{f' {bad[:1]}' if bad else ''}")
                bad = [r for _, r in stored if any(r.get(k) != v for k, v in PLAIN.items())]
                check(stored and not bad, f"{where}: the ordinary labels are stored under their own keys{f' {bad[:1]}' if bad else ''}")
        a = got["annotation"]["console"]
        check(a and all(s == "names-annotated" and r.get("deployment.environment.name") == "test" for s, r in a), f"annotation / console: service.name and deployment.environment.name of the annotation are stored ({a[:1]})")
        p = got["plain"]["console"]
        check(p and all(s == "names-app" for s, _ in p), f"plain / console: the service name is the label app.kubernetes.io/name, as before ({p[:1]})")

        print("--- CONTROL: the chart without the rule for labels and annotations", flush=True)
        install(without(root, "no-rule", RULE), values)
        got, _ = run("r-", ("label", "annotation", "sender"))
        for case in ("label", "annotation"):
            c = got[case]["console"]
            check(c and all(all(r.get(k) == NAMES[k] for k in OURS) and r.get("k8s.namespace.name") == "ns-a" for _, r in c),
                  f"CONTROL {case} / console: the names of the pod are stored, the namespace comes from the file's path ({c[:1]})")
            for signal in SIGNALS:
                c = got[case][signal]
                check(c and all(r.get("k8s.namespace.name") == "ns-b" and all(r.get(k) == NAMES[k] for k in OURS) and K.MARK not in r for _, r in c), f"CONTROL {case} / {signal}: the names of the pod are stored ({c[:1]})")
        check(got["sender"]["record"] and all("telemetry.source" not in r for s in SIGNALS for _, r in got["sender"][s]), "CONTROL sender: the other part still deletes telemetry.source")

        print("--- CONTROL: the chart without the deletion of telemetry.source on pushed telemetry", flush=True)
        install(without(root, "no-deletion", DELETION), values)
        got, _ = run("d-", ("label", "sender"))
        for signal in SIGNALS:
            c = got["sender"][signal]
            check(c and all(r.get("telemetry.source") == "k8s-events" for _, r in c), f"CONTROL sender / {signal}: the sender's telemetry.source is stored ({c[:1]})")
            c = got["label"][signal]
            check(c and all("telemetry.source" not in r and r.get("k8s.namespace.name") == "ns-a" for _, r in c), f"CONTROL label / {signal}: the other part still holds ({c[:1]})")
    finally:
        if K.FAILS:
            print(kc("logs", f"ds/{REL}-opentelemetry-collector-agent", "--tail=30", check=False)[-3000:])
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print(f"{len(K.FAILS)} failed")
    return 1 if K.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
