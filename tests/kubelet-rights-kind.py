#!/usr/bin/env python3
"""The node agent gets every kubelet metric with nodes/stats and nodes/pods, on a real cluster (otel-collector-daemonset 0.1.78).

kind, one node: a ClickHouse, a pod with a claim, requests and limits, one without, and the node agent of this checkout, installed three times one after the other. The installs differ in
clusterRole.rules alone. Each has a release name of its own, so a ServiceAccount of its own: the kubelet keeps an answer about a user for minutes, and no install can
live on the answer another one got.

  earlier   the rule up to 0.1.77, set by value: nodes/proxy and pods
  neither   pods alone: neither nodes/proxy nor nodes/pods (nodes/stats stays, the upstream preset adds it)
  chart     the chart's own list: nodes/pods and pods

Kubernetes 1.33 or later (the kubelet knows nodes/pods):
  1. `kubectl auth can-i get nodes --subresource=proxy` for the agent's ServiceAccount: yes with `earlier`, no with the other two; nodes/pods: yes with `chart` alone.
     (`can-i get nodes/proxy` would ask for a node NAMED proxy.)
  2. With `chart` everything `earlier` stored is stored: the same metric names, resource attributes with their values, and point attributes, for the same pods (uid and restarts
     are compared before and after) and the node. The agent's own pod is left out, it is another one each time.
  3. The metrics that need /pods are there by name: the request and limit utilization of CPU and memory, for the pod and for each of its two containers, and the
     claim's capacity, available and used_percent with k8s.volume.type and k8s.persistentvolumeclaim.name.
  4. The agent's log has no 401 or 403 of the kubelet and no failed call to it.
  CONTROL `neither`: no metric of the kubelet is stored while hostmetrics goes on, and the log names the refused call to /pods.
Kubernetes before 1.33 (the kubelet does not know nodes/pods), only `chart` and `earlier`: with the chart's list it is as with `neither`; the earlier rule, set by value, brings every metric.

Counted from the second reading after the agent is ready, over four readings: the average CPU needs two readings, and the first can come before the list of pods.

Run: python3 tests/kubelet-rights-kind.py [repo-root] [--keep]     env KIND_NODE_IMAGE (default: Kubernetes 1.36.4, which needs kind 0.32 or later)
Needs docker, kind, kubectl, helm. Own kubeconfig, never the caller's. Exit 0 = passed.
"""
import importlib.util
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import chart_schema  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

_spec = importlib.util.spec_from_file_location("child_kind", pathlib.Path(__file__).resolve().parent / "collector-child-pss-kind.py")
K = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(K)  # its helpers: kubectl, helm, the ClickHouse, the images
check, sh, kc, helm = K.check, K.sh, K.kc, K.helm
NS, CLUSTER, KC, WORK = K.NS, K.CLUSTER, K.KC, K.WORK
NODE_IMAGE = os.environ.get("KIND_NODE_IMAGE") or "kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed"
CHART = "charts/otel-collector-daemonset"
VERBS = ["get", "list", "watch"]
RULES = {"earlier": [{"apiGroups": [""], "resources": ["nodes/proxy", "pods"], "verbs": VERBS}],
         "neither": [{"apiGroups": [""], "resources": ["pods"], "verbs": VERBS}],
         "chart": None}
PREFIX, WL = "rights-", "figures"
READINGS, LIMIT = 4, 600      # readings that are counted, and how long to wait for them
SCOPE = "(ScopeName LIKE '%kubeletstatsreceiver%' OR MetricName LIKE 'k8s.volume.%')"
TABLES = ("otel_metrics_gauge", "otel_metrics_sum")
UTILIZATION = [f"{r}_{w}_utilization" for r in ("cpu", "memory") for w in ("limit", "request")]
VOLUME = ("k8s.volume.capacity", "k8s.volume.available", "k8s.volume.used_percent")
# A line about the kubelet: the receiver's name, its port, or the two texts of its failed calls.
KUBELET = re.compile(r"kubeletstats|:10250|(?:/pods|/stats/summary) endpoint failed|kubelet request")
REFUSED = re.compile(r"\b40[13]\b|forbidden|unauthorized", re.I)
FAILED = re.compile(r"endpoint failed|error scraping", re.I)
BUSY = "i=0; while :; do i=$((i+1)); [ $((i % 20000)) = 0 ] && sleep 0.2; done"


def workload():
    """A claim on a `local` volume (the kubelet reports such a volume's size, and not a hostPath's), on the cluster's one node."""
    res = {"requests": {"cpu": "20m", "memory": "32Mi"}, "limits": {"cpu": "200m", "memory": "128Mi"}}

    def box(name, **more):
        return {"name": name, "image": K.CH, "imagePullPolicy": "IfNotPresent", "command": ["sh", "-c", BUSY], **more}
    return [
        {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": "figures-data"},
         "spec": {"capacity": {"storage": "1Gi"}, "accessModes": ["ReadWriteOnce"], "storageClassName": "figures", "persistentVolumeReclaimPolicy": "Retain", "local": {"path": "/var/figures-data"},
                  "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "Exists"}]}]}}}},
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": "data", "namespace": WL},
         "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "figures", "volumeName": "figures-data", "resources": {"requests": {"storage": "1Gi"}}}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "claimed", "namespace": WL, "labels": {"app": "claimed"}},
         "spec": {"terminationGracePeriodSeconds": 1, "containers": [box("app", resources=res, volumeMounts=[{"name": "data", "mountPath": "/data"}, {"name": "scratch", "mountPath": "/scratch"}]),
                                                                     box("side", resources=res)],
                  "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "data"}}, {"name": "scratch", "emptyDir": {}}]}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "plain", "namespace": WL, "labels": {"app": "plain"}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [box("app")]}},
    ]


def rows(q):
    return [json.loads(x) for x in K.ch(q + " FORMAT JSONEachRow").splitlines() if x.strip()]


def pods():
    """{namespace/name: (uid, restarts of each container)}, the agent's pod left out."""
    out = {}
    for p in json.loads(kc("get", "pods", "-A", "-o", "json"))["items"]:
        if not p["metadata"]["name"].startswith(PREFIX):
            out[f"{p['metadata']['namespace']}/{p['metadata']['name']}"] = (p["metadata"]["uid"], sorted((c["name"], c["restartCount"]) for c in p["status"].get("containerStatuses") or []))
    return out


def can_i(account, subresource):
    """kubectl ends with 1 for a no; anything but a plain yes or no stops the test."""
    out = kc("auth", "can-i", "get", "nodes", f"--subresource={subresource}", f"--as=system:serviceaccount:{NS}:{account}", check=False).strip().splitlines()
    if not out or out[-1] not in ("yes", "no"):
        raise SystemExit(f"FAIL can-i get nodes/{subresource} gave no answer: {out}")
    return out[-1]


def readings(where, since):
    return int(rows(f"SELECT uniqExact(TimeUnix) AS n FROM default.otel_metrics_gauge WHERE {where} AND TimeUnix >= fromUnixTimestamp({since})")[0]["n"])


def stored(since):
    """{(metric, resource attributes, point attributes)} of the kubelet's metrics since then, as sorted JSON; the agent's own pod left out."""
    union = " UNION ALL ".join(f"SELECT MetricName, ResourceAttributes, Attributes FROM default.{t} WHERE {SCOPE} AND TimeUnix >= fromUnixTimestamp({since})" for t in TABLES)
    got = set()
    for r in rows(f"SELECT DISTINCT MetricName AS m, toJSONString(ResourceAttributes) AS r, toJSONString(Attributes) AS a FROM ({union})"):
        res = json.loads(r["r"])
        if not res.get("k8s.pod.name", "").startswith(PREFIX):
            got.add((r["m"], json.dumps(res, sort_keys=True), json.dumps(json.loads(r["a"]), sort_keys=True)))
    return got


def run(root, case):
    """Install the agent with the rules of `case`, wait for the readings, and take it away again."""
    rel = PREFIX + case
    print(f"--- {case}: {'the list of the chart' if RULES[case] is None else json.dumps(RULES[case])}", flush=True)
    helm("install", rel, str(root / CHART), *([] if RULES[case] is None else ["--set-json", f"opentelemetry-collector.clusterRole.rules={json.dumps(RULES[case])}"]))
    ds = f"{rel}-opentelemetry-collector-agent"
    kc("rollout", "status", f"ds/{ds}", "--timeout=300s")
    account = json.loads(kc("get", "ds", ds, "-o", "json"))["spec"]["template"]["spec"]["serviceAccountName"]
    rights = {s: can_i(account, s) for s in ("proxy", "pods", "stats")}
    since = int(time.time()) + 65        # past the first reading
    end = time.time() + LIMIT
    host = 0
    # hostmetrics is the clock: it reads every 60 seconds too, and needs no right on the kubelet
    while host < READINGS and time.time() < end:
        time.sleep(10)
        host = readings("MetricName = 'system.cpu.load_average.1m'", since)
    time.sleep(20)                       # what was read last is stored
    got = {"rights": rights, "host": host, "node": readings("MetricName = 'k8s.node.memory.usage'", since), "rows": stored(since),
           "log": kc("logs", f"ds/{ds}", "--tail=-1").splitlines()}
    got["refused"] = [x for x in got["log"] if KUBELET.search(x) and REFUSED.search(x)]
    got["failed"] = [x for x in got["log"] if KUBELET.search(x) and FAILED.search(x)]
    check(host >= READINGS, f"{case}: hostmetrics was read {host} times")
    print(f"MEASURED {case}: {len(got['rows'])} kubelet series, {len({r[0] for r in got['rows']})} metric names, {got['node']} readings of the node; rights {rights}", flush=True)
    helm("uninstall", rel, "--wait", "--timeout", "180s")
    for _ in range(60):
        if not kc("get", "pods", "-l", f"app.kubernetes.io/instance={rel}", "-o", "name").strip():
            break
        time.sleep(2)
    else:
        raise SystemExit(f"FAIL {case}: the agent's pod did not go")
    return got


def full(case, got):
    """Everything that is read from the kubelet is there, by name."""
    have = [(m, json.loads(r)) for m, r, _ in got["rows"]]
    mine = [(m, r) for m, r in have if r.get("k8s.namespace.name") == WL and r.get("k8s.pod.name") == "claimed"]
    want = [(f"k8s.pod.{u}", None) for u in UTILIZATION] + [(f"k8s.container.{u}", c) for u in UTILIZATION for c in ("app", "side")]
    missing = [(m, c) for m, c in want if not any(n == m and r.get("k8s.container.name") == c for n, r in mine)]
    check(not missing, f"{case}: the utilization of requests and limits, CPU and memory, for the pod and its two containers ({len(want)} metrics) {missing or ''}")
    missing = [m for m in VOLUME if not any(n == m and r.get("k8s.volume.type") == "persistentVolumeClaim" and r.get("k8s.persistentvolumeclaim.name") == "data" for n, r in mine)]
    check(not missing, f"{case}: the claim's {', '.join(VOLUME)} with its type and its name {missing or ''}")
    check(any(m.startswith("k8s.node.") for m, _ in have) and got["node"] >= READINGS - 1, f"{case}: the node's metrics, {got['node']} readings")
    plain = {m for m, r in have if r.get("k8s.pod.name") == "plain"}
    check("k8s.pod.memory.usage" in plain and not any(m.endswith("_utilization") for m in plain), f"{case}: a pod without requests and limits has its usage and no utilization")
    bad = got["refused"] + got["failed"]
    check(not bad and len(got["log"]) > 0, f"{case}: no refused and no failed call to the kubelet in {len(got['log'])} lines of the log {[x[:300] for x in bad[:2]] or ''}")


def nothing(case, got):
    check(not got["rows"] and got["node"] == 0, f"{case}: no metric of the kubelet is stored ({len(got['rows'])} series), while hostmetrics goes on")
    named = [x for x in got["refused"] if "/pods" in x]
    check(bool(named), f"{case}: the log names the refused call to /pods: {[x[:300] for x in named[:1] or got['failed'][:1]]}")


def rights(case, got, **want):
    check(got["rights"] == want, f"{case}: get on nodes/proxy {got['rights']['proxy']}, nodes/pods {got['rights']['pods']}, nodes/stats {got['rights']['stats']} (expected {want})")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    require_vendored(str(root / CHART))
    for i in (K.IMG, K.CH):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            docker_guard.pull_image(i)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "180s", "--image", NODE_IMAGE)
        for n, i in enumerate((K.IMG, K.CH)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("docker", "exec", f"{CLUSTER}-control-plane", "mkdir", "-p", "/var/figures-data")
        version = json.loads(kc("get", "nodes", "-o", "json"))["items"][0]["status"]["nodeInfo"]["kubeletVersion"]
        knows = tuple(int(x) for x in re.match(r"v(\d+)\.(\d+)", version).groups()) >= (1, 33)
        print(f"MEASURED kubelet {version}: nodes/pods is {'known' if knows else 'not known'}", flush=True)
        for ns in (NS, WL):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", ns)
        kc("apply", "-f", "-", input=K.manifests(secrets.token_hex(12)))
        kc("rollout", "status", "deploy/ch", "--timeout=300s")
        rc, log = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc == 0, f"the schema Job's script made the collector tables ({log.strip()[-200:]})")
        for obj in workload():
            kc("apply", "-f", "-", ns=WL, input=json.dumps(obj))
        kc("wait", "--for=condition=Ready", "pod/claimed", "pod/plain", "--timeout=180s", ns=WL)
        for ns in ("kube-system", "local-path-storage", NS):      # one by one: `wait -A` refuses the namespace that kc names
            kc("wait", "--for=condition=Ready", "pod", "--all", "--timeout=180s", ns=ns)

        before = pods()
        got = {c: run(root, c) for c in (("earlier", "neither", "chart") if knows else ("chart", "earlier"))}
        after = pods()
        check(before == after and len(before) >= 8, f"the same {len(before)} pods, none restarted, from the first install to the last {sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)) or ''}")

        rights("earlier", got["earlier"], proxy="yes", pods="no", stats="yes")
        rights("chart", got["chart"], proxy="no", pods="yes", stats="yes")
        full("earlier", got["earlier"])
        if knows:
            rights("neither", got["neither"], proxy="no", pods="no", stats="yes")
            nothing("neither", got["neither"])
            full("chart", got["chart"])
            old, new = got["earlier"]["rows"], got["chart"]["rows"]
            absent, added = sorted(old - new), sorted(new - old)
            check(len(old) >= 100 and not absent, f"all {len(old)} series of the earlier rule are there with the chart's: names, resource attributes, point attributes ({len(absent)} missing) {absent[:3] or ''}")
            print(f"MEASURED series only with the chart's list: {len(added)} {added[:3] or ''}")
        else:
            nothing("chart", got["chart"])
    finally:
        if "--keep" not in sys.argv:
            subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER], capture_output=True)
    print(f"\n{len(K.FAILS)} check(s) failed" if K.FAILS else "\nall checks passed")
    return 1 if K.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
