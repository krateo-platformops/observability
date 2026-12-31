#!/usr/bin/env python3
"""networkPolicy of otel-collector-daemonset (0.1.73), on a real cluster: which pods can open a connection to the node agent, by which way.

kind, one control plane and two workers; the node agent of this checkout, with a ClickHouse beside it. A pod in the collectors' own
namespace, one in a listed and one in another namespace, all on the first worker, open TCP connections to 4317 and 4318 and close them; nothing is sent. The ways:
  service     the node-local Service                       own pod / other pod     the address of the agent's pod on the same / the other worker
  own node    the node's address and the agent's hostPort   other node              the same on the other worker
Asserted:
  1. rule off: every sender gets through every way (so what is closed later is closed by the rule);
  2. rule on, one namespace listed: the own and the listed namespace get through by service, own pod, other pod and own node; the other namespace gets
     through no way at all; the collectors stay Ready without a restart, and an agent that starts under the rule becomes Ready;
  3. rule on, nothing listed: the namespace that was listed gets through no way, the own one as before;
  4. rule off again: as in 1.
The audit collector's own policy is held by tests/otlp-network-policy-render.py only.
Printed as MEASURED, not asserted: the admitted senders by `other node` (some network plugins replace the sender's address between nodes), and a pod on the node's own network.

CNI=kindnet (default, kind's own) or CNI=cilium with CILIUM_SETUP_DIR, a folder with a setup.sh that creates a kind cluster of that name with three nodes and Cilium.
Run: python3 tests/otlp-network-policy-kind.py [repo-root] [--keep]    Needs docker, kind, kubectl, helm. Own kubeconfig, never the caller's. Exit 0 = passed."""
import importlib.util
import json
import os
import pathlib
import secrets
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
check, sh, kc, helm = K.check, K.sh, K.kc, K.helm
NS, REL, CLUSTER, KC, WORK = K.NS, K.REL, K.CLUSTER, K.KC, K.WORK
CNI = os.environ.get("CNI", "kindnet")
AGENT = f"ds/{REL}-opentelemetry-collector-agent"
SENDERS = {"own": (NS, False), "listed": ("ns-listed", False), "other": ("ns-other", False), "other, node network": ("ns-other", True)}
SURE = ("service", "own pod", "other pod", "own node")  # the ways an admitted sender must get through
CONNECT = """
import json, socket, sys
def one(host, port):
    for _ in range(3):  # closed only when every try says so
        try:
            socket.create_connection((host, port), timeout=4).close()
            return "open"
        except Exception as e:
            last = type(e).__name__
    return last
print(json.dumps({w: [one(h, p) for p in (4317, 4318)] for w, h in json.loads(sys.argv[1]).items()}))
"""


def name(sender):
    return "from-" + sender.replace(", ", "-").replace(" ", "-")


def agents():
    pods = json.loads(kc("get", "pods", "-l", "component=agent-collector", "-o", "json"))["items"]
    return [p for p in pods if not p["metadata"].get("deletionTimestamp")]


def state():
    """name -> (Ready, restarts) of every collector pod"""
    return {p["metadata"]["name"]: (all(c["ready"] for c in p["status"].get("containerStatuses") or [{"ready": False}]), sum(c["restartCount"] for c in p["status"].get("containerStatuses") or [])) for p in agents()}


def install(chart, rule):
    f = WORK / "values.yaml"
    f.write_text(yaml.safe_dump({"networkPolicy": rule}))
    helm("upgrade", "--install", REL, str(chart), "-f", str(f))
    kc("rollout", "status", AGENT, "--timeout=300s")
    time.sleep(20)  # the network plugin takes a policy over after a moment


def measure(label, workers):
    on = {p["spec"]["nodeName"]: p["status"]["podIP"] for p in agents()}
    ways = {"service": f"{REL}-local.{NS}.svc.cluster.local", "own pod": on[workers[0][0]], "other pod": on[workers[1][0]], "own node": workers[0][1], "other node": workers[1][1]}
    got = {}
    for s, (ns, _) in SENDERS.items():
        got[s] = json.loads(kc("exec", name(s), "--", "python3", "-c", CONNECT, json.dumps(ways), ns=ns))
        print(f"MEASURED {CNI} | {label} | {s} | " + "; ".join(f"{w}: {'/'.join(dict.fromkeys(v))}" for w, v in got[s].items()), flush=True)
    return got


def judge(label, got, admitted):
    for s in ("own", "listed", "other"):
        if s in admitted:
            bad = {w: got[s][w] for w in SURE if got[s][w] != ["open", "open"]}
            check(not bad, f"{label}: {s} gets through by {', '.join(SURE)} {bad or ''}")
        else:
            bad = {w: v for w, v in got[s].items() if "open" in v}
            check(not bad, f"{label}: {s} gets through no way {bad or ''}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    chart = root / "charts/otel-collector-daemonset"
    require_vendored(str(chart))
    if CNI not in ("kindnet", "cilium"):
        raise SystemExit("CNI is kindnet or cilium")
    images = (K.IMG, K.CH, K.PY)
    for i in images:
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    try:
        if CNI == "cilium":
            sh("bash", str(pathlib.Path(os.environ["CILIUM_SETUP_DIR"], "setup.sh")), CLUSTER, env=dict(os.environ, KUBECONFIG=KC))
        else:
            (WORK / "kind.yaml").write_text(yaml.safe_dump({"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "nodes": [{"role": "control-plane"}, {"role": "worker"}, {"role": "worker"}]}))
            sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--config", str(WORK / "kind.yaml"), "--wait", "180s")
        for n, i in enumerate(images):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        ds = kc("get", "ds", "-o", "name", ns="kube-system")
        check(CNI in ds, f"the network plugin that runs is {CNI} ({ds.split()})")
        workers = sorted((n["metadata"]["name"], next(a["address"] for a in n["status"]["addresses"] if a["type"] == "InternalIP"))
                         for n in json.loads(kc("get", "nodes", "-o", "json"))["items"] if "node-role.kubernetes.io/control-plane" not in n["metadata"]["labels"])
        check(len(workers) == 2, f"two workers ({workers})")
        for n in (NS, "ns-listed", "ns-other"):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", n)
        kc("apply", "-f", "-", input=K.infra(secrets.token_hex(12)))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        rc, log = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc == 0, f"the schema Job's script made the collector tables ({log.strip()[-200:]})")
        for s, (ns, host) in SENDERS.items():
            kc("apply", "-f", "-", ns=ns, input=json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name(s), "namespace": ns}, "spec": {
                "nodeName": workers[0][0], "hostNetwork": host, "dnsPolicy": "ClusterFirstWithHostNet" if host else "ClusterFirst", "terminationGracePeriodSeconds": 1,
                "containers": [{"name": "s", "image": K.PY, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "100000"]}]}}))
            kc("wait", "--for=condition=Ready", f"pod/{name(s)}", "--timeout=180s", ns=ns)

        print("--- 1. rule off", flush=True)
        install(chart, {"enabled": False})
        check(not json.loads(kc("get", "networkpolicy", "-o", "json"))["items"], "1. there is no policy")
        first = measure("rule off", workers)
        check(all(v == ["open", "open"] for s in ("own", "listed", "other") for v in first[s].values()), "1. every sender gets through every way")

        print("--- 2. rule on, ns-listed in the list", flush=True)
        install(chart, {"enabled": True, "namespaces": ["ns-listed"]})
        before = state()
        judge("2. one listed", measure("one listed", workers), ("own", "listed"))
        time.sleep(90)  # longer than the probes need to notice
        after = state()
        check(before == after and all(r for r, _ in after.values()) and len(after) == len(before) >= 2, f"2. the collectors stay Ready without a restart ({after})")
        old = next(p["metadata"]["name"] for p in agents() if p["spec"]["nodeName"] == workers[0][0])
        kc("delete", "pod", old, "--timeout=120s")
        kc("rollout", "status", AGENT, "--timeout=240s")
        check(old not in state() and all(r for r, _ in state().values()), "2. an agent that starts under the rule becomes Ready")

        print("--- 3. rule on, nothing listed", flush=True)
        install(chart, {"enabled": True, "namespaces": []})
        judge("3. nothing listed", measure("nothing listed", workers), ("own",))

        print("--- 4. rule off again", flush=True)
        install(chart, {"enabled": False})
        last = measure("rule off again", workers)
        check(all(v == ["open", "open"] for s in ("own", "listed", "other") for v in last[s].values()), "4. every sender gets through every way again")
    finally:
        if K.FAILS:
            print(kc("get", "pods", "-A", "-o", "wide", check=False)[-3000:], flush=True)
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print(f"{len(K.FAILS)} failed")
    return 1 if K.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
