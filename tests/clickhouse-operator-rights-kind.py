#!/usr/bin/env python3
"""The ClickHouse operator works with its rights in the namespaces it watches, on a real cluster (clickhouse-operator 0.1.8).

kind, one node per part. A ClickHouseCluster with a KeeperCluster, one replica each, with the names and images of the platform's own; the release is in krateo-system with the
chart's default values.

  fresh    1. the chart installed on an empty cluster: Keeper and ClickHouse become Ready.
           2. `kubectl auth can-i` for the operator's ServiceAccount, kind by kind: yes in its namespace, no in another one and no for all namespaces.
           3. a KeeperCluster in a namespace that is not in the list is left alone.
           4. CONTROL: a second release, in a namespace of its own, with the Role and without the list of namespaces (only possible with the chart's own template taken out):
              its log has refused calls. So the search in point 6 finds them when they are there.
           5. the operator's pod is deleted: the new one takes the lease, and a changed setting of ClickHouse is carried out.
           6. the log of the operator has no refused call, over at least four minutes and everything above.
           7. the second namespace added to the list: its KeeperCluster becomes Ready, and the rights are there; taken out again, the rights are gone and its pod stays.
  update   1. the published 0.1.7 with a ClickHouse that holds rows.
           2. the chart of this checkout over it, default values: the ClickHouse and Keeper pods are the same (uid, restarts, start time), so are the StatefulSets and the
              claims, and the rows; the cluster holds exactly the roles and bindings the chart renders; the rights and the log as above.
           3. the operator carries out a setting that needs no restart (the pods stay) and one that does (the ClickHouse pod is replaced, the rows stay).
           4. back to 0.1.7: 2 and 3 again.

Run: python3 tests/clickhouse-operator-rights-kind.py [repo-root] --part fresh|update [--keep]
     env KIND_NODE_IMAGE (default: Kubernetes 1.36.4, which needs kind 0.32 or later)
Needs docker, kind, kubectl, helm. Own kubeconfig, never the caller's. Exit 0 = passed.
"""
import argparse
import calendar
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402  (every docker call has a time limit and says where it stopped)
from vendored import require as require_vendored  # noqa: E402

NODE_IMAGE = os.environ.get("KIND_NODE_IMAGE") or "kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed"
CHART = "charts/clickhouse-operator"
PUBLISHED, EARLIER = "oci://ghcr.io/krateo-platformops/charts/clickhouse-operator", "0.1.7"
NS, SECOND, OTHER, HALF = "krateo-system", "second-databases", "something-else", "half-set"
REL = "clickhouse-operator"
CH, KP = "krateo-clickstack-clickhouse", "krateo-clickstack-keeper"
CH_POD, KP_POD = f"{CH}-clickhouse-0-0-0", f"{KP}-keeper-0-0"
TAG = "26.10.3.7"
IMAGES = ("ghcr.io/clickhouse/clickhouse-operator:v0.0.7", f"clickhouse/clickhouse-server:{TAG}", f"clickhouse/clickhouse-keeper:{TAG}")
LEASE = "d4ceba06.clickhouse.com"      # the operator's leader election, cmd/main.go
# A refused call, in the words of the API server and of client-go, and the cache's own word for a namespace it does not hold.
REFUSED = re.compile(r"forbidden|unauthorized|unknown namespace|failed to (?:list|watch)", re.I)
KINDS = ("secrets", "pods", "configmaps", "services", "persistentvolumeclaims", "statefulsets.apps", "jobs.batch", "poddisruptionbudgets.policy",
         "clickhouseclusters.clickhouse.com", "keeperclusters.clickhouse.com")
VERBS = ("get", "list", "watch", "create", "delete")
QUIET = 240
CLUSTER = "chop-" + uuid.uuid4().hex[:6]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="chop-kind-"))
KC = str(WORK / "kubeconfig")
FAILS = []
BEGIN = time.time()


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILS.append(what)
    return ok


def step(what):
    print(f"--- [{int(time.time() - BEGIN):4d} s] {what}", flush=True)


def sh(*a, must=True, **kw):
    r = subprocess.run(list(a), capture_output=True, text=True, cwd=str(WORK), **kw)
    if must and r.returncode:
        raise SystemExit(f"FAIL {' '.join(a[:12])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-1500:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def get(*a, ns=NS):
    """The object, or None when it is not there."""
    out = kc("get", *a, "--ignore-not-found", "-o", "json", ns=ns)
    return json.loads(out) if out.strip() else None


def helm(*a, ns=NS):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", ns, *a)


def wait(what, fn, limit=600, every=5):
    """The first true answer of fn. An error of a single call (a pod that is being replaced) is asked again; the last one is shown when time is up."""
    t, last = time.time(), ""
    while time.time() - t < limit:
        try:
            got = fn()
            if got:
                print(f"MEASURED {what}: {int(time.time() - t)} s", flush=True)
                return got
        except SystemExit as e:
            last = str(e)
        time.sleep(every)
    for ns in (NS, SECOND):
        print(kc("get", "pods,sts,keepercluster,clickhousecluster", "-o", "wide", ns=ns, must=False))
    print("\n".join(operator_log()[-25:]))
    raise SystemExit(f"FAIL not within {limit} s: {what} {last[-400:]}")


def condition(kind, name, type_, ns=NS):
    o = get(kind, name, ns=ns) or {}
    return any(c["type"] == type_ and c["status"] == "True" and c.get("observedGeneration", 0) >= o["metadata"]["generation"] for c in (o.get("status") or {}).get("conditions") or [])


def keeper(name):
    return {"apiVersion": "clickhouse.com/v1alpha1", "kind": "KeeperCluster", "metadata": {"name": name},
            "spec": {"replicas": 1, "containerTemplate": {"image": {"repository": "docker.io/clickhouse/clickhouse-keeper", "tag": TAG},
                                                          "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "1", "memory": "512Mi"}}},
                     "dataVolumeClaimSpec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}}}


def clickhouse():
    return {"apiVersion": "clickhouse.com/v1alpha1", "kind": "ClickHouseCluster", "metadata": {"name": CH},
            "spec": {"replicas": 1, "keeperClusterRef": {"name": KP},
                     "containerTemplate": {"image": {"repository": "clickhouse/clickhouse-server", "tag": TAG},
                                           "resources": {"requests": {"cpu": "250m", "memory": "1Gi"}, "limits": {"cpu": "2", "memory": "3Gi"}}},
                     "dataVolumeClaimSpec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "2Gi"}}},
                     "settings": {"extraConfig": {"max_concurrent_queries": 80}, "extraUsersConfig": {"profiles": {"made_up": {"max_threads": 1}}}}}}


def query(q):
    return kc("exec", CH_POD, "-c", "clickhouse-server", "--", "clickhouse-client", "--format", "TSV", "--query", q).strip()


def rows():
    return query("SELECT count(), sum(cityHash64(n, t)) FROM default.made_up_rows")


def operator_pod(ns=NS):
    """The one running pod of the operator, or None while there is another one."""
    p = json.loads(kc("get", "pods", "-l", "control-plane=controller-manager", "-o", "json", ns=ns))["items"]
    return p[0] if len(p) == 1 and not p[0]["metadata"].get("deletionTimestamp") and any(c.get("ready") for c in p[0]["status"].get("containerStatuses") or []) else None


def operator_log(ns=NS):
    p = json.loads(kc("get", "pods", "-l", "control-plane=controller-manager", "-o", "json", ns=ns, must=False) or '{"items": []}')["items"]
    return [x for q in p for x in kc("logs", q["metadata"]["name"], "--tail=-1", ns=ns, must=False).splitlines()]


def refused(lines):
    return [x[:300] for x in lines if REFUSED.search(x)]


def log_is_clean(what):
    """The log of the operator's pod since it started, once it is at least QUIET seconds old."""
    pod = wait("one operator pod", operator_pod, 180)
    begin = pod["status"]["containerStatuses"][0]["state"]["running"]["startedAt"]
    age = time.time() - calendar.timegm(time.strptime(begin, "%Y-%m-%dT%H:%M:%SZ"))
    time.sleep(max(0, QUIET - age))
    now = operator_pod()
    lines = operator_log()
    bad = refused(lines)
    check(not bad and len(lines) >= 10, f"{what}: no refused call in {len(lines)} lines of the operator's log over {int(max(age, QUIET))} s {bad[:3] or ''}")
    check(bool(now) and now["metadata"]["uid"] == pod["metadata"]["uid"] and now["status"]["containerStatuses"][0]["restartCount"] == 0, f"{what}: the operator's pod did not restart")


def leads():
    """The operator's pod when it holds the lease."""
    pod, lease = operator_pod(), get("lease", LEASE)
    return pod if pod and lease and (lease["spec"].get("holderIdentity") or "").startswith(pod["metadata"]["name"] + "_") else None


def can_i(verb, kind, *where):
    """kubectl ends with 1 for a no; anything but a plain yes or no stops the test."""
    who = f"system:serviceaccount:{NS}:{REL}-controller-manager"
    out = sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "auth", "can-i", verb, kind, f"--as={who}", *where, must=False).strip().splitlines()
    if not out or out[-1].split()[0] not in ("yes", "no"):
        raise SystemExit(f"FAIL can-i {verb} {kind} {where} gave no answer: {out}")
    return out[-1].split()[0] == "yes"


def rights(what, yes, no):
    """Every verb on every kind: held in the namespaces of `yes`, in none of `no`, and not for all namespaces."""
    wanted = len(KINDS) * len(VERBS)
    for ns in yes:
        missing = [f"{v} {k}" for k in KINDS for v in VERBS if not can_i(v, k, "-n", ns)]
        check(not missing, f"{what}: can-i yes in {ns}, {wanted} questions {missing or ''}")
    for ns in no:
        held = [f"{v} {k}" for k in KINDS for v in VERBS if can_i(v, k, "-n", ns)]
        check(not held, f"{what}: can-i no in {ns}, {wanted} questions {held or ''}")
    held = [f"{v} {k}" for k in KINDS for v in VERBS if can_i(v, k, "-A")]
    check(not held, f"{what}: can-i no for all namespaces, {wanted} questions {held or ''}")


def roles_in_cluster():
    got = json.loads(kc("get", "clusterroles,clusterrolebindings", "-o", "json"))["items"] + json.loads(kc("get", "roles,rolebindings", "-A", "-o", "json", ns=NS))["items"]
    return sorted((o["kind"], o["metadata"].get("namespace", ""), o["metadata"]["name"]) for o in got if o["metadata"]["name"].startswith(REL + "-"))


def roles_rendered():
    docs = [d for d in yaml.safe_load_all(helm("get", "manifest", REL)) if d]
    return sorted((d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"]) for d in docs if d["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"))


def state():
    """Who the ClickHouse and Keeper pods, StatefulSets and claims are: uid, and for a pod its containers' start and restarts."""
    out = {}
    for o in json.loads(kc("get", "pods,statefulsets,persistentvolumeclaims", "-o", "json"))["items"]:
        name = o["metadata"]["name"]
        if CH in name or KP in name:
            if any(w.get("kind") == "Job" for w in o["metadata"].get("ownerReferences") or []):
                continue      # the operator's version probe: it runs once and ends
            out[f"{o['kind']}/{name}"] = (o["metadata"]["uid"], o["metadata"].get("generation") if o["kind"] == "StatefulSet" else None,
                                          sorted((c["name"], c["restartCount"], str(c["state"])) for c in o["status"].get("containerStatuses") or []))
    return out


def same(what, before):
    after = state()
    kinds = [k.split("/")[0] for k in before]
    check(before == after and kinds.count("Pod") == 2 and kinds.count("StatefulSet") == 2 and kinds.count("PersistentVolumeClaim") == 2,
          f"{what}: the same 2 pods, not restarted, 2 StatefulSets and 2 claims {sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)) or ''}")


def ready():
    wait("Keeper is Ready", lambda: condition("keepercluster", KP, "Ready"), 600)
    wait("ClickHouse is Ready", lambda: condition("clickhousecluster", CH, "Ready"), 900)
    wait("ClickHouse answers", lambda: query("SELECT 1") == "1", 300)


def create_cluster():
    kc("wait", "--for=condition=Established", "crd/clickhouseclusters.clickhouse.com", "crd/keeperclusters.clickhouse.com", "--timeout=60s")
    for o in (keeper(KP), clickhouse()):
        kc("apply", "-f", "-", input=json.dumps(o))
    ready()


def set_profile(what, n):
    """A setting of extraUsersConfig: the operator writes the ConfigMap, ClickHouse reads it again, no pod is replaced."""
    before = state()
    kc("patch", "clickhousecluster", CH, "--type=merge", "-p", json.dumps({"spec": {"settings": {"extraUsersConfig": {"profiles": {"made_up": {"max_threads": n}}}}}}))
    wait(f"{what}: max_threads {n} is in ClickHouse", lambda: query("SELECT value FROM system.settings_profile_elements WHERE profile_name = 'made_up' AND setting_name = 'max_threads'") == str(n), 420)
    check(True, f"{what}: the operator carried out a setting that needs no restart (max_threads {n})")
    same(f"{what}, after that setting", before)


def set_server(what, n, data):
    """A setting of extraConfig: the operator replaces the ClickHouse pod."""
    uid = get("pod", CH_POD)["metadata"]["uid"]
    kc("patch", "clickhousecluster", CH, "--type=merge", "-p", json.dumps({"spec": {"settings": {"extraConfig": {"max_concurrent_queries": n}}}}))
    wait(f"{what}: another ClickHouse pod, with max_concurrent_queries {n}", lambda: (get("pod", CH_POD) or {"metadata": {"uid": uid}})["metadata"]["uid"] != uid
         and query("SELECT value FROM system.server_settings WHERE name = 'max_concurrent_queries'") == str(n), 600)
    wait("ClickHouse is Ready again", lambda: condition("clickhousecluster", CH, "Ready"), 600)
    check(rows() == data, f"{what}: the operator carried out a setting that needs a restart (max_concurrent_queries {n}), and the rows are the same")


def fresh(root):
    chart = str(root / CHART)
    step("1. install")
    helm("install", REL, chart, "--wait", "--timeout", "5m")
    create_cluster()
    check(True, "fresh: Keeper and ClickHouse are Ready")
    check(roles_in_cluster() == roles_rendered() and {r[1] for r in roles_rendered()} == {NS}, f"fresh: the roles and bindings in the cluster are the chart's, all in {NS}")
    step("2. rights")
    rights("fresh", [NS], [SECOND, OTHER])
    step("3. a KeeperCluster in a namespace that is not in the list; 4. the control")
    kc("apply", "-f", "-", ns=SECOND, input=json.dumps(keeper("second")))
    half = WORK / "half" / "clickhouse-operator"
    shutil.copytree(chart, half)
    (half / "templates/operator-rights.yaml").unlink()
    helm("install", "half", str(half), "--set-json", "operator.controller.watchNamespaces=[]", "--set", "operator.crd.enabled=false", ns=HALF)
    bad = wait("CONTROL: the half setting's log has refused calls", lambda: refused(operator_log(HALF)), 300)
    check(any("secrets" in x or "clusters" in x or "pods" in x for x in refused(operator_log(HALF))), f"CONTROL: the Role without the list of namespaces: {len(bad)} refused calls, such as {bad[0]}")
    helm("uninstall", "half", ns=HALF)
    step("5. leader election")
    first = wait("the operator holds the lease", leads, 120)
    kc("delete", "pod", first["metadata"]["name"])
    second = wait("another pod holds the lease", lambda: (lambda p: p if p and p["metadata"]["uid"] != first["metadata"]["uid"] else None)(leads()), 240)
    check(second["metadata"]["name"] != first["metadata"]["name"], "the operator's pod was deleted, and the new one leads")
    set_profile("under the new leader", 2)
    step("6. the log")
    log_is_clean("fresh")
    made = [f"{o['kind']}/{o['metadata']['name']}" for o in json.loads(kc("get", "pods,statefulsets,services", "-o", "json", ns=SECOND))["items"]]
    check(not made and not (get("keepercluster", "second", ns=SECOND).get("status") or {}).get("conditions"),
          f"a KeeperCluster in a namespace that is not in the list is left alone {made or ''}")
    step("7. a second namespace in the list, and out again")
    before = state()
    helm("upgrade", REL, chart, "--set-json", f'operator.controller.watchNamespaces=["{NS}","{SECOND}"]', "--wait", "--timeout", "5m")
    wait("the KeeperCluster of the second namespace is Ready", lambda: condition("keepercluster", "second", "Ready", ns=SECOND), 600)
    check(True, "with its namespace in the list the second KeeperCluster is Ready")
    rights("two namespaces", [NS, SECOND], [OTHER])
    log_is_clean("two namespaces")
    pod = get("pod", "second-keeper-0-0", ns=SECOND)["metadata"]["uid"]
    helm("upgrade", REL, chart, "--reset-values", "--wait", "--timeout", "5m")
    wait("the operator holds the lease", leads, 240)
    rights("one namespace again", [NS], [SECOND, OTHER])
    check(roles_in_cluster() == roles_rendered() and {r[1] for r in roles_rendered()} == {NS}, "one namespace again: no role is left in the second one")
    check((get("pod", "second-keeper-0-0", ns=SECOND) or {"metadata": {"uid": None}})["metadata"]["uid"] == pod, "one namespace again: the second Keeper's pod stays as it is")
    same("the first namespace, all this time", before)


def update(root):
    chart = str(root / CHART)
    step(f"1. the published {EARLIER}, and rows")
    helm("install", REL, PUBLISHED, "--version", EARLIER, "--wait", "--timeout", "5m")
    create_cluster()
    query("CREATE TABLE default.made_up_rows (n UInt64, t String) ENGINE = MergeTree ORDER BY n")
    query("INSERT INTO default.made_up_rows SELECT number, toString(cityHash64(number)) FROM numbers(200000)")
    data = rows()
    check(data.startswith("200000\t"), f"{EARLIER}: 200000 rows")
    n = 1
    for what, source in (("this checkout", [chart]), (f"back to {EARLIER}", [PUBLISHED, "--version", EARLIER])):
        step(f"{what}: helm upgrade, no values")
        before, earlier = state(), operator_pod()
        t = time.time()
        helm("upgrade", REL, *source, "--wait", "--timeout", "5m")
        wait(f"{what}: the new operator holds the lease", lambda: (lambda p: p if p and p["metadata"]["uid"] != earlier["metadata"]["uid"] else None)(leads()), 240)
        print(f"MEASURED {what}: {int(time.time() - t)} s from helm upgrade to the new operator at work", flush=True)
        if source == [chart]:
            rights(what, [NS], [SECOND, OTHER])
        log_is_clean(what)
        same(what, before)
        check(rows() == data, f"{what}: the rows are the same")
        check(roles_in_cluster() == roles_rendered() and len(roles_rendered()) >= 4, f"{what}: the cluster holds the {len(roles_rendered())} roles and bindings of the release and no other of the operator")
        n += 1
        set_profile(what, n)
        set_server(what, 80 + n, data)
        bad = refused(operator_log())
        check(not bad, f"{what}: no refused call in the log after these changes either {bad[:3] or ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--part", required=True, choices=("fresh", "update"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    root = pathlib.Path(a.root).resolve()
    require_vendored(str(root / CHART))
    for i in IMAGES:
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            docker_guard.pull_image(i)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "180s", "--image", NODE_IMAGE)
        for n, i in enumerate(IMAGES):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
            os.unlink(tar)
        print(f"MEASURED Kubernetes {json.loads(kc('get', 'nodes', '-o', 'json'))['items'][0]['status']['nodeInfo']['kubeletVersion']}", flush=True)
        for ns in (NS, SECOND, OTHER, HALF):
            sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "namespace", ns)
        {"fresh": fresh, "update": update}[a.part](root)
    finally:
        if a.keep:
            print(f"kept: kind cluster {CLUSTER}, kubeconfig {KC}")
        else:
            subprocess.run(["kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC], capture_output=True)
            shutil.rmtree(WORK, ignore_errors=True)
    print(f"{'PASSED' if not FAILS else 'FAILED: ' + str(len(FAILS))} ({a.part}, {int(time.time() - BEGIN)} s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
