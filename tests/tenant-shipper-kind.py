#!/usr/bin/env python3
"""The tenant shipper end to end: two vcluster children on kind, a shipper per child, from the charts.

CI only (workflow check-tenant-shipper-kind). Nothing here runs a stand-alone collector: the shippers are
otel-collector-daemonset (SHIPPER_VERSION, held to the newest published by tests/tenant-shipper-pin.py), one release per child named as the platform names it (the first 37 characters of
<owner>-<child>, a dash and ten hex digits: 48 characters for the longer one), installed in the release namespace
krateo-tenant-logs, a `privileged` namespace, with the inputs the platform passes, reading the kind node's /var/log/pods.
The chart is the published OCI artifact, or this checkout's chart when SHIPPER_CHART is set (a pull request that
changes the chart runs against its own).

Topology, and what is a stand-in for the platform's pieces (selfservice and core-provider belong to the platform team, and
are not installed here; each stand-in is named where it is used):
  * kind, one node; vcluster 0.36.0 children `ca` in tenant-a and `cb` in tenant-b, baseline Pod Security
    Standard, fake nodes, vcluster's tenant-isolation NetworkPolicy, sync of pods with SA tokens as Secrets.
  * a ClickHouse per child, in the child's HOST namespace (not inside the child), behind a Service
    <child>-clickhouse: a stand-in for the child's ClickHouse plus the alias Service. It runs ClickHouse
    26.10.3.7 with the chlog-writer user EXACTLY as krateo-observability 0.1.63 declares it: the users.d
    entry and the Secret are read from `helm template` of that published chart, and the hash reaches
    ClickHouse through @from_env like the chart's. The unannotated ClickHouse pod is also the stand-in for
    the vcluster control plane: a host pod the syncer did not make.
  * numbered log writers: a pod in each child (the syncer makes the host pod), a DECOY pod in host namespace
    tenant-ab that claims child A's virtual names with annotations, and a host-only pod.
  * the stand-ins for the platform's pieces: the Role and RoleBinding (pods get, list, watch) in the child's host
    namespace, the NetworkPolicy rule, the ESO copy of the password (a Secret), and the installer identity.

Checked (each a PASS line; the number of checks is held at MIN_CHECKS):
  1. isolation: each child's otel_logs has no line of the other tenant, the decoy or the host-only pod,
     against a non-zero control (the same table holds its own tenant's lines, and the other pods do write).
  2. virtual names (k8s.pod.name, k8s.namespace.name), host.pod.name kept, and every resource key inside the
     allowlist: no node name, pod uid or file path.
  3. a token sentinel on a REAL host pod (annotation vcluster.loft.sh/token-x) is in no table row and no
     shipper log, after the shipper has read lines written since.
  4. INSERT-only, with the credential the shipper uses: INSERT works; SELECT, CREATE TABLE and INSERT into
     krateo_audit are refused (497).
  5. a password rotation (the Secret deleted and made again, ClickHouse restarted on the new hash, the
     shipper's copy updated, the shipper restarted) loses no line of a numbered stream; the failed inserts
     in between are seen. The other child is untouched.
  6. deleting a child's release removes exactly its shipper (the other's UID and restart count unchanged),
     no line is shipped after, and reinstalling it brings the backlog, none missing.
  7. the RBAC the preset needs: it installs, as an identity that holds only ServiceAccount, ConfigMap and
     DaemonSet rights in krateo-tenant-logs, and the same install is refused for an identity without
     DaemonSet. NOT core-provider's derivation of that RBAC (RBACComplete): that is the platform team's proof.
  8. a hostPath pod in a tenant host namespace is refused once a ValidatingAdmissionPolicy is applied, and
     was admitted before; krateo-tenant-logs is not matched. The policy is a MINIMAL STAND-IN with the match
     semantics the platform's has (namespaces labelled as tenant namespaces); the platform team ships the real one.
  9. the shipper's ServiceAccount, by SubjectAccessReview: no exec, attach, Secret reads, or pods/log in
     the other tenant's namespace; the pods list it needs, yes.

Run: python3 tests/tenant-shipper-kind.py [repo-root] [--keep]
Needs docker, kind, kubectl, helm and PyYAML, and the network (images and charts are pulled here, in CI).
Uses its own kubeconfig; never the caller's. Exit 0 = every check passed.
"""
import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CLUSTER = "tship-" + uuid.uuid4().hex[:6]
OCI = "oci://ghcr.io/krateo-platformops/charts"
SHIPPER_VERSION, OBS_VERSION, VCLUSTER_VERSION = "0.1.78", "0.1.63", "0.36.0"
# SHIPPER_VERSION is the newest published otel-collector-daemonset; tests/tenant-shipper-pin.py fails a pull request that leaves it behind.
# The shipper chart: the published OCI artifact, or (SHIPPER_CHART=<dir>) this checkout's, which is what a pull request
# that changes the chart runs against.
SHIPPER_CHART = os.environ.get("SHIPPER_CHART", "")
CHART_ARGS = [SHIPPER_CHART] if SHIPPER_CHART else [f"{OCI}/otel-collector-daemonset", "--version", SHIPPER_VERSION]
CHART_WHAT = f"this checkout's chart {SHIPPER_CHART}" if SHIPPER_CHART else f"the published otel-collector-daemonset {SHIPPER_VERSION}"


def composition_name(owner, child):
    """The platform's composition name, which it passes as tenantShipper.name: the first 28 characters of <owner>-<child>, a
    dash and ten hex digits of sha256(<owner>/<child>): at most 39 characters, one per child."""
    return f"{f'{owner}-{child}'[:28].rstrip('-')}-{hashlib.sha256(f'{owner}/{child}'.encode()).hexdigest()[:10]}"


def helm_release(name):
    """core-provider's release name: the composition name and 8 random characters. Nothing in the shipper may depend on it."""
    return f"{name}-" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
CH = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.3.7")


def _collector_image():
    """The image the chart under test asks for, read from the chart itself (its values and appVersion), never a second string here:
    a pre-loaded name that differs from the rendered one would make kind pull from the internet unnoticed. The published
    SHIPPER_VERSION and this checkout's chart name different registries across the move to GHCR."""
    import subprocess as sp
    values = yaml.safe_load(sp.run(["helm", "show", "values", *CHART_ARGS], check=True, capture_output=True, text=True).stdout)
    chart = yaml.safe_load(sp.run(["helm", "show", "chart", *CHART_ARGS], check=True, capture_output=True, text=True).stdout)
    img = values["opentelemetry-collector"]["image"]
    return f"{img['repository']}:{img.get('tag') or chart['appVersion']}"


COLLECTOR = _collector_image()
BUSY = "busybox:1.36"
LOGS_NS = "krateo-tenant-logs"
ALLOWED = {"k8s.pod.name", "k8s.namespace.name", "k8s.container.name", "k8s.container.restart_count", "host.pod.name"}
# Measured in CI on 2026-11-29: 77 passing checks, 78 with the release-name check added by the 0.1.42 naming.
# A section that silently stops checking fails here.
MIN_CHECKS = 82
FAILS, PASSES = [], []
WORK = pathlib.Path(tempfile.mkdtemp(prefix="tship-kind-"))
KC = str(WORK / "kubeconfig")
FORWARDS = []
START = time.monotonic()
CHILDREN = {"a": {"name": "ca", "ns": "tenant-a", "port": free_port(), "pod": "logger", "vns": "app-a", "tag": "A"},
            "b": {"name": "cb", "ns": "tenant-b", "port": free_port(), "pod": "logger", "vns": "app-b", "tag": "B"}}


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    (PASSES if ok else FAILS).append(msg)
    return ok


def info(msg):
    print(f"INFO [{int(time.monotonic() - START):4d}s] {msg}", flush=True)


def run(*a, check_=True, inp=None, env=None, timeout=900):
    e = {**os.environ, **(env or {})}
    r = subprocess.run(list(a), capture_output=True, text=True, input=inp, env=e, timeout=timeout)
    if check_ and r.returncode:
        raise RuntimeError(f"{' '.join(a[:9])} rc={r.returncode}\n{r.stdout[-700:]}{r.stderr[-1100:]}")
    return r


def kh(*a, ns=None, **kw):
    """kubectl against the kind cluster (the host)."""
    return run("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", *(["-n", ns] if ns else []), *a, **kw)


def kcc(child, *a, **kw):
    """kubectl against a vcluster child."""
    return run("kubectl", "--kubeconfig", str(WORK / f"{child['name']}.kubeconfig"), *a, **kw)


def helm(*a, ns=None, env=None, **kw):
    return run("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", *(["-n", ns] if ns else []), *a,
               env=env, **kw)


def wait(fn, what, timeout=180, every=3):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 - the thing is not up yet
            last = str(e)[-200:]
        time.sleep(every)
    info(f"timed out waiting for {what} (last: {last})")
    return None


def jget(*a, ns=None):
    return json.loads(kh(*a, "-o", "json", ns=ns).stdout)


# --- ClickHouse as the chart declares the user ---------------------------------------------------

def chart_user():
    """chlog-writer as krateo-observability OBS_VERSION declares it: the users.d entry and its Secret."""
    out = helm("template", "obs", f"{OCI}/krateo-observability", "--version", OBS_VERSION, "-n", "krateo-system").stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    chc = next(d for d in docs if d["kind"] == "ClickHouseCluster")
    entry = chc["spec"]["settings"]["extraUsersConfig"]["users"]["chlog-writer"]
    env = [e for e in chc["spec"]["containerTemplate"]["env"] if e["name"] == "CLICKHOUSE_USER_CHLOG_WRITER_SHA256"]
    sec = next(d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "chlog-writer")
    return entry, env[0]["valueFrom"]["secretKeyRef"], {k: base64.b64decode(v).decode() for k, v in sec["data"].items()}


def ch_manifests(child, entry, ref, cred, admin_pw):
    ns, n = child["ns"], child["name"]
    users = yaml.safe_dump({"users": {"chlog-writer": entry}})
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: {ref['name']}, namespace: {ns}}}
stringData: {{username: chlog-writer, password: "{cred['password']}", password_sha256_hex: "{cred['password_sha256_hex']}"}}
---
apiVersion: v1
kind: Secret
metadata: {{name: ch-admin, namespace: {ns}}}
stringData: {{password: "{admin_pw}"}}
---
apiVersion: v1
kind: ConfigMap
metadata: {{name: ch-users, namespace: {ns}}}
data:
  99-chlog.yaml: |
{re.sub(r'(?m)^', '    ', users)}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {{name: ch-data, namespace: {ns}}}
spec: {{accessModes: [ReadWriteOnce], resources: {{requests: {{storage: 1Gi}}}}}}
---
apiVersion: v1
kind: Service
metadata: {{name: {n}-clickhouse, namespace: {ns}}}
spec: {{selector: {{app: ch}}, ports: [{{name: tcp, port: 9000, targetPort: 9000}}]}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: ch, namespace: {ns}}}
spec:
  strategy: {{type: Recreate}}
  selector: {{matchLabels: {{app: ch}}}}
  template:
    metadata: {{labels: {{app: ch}}}}
    spec:
      containers:
        - name: ch
          image: {CH}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: admin}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: ch-admin, key: password}}}}}}
            - {{name: CLICKHOUSE_USER_CHLOG_WRITER_SHA256, valueFrom: {{secretKeyRef: {{name: {ref['name']}, key: {ref['key']}}}}}}}
          readinessProbe: {{tcpSocket: {{port: 9000}}, periodSeconds: 2}}
          volumeMounts:
            - {{name: data, mountPath: /var/lib/clickhouse}}
            - {{name: users, mountPath: /etc/clickhouse-server/users.d/99-chlog.yaml, subPath: 99-chlog.yaml}}
      volumes:
        - {{name: data, persistentVolumeClaim: {{claimName: ch-data}}}}
        - {{name: users, configMap: {{name: ch-users}}}}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {{name: allow-shipper-{n}, namespace: {ns}}}
spec:
  podSelector: {{matchLabels: {{app: ch}}}}
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector: {{matchLabels: {{kubernetes.io/metadata.name: {LOGS_NS}}}}}
          podSelector: {{matchLabels: {{app.kubernetes.io/name: otel-collector-tenant-shipper, app.kubernetes.io/instance: {child['rel']}}}}}
      ports: [{{protocol: TCP, port: 9000}}]
"""


def chq(child, q, user="admin", password=None, ns=None):
    """clickhouse-client in the child's ClickHouse pod. Returns (rc, stdout, stderr)."""
    ns = ns or child["ns"]
    if user == "admin":
        script = 'clickhouse-client -u admin --password="$CLICKHOUSE_PASSWORD" -q "$1"'
        r = kh("exec", "deploy/ch", "--", "sh", "-c", script, "x", q, ns=ns, check_=False)
    else:
        r = kh("exec", "deploy/ch", "--", "clickhouse-client", "-u", user, f"--password={password}", "-q", q, ns=ns, check_=False)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def tags(child):
    rc, out, _ = chq(child, "SELECT JSONExtractString(Body, 'tag'), count() FROM default.otel_logs GROUP BY 1 ORDER BY 1 FORMAT TSV")
    return {l.split("\t")[0]: int(l.split("\t")[1]) for l in out.splitlines() if "\t" in l} if rc == 0 else {}


def seq(child, tag):
    rc, out, _ = chq(child, f"SELECT JSONExtractUInt(Body, 'n') FROM default.otel_logs WHERE JSONExtractString(Body, 'tag') = '{tag}' FORMAT TSV")
    return [int(x) for x in out.split()] if rc == 0 else []


def gaps(child, tag):
    s = seq(child, tag)
    return (sorted(set(range(1, max(s) + 1)) - set(s)), len(s) - len(set(s)), max(s) if s else 0)


# --- children ------------------------------------------------------------------------------------

VCLUSTER_VALUES = """
policies:
  podSecurityStandard: baseline
  networkPolicy:
    enabled: true
sync:
  toHost:
    pods:
      useSecretsForSATokens: true
"""

LOGGER = """
apiVersion: v1
kind: Pod
metadata: {{name: {pod}, namespace: {vns}}}
spec:
  containers:
    - name: w
      image: {BUSY}
      imagePullPolicy: IfNotPresent
      command: [sh, -c, 'i=0; while true; do i=$((i+1)); echo "{{\\"tag\\":\\"{tag}\\",\\"n\\":$i}}"; sleep 0.2; done']
"""


# A pod INSIDE the child that sets the syncer's name annotations to another pod's names: the syncer fills those only when they are empty, so
# they reach the host pod as written; the shipper must not read them (it reads object-name and object-namespace, which the syncer always overwrites).
FORGER = """
apiVersion: v1
kind: Pod
metadata:
  name: forger
  namespace: {vns}
  annotations:
    vcluster.loft.sh/name: {pod}
    vcluster.loft.sh/namespace: {vns}
spec:
  containers:
    - name: w
      image: {BUSY}
      imagePullPolicy: IfNotPresent
      command: [sh, -c, 'i=0; while true; do i=$((i+1)); echo "{{\\"tag\\":\\"FORGE\\",\\"n\\":$i}}"; echo "transport: failed to terminate TLS connection.id=$i src.addr=203.0.113.9:54162"; sleep 0.2; done']
"""


def host_logger(ns, name, tag, annotations=None):
    ann = "".join(f"\n    {k}: {v}" for k, v in (annotations or {}).items())
    return f"""
apiVersion: v1
kind: Pod
metadata:
  name: {name}
  namespace: {ns}
  annotations:{ann or ' {}'}
spec:
  containers:
    - name: w
      image: {BUSY}
      imagePullPolicy: IfNotPresent
      command: [sh, -c, 'i=0; while true; do i=$((i+1)); echo "{{\\"tag\\":\\"{tag}\\",\\"n\\":$i}}"; sleep 0.2; done']
"""


def install_vcluster(child):
    vals = WORK / f"vcluster-{child['name']}.yaml"
    vals.write_text(VCLUSTER_VALUES)
    helm("upgrade", "--install", child["name"], "vcluster", "--repo", "https://charts.loft.sh", "--version", VCLUSTER_VERSION,
         "-n", child["ns"], "-f", str(vals))


def connect(child):
    """A kubeconfig for the child, through a port-forward to its Service."""
    sec = wait(lambda: kh("get", "secret", f"vc-{child['name']}", "-o", "jsonpath={.data.config}", ns=child["ns"]).stdout, "the kubeconfig Secret", 300)
    cfg = yaml.safe_load(base64.b64decode(sec))
    cl = cfg["clusters"][0]["cluster"]
    cl.pop("certificate-authority-data", None)
    cl["insecure-skip-tls-verify"] = True
    cl["server"] = f"https://127.0.0.1:{child['port']}"
    (WORK / f"{child['name']}.kubeconfig").write_text(yaml.safe_dump(cfg))
    p = subprocess.Popen(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", child["ns"], "port-forward",
                          f"svc/{child['name']}", f"{child['port']}:443"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    FORWARDS.append(p)
    return wait(lambda: kcc(child, "get", "ns").returncode == 0, f"{child['name']}'s API through the port-forward", 240)


def host_pod_of(child):
    """The host pod the syncer made for the child's logger."""
    name = f"{child['pod']}-x-{child['vns']}-x-{child['name']}"
    return name


def shipper_pod(child):
    items = jget("get", "pods", "-l", f"app.kubernetes.io/instance={child['rel']},component=tenant-shipper", ns=LOGS_NS)["items"]
    return items[0] if items else None


def shipper_logs(child):
    return kh("logs", f"ds/{child['rel']}-log-shipper", "--tail=-1", ns=LOGS_NS, check_=False).stdout


def install_shipper(child, extra=(), as_ctrl=True):
    vals = WORK / f"ship-{child['name']}.yaml"
    vals.write_text(yaml.safe_dump({
        "hostAgent": {"enabled": False},
        "global": {"compositionId": child["comp"]},
        "tenantShipper": {"enabled": True, "name": child["rel"], "tenantNamespace": child["ns"], "childName": child["name"],
                          "endpoint": f"{child['name']}-clickhouse.{child['ns']}.svc:9000", "secretName": f"{child['name']}-chlog-writer"}}))
    ident = ["--kube-as-user", "system:serviceaccount:krateo-tenant-logs:ctrl", "--kube-as-group", "system:serviceaccounts",
             "--kube-as-group", "system:authenticated"] if as_ctrl else []
    return helm("upgrade", "--install", child["release"], *CHART_ARGS,
                "-n", LOGS_NS, "-f", str(vals), *ident, *extra, env={"HELM_DRIVER": "configmap"}, check_=False)


def sar(user_ns, sa, verb, resource, ns, sub=None, group=""):
    body = {"apiVersion": "authorization.k8s.io/v1", "kind": "SubjectAccessReview",
            "spec": {"user": f"system:serviceaccount:{user_ns}:{sa}",
                     "groups": ["system:serviceaccounts", f"system:serviceaccounts:{user_ns}", "system:authenticated"],
                     "resourceAttributes": {"namespace": ns, "verb": verb, "group": group, "resource": resource, **({"subresource": sub} if sub else {})}}}
    r = kh("create", "-f", "-", "-o", "jsonpath={.status.allowed}", inp=json.dumps(body))
    return r.stdout.strip() == "true"


def diagnostics():
    print("---- diagnostics ----")
    for c in CHILDREN.values():
        print(f"## {c['name']}: shipper pods / events / logs")
        print(kh("get", "pods", "-o", "wide", ns=LOGS_NS, check_=False).stdout[-1500:])
        print(shipper_logs(c)[-1500:])
        print(kh("get", "pods", "-o", "wide", ns=c["ns"], check_=False).stdout[-1500:])
    print(kh("get", "events", "--sort-by=.lastTimestamp", "-A", check_=False).stdout[-3000:])


# --- the sections --------------------------------------------------------------------------------

def sec_isolation_names_sentinel_insert_only():
    a, b = CHILDREN["a"], CHILDREN["b"]
    # The pods write, and the shippers ship: wait for a few hundred rows in each.
    for c in (a, b):
        wait(lambda c=c: tags(c).get(c["tag"], 0) > 300, f"{c['name']}'s table to fill", 300, 5)
    ta, tb = tags(a), tags(b)
    info(f"tags in A: {ta}; in B: {tb}")
    # 1. isolation, with controls: the other pods do write, and each table holds its own tenant.
    for pod, ns, tag in (("logger", "tenant-ab", "DECOY"), ("logger", "hostonly", "HOST")):
        n = len(kh("logs", pod, "--tail=-1", ns=ns, check_=False).stdout.split())
        check(n > 20, f"1. CONTROL the {tag} pod in {ns} writes ({n} lines so far), so its absence below is the shipper's")
    check(ta.get("A", 0) > 300 and tb.get("B", 0) > 300, f"1. CONTROL each table holds its own tenant (A:{ta.get('A', 0)} rows in A, B:{tb.get('B', 0)} in B)")
    # Lines with no tag are the child's own system pods (CoreDNS): legitimate, and listed by namespace below.
    check(set(ta) - {""} == {"A", "FORGE"}, f"1. child A's otel_logs holds no line of tenant B, the decoy or the host-only pod; its own forger pod writes tag FORGE ({sorted(ta)})")
    check(set(tb) - {""} == {"B"}, f"1. child B's otel_logs holds no line of tenant A, the decoy or the host-only pod ({sorted(tb)})")
    for c in (a, b):
        rc, out, err = chq(c, "SELECT arrayStringConcat(arraySort(groupUniqArray(ResourceAttributes['k8s.namespace.name'])), ',') FROM default.otel_logs FORMAT TSV")
        check(set(out.split(",")) <= {c["vns"], "kube-system"} and c["vns"] in out,
              f"1. {c['name']}: every row is from the child's own namespaces, never a host namespace or the other child's ({out})")
    # The vcluster's own annotations are what the mapping reads.
    for c in (a, b):
        hp = jget("get", "pod", host_pod_of(c), ns=c["ns"])
        ann = hp["metadata"].get("annotations", {})
        check(ann.get("vcluster.loft.sh/object-name") == c["pod"] and ann.get("vcluster.loft.sh/object-namespace") == c["vns"],
              f"2. the syncer annotated the host pod {host_pod_of(c)} with the virtual names, object-name and object-namespace ({ {k: v for k, v in ann.items() if k.startswith('vcluster.loft.sh/')} })")
        keys = {k for k in ann if k.startswith("vcluster.loft.sh/token")}
        info(f"{c['name']}: token annotations on the host pod with useSecretsForSATokens: {sorted(keys)}")
    # 2. names and the allowlist.
    for c in (a, b):
        rc, out, err = chq(c, f"SELECT DISTINCT ResourceAttributes['k8s.pod.name'], ResourceAttributes['k8s.namespace.name'], ResourceAttributes['host.pod.name'] "
                              f"FROM default.otel_logs WHERE JSONExtractString(Body, 'tag') = '{c['tag']}' FORMAT TSV")
        want = f"{c['pod']}\t{c['vns']}\t{host_pod_of(c)}"
        check(out == want, f"2. {c['name']}: virtual pod and namespace, and the host pod name kept ({out!r} want {want!r})")
        rc, out, err = chq(c, "SELECT arrayStringConcat(arraySort(groupUniqArrayArray(mapKeys(ResourceAttributes))), ',') FROM default.otel_logs FORMAT TSV")
        keys = set(out.split(",")) if out else set()
        check(keys and keys <= ALLOWED, f"2. {c['name']}: resource keys inside the allowlist, no node name, pod uid or file path ({sorted(keys)})")
        rc, out, err = chq(c, "SELECT arrayStringConcat(arraySort(groupUniqArrayArray(mapKeys(LogAttributes))), ',') FROM default.otel_logs FORMAT TSV")
        check(set(out.split(",")) <= {"log.iostream", "logtag"}, f"2. {c['name']}: log attributes are the container parser's own ({out})")
    # 2b. a forged name inside the child: the pod `forger` carries vcluster.loft.sh/name=logger and vcluster.loft.sh/namespace on its own spec.
    wait(lambda: tags(a).get("FORGE", 0) > 20, "child A's forger pod to be shipped", 240, 5)
    fh = jget("get", "pod", f"forger-x-{a['vns']}-x-{a['name']}", ns=a["ns"])["metadata"].get("annotations", {})
    info(f"the forger's host annotations: { {k: v for k, v in fh.items() if k.startswith('vcluster.loft.sh/')} }")
    check(fh.get("vcluster.loft.sh/name") == a["pod"], "2b. CONTROL the forged vcluster.loft.sh/name=logger really reached the host pod (the old reading would have trusted it)")
    check(fh.get("vcluster.loft.sh/object-name") == "forger" and fh.get("vcluster.loft.sh/object-namespace") == a["vns"],
          "2b. the object-name and object-namespace annotations of the forger are its real names (always overwritten)")
    rc, out, err = chq(a, "SELECT DISTINCT ResourceAttributes['k8s.pod.name'], ResourceAttributes['k8s.namespace.name'] FROM default.otel_logs WHERE JSONExtractString(Body, 'tag') = 'FORGE' FORMAT TSV")
    # The published artifact is only held to this from 0.1.58 (the release that reads object-name / object-namespace); the checkout always.
    fixed = bool(SHIPPER_CHART) or tuple(int(x) for x in SHIPPER_VERSION.split(".")) >= (0, 1, 58)
    if fixed:
        check(out == f"forger\t{a['vns']}", f"2b. the forger's lines are stored under its own name, not the forged one ({out!r})")
    else:
        check(out == f"logger\t{a['vns']}", f"2b. KNOWN GAP of the published {SHIPPER_VERSION}: its lines are stored under the forged name ({out!r}); the checkout and 0.1.58 must not")
    # 2c. a visitor's public address in a line a pod of the child wrote (the gateway's own error line has this shape): from 0.1.59 the shipper
    # stores the network, never the address or its port. The published artifact below 0.1.59 is held to the opposite (a known gap).
    shortens = bool(SHIPPER_CHART) or tuple(int(x) for x in SHIPPER_VERSION.split(".")) >= (0, 1, 59)
    wait(lambda: chq(a, "SELECT count() FROM default.otel_logs WHERE Body LIKE '%failed to terminate TLS%' FORMAT TSV")[1] not in ("", "0"), "the planted line to be shipped", 120, 5)
    for c in (a, b):
        rc, n_line, err = chq(c, "SELECT count() FROM default.otel_logs WHERE Body LIKE '%failed to terminate TLS%' FORMAT TSV")
        rc, n_full, err = chq(c, "SELECT count() FROM default.otel_logs WHERE Body LIKE '%203.0.113.9%' OR Body LIKE '%54162%' FORMAT TSV")
        rc, n_net, err = chq(c, "SELECT count() FROM default.otel_logs WHERE Body LIKE '%src.addr=203.0.113.0/24%' FORMAT TSV")
        if c is a:
            check(n_line not in ("", "0"), f"2c. CONTROL the planted line is stored ({n_line} rows)")
            if shortens:
                check(n_full == "0" and n_net not in ("", "0"), f"2c. the visitor's address and port are stored nowhere, the network is ({n_full} rows with the address, {n_net} with the network)")
            else:
                check(n_full not in ("", "0"), f"2c. KNOWN GAP of the published {SHIPPER_VERSION}: the address is stored in full ({n_full} rows); the checkout and 0.1.59 must not")
        else:
            check(n_full == "0" or not shortens or n_line in ("", "0"), f"2c. child {c['name']}: nothing of the visitor's address is stored ({n_full})")
    # 3. the sentinel on a REAL host pod, then lines written after it.
    sentinel = "SENT" + secrets.token_hex(10)
    for c in (a, b):
        kh("annotate", "pod", host_pod_of(c), f"vcluster.loft.sh/token-x={sentinel}", "--overwrite", ns=c["ns"])
    hp = jget("get", "pod", host_pod_of(a), ns=a["ns"])
    check(hp["metadata"]["annotations"].get("vcluster.loft.sh/token-x") == sentinel, "3. the sentinel is a real annotation on the real host pod (the shipper's API can read it)")
    marks = {c["name"]: max(seq(c, c["tag"]) or [0]) for c in (a, b)}
    time.sleep(10)
    for c in (a, b):
        wait(lambda c=c: max(seq(c, c["tag"]) or [0]) > marks[c["name"]] + 100, f"{c['name']} lines after the annotation", 180, 5)
        newer = max(seq(c, c["tag"]) or [0]) > marks[c["name"]] + 100
        check(newer, f"3. {c['name']}: the shipper read more than 100 lines written after the pod was annotated")
        rc, out, err = chq(c, "SELECT * FROM default.otel_logs FORMAT JSONEachRow")
        check(rc == 0 and len(out) > 1000 and sentinel not in out, f"3. {c['name']}: the sentinel is in none of the table's {len(out)} bytes")
        logs = shipper_logs(c)
        check(len(logs) > 200 and sentinel not in logs, f"3. {c['name']}: the sentinel is in none of the shipper's {len(logs)} log bytes")
    # 4. INSERT-only, with the credential the shipper holds.
    for c in (a, b):
        pw = c["cred"]["password"]
        rc, out, err = chq(c, "INSERT INTO default.otel_logs (Timestamp, Body) VALUES (now64(9), 'insert-only-probe')", "chlog-writer", pw)
        check(rc == 0, f"4. {c['name']}: chlog-writer can INSERT into otel_logs ({err[:80]})")
        for q, what in (("SELECT count() FROM default.otel_logs", "SELECT"), ("CREATE TABLE default.chlog_x (a UInt8) ENGINE = Memory", "CREATE TABLE"),
                        ("INSERT INTO default.krateo_audit (Body) VALUES ('x')", "INSERT into krateo_audit")):
            rc, out, err = chq(c, q, "chlog-writer", pw)
            check(rc != 0 and "Code: 497" in err, f"4. {c['name']}: {what} is refused (497)")
        rc, out, err = chq(c, "SHOW GRANTS FOR `chlog-writer`")
        check(out == "GRANT INSERT ON default.otel_logs TO `chlog-writer`", f"4. {c['name']}: SHOW GRANTS is exactly INSERT on otel_logs ({out})")


def sec_rbac_vap_sar():
    a, b = CHILDREN["a"], CHILDREN["b"]
    # 9. the shipper's own ServiceAccount.
    sa = f"{a['rel']}-log-shipper"
    check(all(sar(LOGS_NS, sa, v, "pods", a["ns"]) for v in ("get", "list", "watch")), "9. the shipper's ServiceAccount can get, list and watch pods in its own child's namespace")
    for what, args in (("exec in its own child's namespace", ("create", "pods", a["ns"], "exec")),
                       ("attach in its own child's namespace", ("create", "pods", a["ns"], "attach")),
                       ("read pods/log in its own child's namespace", ("get", "pods", a["ns"], "log")),
                       ("read pods/log in the other tenant's namespace", ("get", "pods", b["ns"], "log")),
                       ("read pods in the other tenant's namespace", ("get", "pods", b["ns"], None)),
                       ("exec in the other tenant's namespace", ("create", "pods", b["ns"], "exec")),
                       ("read Secrets in its own child's namespace", ("get", "secrets", a["ns"], None)),
                       ("list Secrets in the other tenant's namespace", ("list", "secrets", b["ns"], None)),
                       ("read Secrets in its own namespace", ("get", "secrets", LOGS_NS, None)),
                       ("read ConfigMaps in its own child's namespace", ("get", "configmaps", a["ns"], None))):
        v, res, ns, sub = args
        check(not sar(LOGS_NS, sa, v, res, ns, sub), f"9. the shipper's ServiceAccount cannot {what}")
    # 7. what the preset needs, and nothing it does not.
    ctrl = "ctrl"
    check(not any(sar(LOGS_NS, ctrl, v, r, LOGS_NS, group=g) for v, r, g in (("get", "secrets", ""), ("create", "pods", ""), ("create", "roles", "rbac.authorization.k8s.io"))),
          "7. the installing identity holds no Secret, pod or Role right in krateo-tenant-logs")
    check(not sar(LOGS_NS, ctrl, "create", "clusterroles", "", group="rbac.authorization.k8s.io"), "7. and no ClusterRole right")
    for c in (a, b):
        objs = jget("get", "serviceaccounts,configmaps,daemonsets", "-l", f"app.kubernetes.io/instance={c['rel']},component=tenant-shipper", ns=LOGS_NS)["items"]
        kinds = sorted(o["kind"] for o in objs)
        check(kinds == ["ConfigMap", "DaemonSet", "ServiceAccount"], f"7. {c['name']}: the release created exactly a ConfigMap, a DaemonSet and a ServiceAccount, installed by that identity ({kinds})")
        # The names were chosen before the render, from tenantShipper.name alone: the RoleBinding subject, the NetworkPolicy
        # selector and the Secret were applied first, in one pass, and the release (core-provider's, with 8 random characters)
        # appears nowhere on the shipper's objects.
        # Helm itself records the release on what it installs (annotation meta.helm.sh/release-name); that one is not the chart's.
        plain = json.loads(json.dumps(objs))
        for o in plain:
            (o["metadata"].get("annotations") or {}).pop("meta.helm.sh/release-name", None)
        text = json.dumps(plain)
        check(c["release"] not in text and c["rel"] in text, f"7. {c['name']}: the Helm release {c['release']} is on no shipper object, label or annotation the chart renders (Helm's own meta.helm.sh/release-name aside); the shipper name {c['rel']} is")
        rb = jget("get", "rolebinding", f"{c['rel']}-log-shipper", ns=c["ns"])["subjects"][0]
        pod = shipper_pod(c)
        np = jget("get", "networkpolicy", f"allow-shipper-{c['name']}", ns=c["ns"])["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"]
        sa_ds = next(o for o in objs if o["kind"] == "DaemonSet")["spec"]["template"]["spec"]["serviceAccountName"]
        check(rb["name"] == sa_ds and rb["namespace"] == LOGS_NS and all(pod["metadata"]["labels"].get(k) == v for k, v in np.items()),
              f"7. {c['name']}: the RoleBinding subject ({rb['name']}) is the DaemonSet's ServiceAccount and the NetworkPolicy selector ({np}) matches its pod, both written before the install")
    cl = jget("get", "clusterroles,clusterrolebindings,roles,rolebindings,services,secrets", "-l", "component=tenant-shipper", ns=LOGS_NS)["items"]
    check(not cl, f"7. no Role, ClusterRole, Service or Secret carries the shipper's labels ({[o['kind'] for o in cl]})")
    # The control: an identity without DaemonSet cannot install it.
    lite = "ctrl-lite"
    ident = ["--kube-as-user", f"system:serviceaccount:{LOGS_NS}:{lite}", "--kube-as-group", "system:serviceaccounts", "--kube-as-group", "system:authenticated"]
    # A child name no release uses, so the refusal is the missing right and not an object that already exists.
    vals = WORK / "ship-probe.yaml"
    vals.write_text(yaml.safe_dump({
        "hostAgent": {"enabled": False}, "global": {"compositionId": str(uuid.uuid4())},
        "tenantShipper": {"enabled": True, "name": "probe", "tenantNamespace": a["ns"], "childName": "probe",
                          "endpoint": f"probe-clickhouse.{a['ns']}.svc:9000", "secretName": "probe-chlog-writer"}}))
    r = helm("install", "lite-probe", *CHART_ARGS, "-n", LOGS_NS, "-f", str(vals),
             "--dry-run=server", *ident, env={"HELM_DRIVER": "configmap"}, check_=False)
    check(r.returncode != 0 and "daemonsets" in r.stderr and "forbidden" in r.stderr.lower() and "already exists" not in r.stderr,
          f"7. CONTROL an identity without DaemonSet rights is refused ({r.stderr.strip().splitlines()[-1][:160] if r.stderr.strip() else 'rc 0'})")
    info("7. the derivation of this RBAC by core-provider (RBACComplete) is NOT exercised here: it is the platform team's proof")
    # 8. the VAP stand-in.
    hp = """
apiVersion: v1
kind: Pod
metadata: {name: hostpath-probe}
spec:
  containers: [{name: c, image: busybox:1.36, command: [sleep, "1"]}]
  volumes: [{name: v, hostPath: {path: /var/log/pods}}]
"""
    r = kh("create", "-f", "-", "--dry-run=server", ns=a["ns"], inp=hp, check_=False)
    check(r.returncode == 0, f"8. CONTROL before the policy a hostPath pod is admitted in {a['ns']} ({r.stderr.strip()[:120] or 'admitted'})")
    kh("apply", "-f", "-", inp="""
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata: {name: standin-no-hostpath-in-tenant-namespaces}
spec:
  failurePolicy: Fail
  matchConstraints:
    resourceRules:
      - {apiGroups: [""], apiVersions: [v1], operations: [CREATE, UPDATE], resources: [pods]}
  validations:
    - expression: "!has(object.spec.volumes) || !object.spec.volumes.exists(v, has(v.hostPath))"
      message: "hostPath volumes are refused in tenant namespaces"
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata: {name: standin-no-hostpath-in-tenant-namespaces}
spec:
  policyName: standin-no-hostpath-in-tenant-namespaces
  validationActions: [Deny]
  matchResources:
    namespaceSelector: {matchLabels: {krateo.io/tenant-namespace: "true"}}
""")
    def refused():
        r = kh("create", "-f", "-", "--dry-run=server", ns=a["ns"], inp=hp, check_=False)
        return r.returncode != 0 and "hostPath volumes are refused" in r.stderr
    check(bool(wait(refused, "the policy to take effect", 60, 3)), f"8. once the stand-in policy is applied a hostPath pod is refused in {a['ns']}")
    r = kh("create", "-f", "-", "--dry-run=server", ns=b["ns"], inp=hp, check_=False)
    check(r.returncode != 0 and "hostPath volumes are refused" in r.stderr, f"8. and in {b['ns']}")
    r = kh("create", "-f", "-", "--dry-run=server", ns=LOGS_NS, inp=hp, check_=False)
    check(r.returncode == 0, f"8. the policy does not match {LOGS_NS}, where the shippers' own hostPath pods run ({r.stderr.strip()[:100] or 'admitted'})")
    pod = shipper_pod(a)
    check(pod is not None and pod["status"]["phase"] == "Running", "8. the running shipper is unaffected by the policy")


def sec_rotation():
    a, b = CHILDREN["a"], CHILDREN["b"]
    b_pod = shipper_pod(b)
    b_before = (b_pod["metadata"]["uid"], b_pod["status"]["containerStatuses"][0]["restartCount"])
    old = a["cred"]["password"]
    new = secrets.token_hex(16)
    sha = hashlib.sha256(new.encode()).hexdigest()
    ref = a["ref"]
    pre = max(seq(a, "A") or [0])
    info(f"rotation: A's stream at n={pre}")
    # The chart's Secret deleted and made again (the chart keeps the password across reconciles; this is the
    # case where it is regenerated), ClickHouse rolls on the new hash, the shipper's copy is still the old one.
    kh("delete", "secret", ref["name"], ns=a["ns"])
    kh("create", "secret", "generic", ref["name"], f"--from-literal=username=chlog-writer", f"--from-literal=password={new}",
       f"--from-literal={ref['key']}={sha}", ns=a["ns"])
    kh("rollout", "restart", "deploy/ch", ns=a["ns"])
    kh("rollout", "status", "deploy/ch", "--timeout=240s", ns=a["ns"])
    wait(lambda: chq(a, "SELECT 1")[0] == 0, "ClickHouse after the roll", 120, 3)
    rc, _, err = chq(a, "SELECT 1", "chlog-writer", old)
    check(rc != 0 and "Code: 516" in err, "5. ClickHouse picked up the new hash: the old password is refused (516)")
    rc, out, err = chq(a, "SELECT 1", "chlog-writer", new)
    check(rc == 0, "5. and the new password is accepted")
    failed = wait(lambda: re.search(r"(?i)authentication failed|code: 516|AUTHENTICATION_FAILED", shipper_logs(a)), "the shipper's failed inserts", 120, 5)
    check(bool(failed), "5. CONTROL the shipper, still on the old password, fails its inserts (seen in its log)")
    time.sleep(20)
    # The ESO copy and the roll of the shipper.
    kh("apply", "-f", "-", ns=LOGS_NS, inp=kh("create", "secret", "generic", f"{a['name']}-chlog-writer", f"--from-literal=password={new}",
                                                "--dry-run=client", "-o", "yaml", ns=LOGS_NS).stdout)
    kh("rollout", "restart", f"ds/{a['rel']}-log-shipper", ns=LOGS_NS)
    kh("rollout", "status", f"ds/{a['rel']}-log-shipper", "--timeout=240s", ns=LOGS_NS)
    a["cred"]["password"] = new
    ok = wait(lambda: max(seq(a, "A") or [0]) > pre + 400, "rows after the rotation", 240, 5)
    check(bool(ok), f"5. rows flow again after the shipper restarts on the new password (n {pre} -> {max(seq(a, 'A') or [0])})")
    # Let the queue drain: the newest n stops moving behind the writer.
    time.sleep(30)
    missing, dups, top = gaps(a, "A")
    check(top > pre + 400 and not missing, f"5. no line of the numbered stream is missing across the rotation: 1..{top}, {len(missing)} missing ({missing[:5]}), {dups} duplicated")
    check(wait(lambda: not re.search(r"(?i)authentication failed", shipper_logs(a)[-600:]), "no more failures", 60, 3) is not None, "5. the restarted shipper no longer fails")
    p = shipper_pod(b)
    check((p["metadata"]["uid"], p["status"]["containerStatuses"][0]["restartCount"]) == b_before, "5. the other child's shipper is untouched (same pod, same restart count)")
    mb, db, tb = gaps(b, "B")
    check(not mb, f"5. the other child's stream is gap-free (1..{tb}, {len(mb)} missing)")


def sec_delete():
    a, b = CHILDREN["a"], CHILDREN["b"]
    b_pod = shipper_pod(b)
    b_before = (b_pod["metadata"]["uid"], b_pod["status"]["containerStatuses"][0]["restartCount"])
    ident = ["--kube-as-user", f"system:serviceaccount:{LOGS_NS}:ctrl", "--kube-as-group", "system:serviceaccounts", "--kube-as-group", "system:authenticated"]
    helm("uninstall", a["release"], "-n", LOGS_NS, *ident, env={"HELM_DRIVER": "configmap"})
    left = wait(lambda: not kh("get", "ds,sa,cm", "-l", f"app.kubernetes.io/instance={a['rel']},component=tenant-shipper", "-o", "name", ns=LOGS_NS).stdout.strip(), "A's shipper objects to go", 90, 3)
    check(bool(left), "6. uninstalling child A's release removes its DaemonSet, ServiceAccount and ConfigMap")
    time.sleep(15)
    n0 = tags(a).get("A", 0)
    time.sleep(30)
    n1 = tags(a).get("A", 0)
    check(n1 == n0, f"6. no line of A's pods is shipped after the release is gone ({n0} rows, and {n1} 30 s later)")
    p = shipper_pod(b)
    check(p is not None and (p["metadata"]["uid"], p["status"]["containerStatuses"][0]["restartCount"]) == b_before, "6. child B's shipper is untouched by A's uninstall (same pod, same restart count)")
    pb0 = tags(b).get("B", 0)
    time.sleep(10)
    check(tags(b).get("B", 0) > pb0, "6. and B keeps shipping")
    # The positive control: the same release again brings the lines written meanwhile (the checkpoint stayed on the node).
    r = install_shipper(a)
    check(r.returncode == 0, f"6. the release installs again ({r.stderr.strip()[-120:] or 'ok'})")
    back = wait(lambda: tags(a).get("A", 0) > n1 + 300, "A's rows to resume", 240, 5)
    check(bool(back), f"6. CONTROL rows resume once the shipper is back ({n1} -> {tags(a).get('A', 0)})")
    time.sleep(30)
    missing, dups, top = gaps(a, "A")
    check(not missing, f"6. the lines written while it was gone arrive from the kept checkpoint: 1..{top}, {len(missing)} missing, {dups} duplicated")


def main():
    global MIN_CHECKS
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    a, b = CHILDREN["a"], CHILDREN["b"]
    for c, owner in ((a, "o" * 40), (b, "bob")):
        c["comp"] = str(uuid.uuid4())
        c["rel"] = composition_name(owner, c["name"])
        c["release"] = helm_release(c["rel"])
    check(len(a["rel"]) == 39 and len(b["rel"]) < 39 and a["rel"] != b["rel"] and all(c["release"] != c["rel"] for c in (a, b)),
          f"the shippers are named as the platform names them, from the composition name (tenantShipper.name): {len(a['rel'])} characters (its longest) and {len(b['rel'])}; "
          f"the Helm releases ({a['release']}, {b['release']}) carry 8 random characters more")
    try:
        for i in (CH, COLLECTOR, BUSY):
            if run("docker", "image", "inspect", i, check_=False).returncode:
                docker_guard.pull_image(i)
        run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "180s")
        for n, i in enumerate((CH, COLLECTOR, BUSY)):
            tar = str(WORK / f"image-{n}.tar")
            plat = run("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.Variant}}{{end}}", i).stdout.strip()
            run("docker", "save", "--platform", plat, "-o", tar, i)
            run("kind", "load", "image-archive", "--name", CLUSTER, tar)
        info("kind is up; images loaded")
        # Namespaces. The shipper namespace is the platform's first `privileged` one.
        for ns, labels in ((LOGS_NS, {"pod-security.kubernetes.io/enforce": "privileged"}),
                           ("tenant-a", {"krateo.io/tenant-namespace": "true"}), ("tenant-b", {"krateo.io/tenant-namespace": "true"}),
                           ("tenant-ab", {}), ("hostonly", {})):
            kh("create", "ns", ns)
            for k, v in labels.items():
                kh("label", "ns", ns, f"{k}={v}")
        # The children.
        for c in (a, b):
            install_vcluster(c)
        for c in (a, b):
            kh("rollout", "status", f"sts/{c['name']}", "--timeout=600s", ns=c["ns"])
            check(bool(connect(c)), f"the child {c['name']} answers (vcluster {VCLUSTER_VERSION})")
        info("both children are up")
        for c in (a, b):
            kcc(c, "create", "ns", c["vns"])
            kcc(c, "apply", "-f", "-", inp=LOGGER.format(pod=c["pod"], vns=c["vns"], BUSY=BUSY, tag=c["tag"]))
            if c["name"] == "ca":
                kcc(c, "apply", "-f", "-", inp=FORGER.format(pod=c["pod"], vns=c["vns"], BUSY=BUSY))
        # ClickHouse per child, the user as krateo-observability declares it.
        for c in (a, b):
            entry, ref, cred = chart_user()
            c["ref"], c["cred"] = ref, cred
            kh("apply", "-f", "-", inp=ch_manifests(c, entry, ref, cred, secrets.token_hex(12)))
        for c in (a, b):
            kh("rollout", "status", "deploy/ch", "--timeout=300s", ns=c["ns"])
            wait(lambda c=c: chq(c, "SELECT 1")[0] == 0, f"{c['name']}'s ClickHouse", 120, 3)
            root_ = root / "tests/fixtures"
            for f in ("otel_logs", "krateo_audit"):
                rc, out, err = chq(c, (root_ / f"{f}.sql").read_text())
                check(rc == 0, f"ClickHouse of {c['name']}: {f} from tests/fixtures/{f}.sql ({err[:100] or 'ok'})")
        for c in (a, b):
            wait(lambda c=c: kh("get", "pod", host_pod_of(c), ns=c["ns"], check_=False).returncode == 0, f"the host pod of {c['name']}'s logger", 240, 3)
        kh("apply", "-f", "-", inp=host_logger("tenant-ab", "logger", "DECOY", {"vcluster.loft.sh/name": "logger", "vcluster.loft.sh/namespace": "app-a"}))
        kh("apply", "-f", "-", inp=host_logger("hostonly", "logger", "HOST"))
        # The stand-ins for the platform's pieces: the installer identity, its Roles, the shipper's Role, the ESO copy.
        kh("apply", "-f", "-", inp=f"""
apiVersion: v1
kind: ServiceAccount
metadata: {{name: ctrl, namespace: {LOGS_NS}}}
---
apiVersion: v1
kind: ServiceAccount
metadata: {{name: ctrl-lite, namespace: {LOGS_NS}}}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {{name: shipper-installer, namespace: {LOGS_NS}}}
rules:
  - {{apiGroups: [""], resources: [serviceaccounts, configmaps], verbs: [get, list, watch, create, update, patch, delete]}}
  - {{apiGroups: [apps], resources: [daemonsets], verbs: [get, list, watch, create, update, patch, delete]}}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {{name: shipper-installer, namespace: {LOGS_NS}}}
roleRef: {{apiGroup: rbac.authorization.k8s.io, kind: Role, name: shipper-installer}}
subjects: [{{kind: ServiceAccount, name: ctrl, namespace: {LOGS_NS}}}]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {{name: shipper-installer-lite, namespace: {LOGS_NS}}}
rules:
  - {{apiGroups: [""], resources: [serviceaccounts, configmaps], verbs: [get, list, watch, create, update, patch, delete]}}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {{name: shipper-installer-lite, namespace: {LOGS_NS}}}
roleRef: {{apiGroup: rbac.authorization.k8s.io, kind: Role, name: shipper-installer-lite}}
subjects: [{{kind: ServiceAccount, name: ctrl-lite, namespace: {LOGS_NS}}}]
""")
        for c in (a, b):
            kh("apply", "-f", "-", inp=f"""
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {{name: {c['rel']}-log-shipper, namespace: {c['ns']}}}
rules: [{{apiGroups: [""], resources: [pods], verbs: [get, list, watch]}}]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {{name: {c['rel']}-log-shipper, namespace: {c['ns']}}}
roleRef: {{apiGroup: rbac.authorization.k8s.io, kind: Role, name: {c['rel']}-log-shipper}}
subjects: [{{kind: ServiceAccount, name: {c['rel']}-log-shipper, namespace: {LOGS_NS}}}]
""")
            kh("create", "secret", "generic", f"{c['name']}-chlog-writer", f"--from-literal=password={c['cred']['password']}", ns=LOGS_NS)
        # The shippers, from the chart (published, or this checkout's on a pull request), as the identity that holds only what the preset needs.
        for c in (a, b):
            r = install_shipper(c)
            check(r.returncode == 0, f"{c['name']}: {CHART_WHAT} installs with the six inputs, in its release namespace ({r.stderr.strip()[-300:] or 'ok'})")
        for c in (a, b):
            kh("rollout", "status", f"ds/{c['rel']}-log-shipper", "--timeout=300s", ns=LOGS_NS)
        info("both shippers are running")
        # NetworkPolicy: say whether this CNI enforces it (the rule is applied either way).
        r = kh("run", "np-probe", "--rm", "-i", "--restart=Never", f"--image={BUSY}", "--image-pull-policy=IfNotPresent", "-n", "default", "--",
               "sh", "-c", f"nc -z -w 3 {a['name']}-clickhouse.{a['ns']}.svc 9000 && echo reached || echo blocked", check_=False)
        info(f"NetworkPolicy from outside krateo-tenant-logs to A's ClickHouse: {[l for l in r.stdout.splitlines() if l.strip() in ("reached", "blocked")] or r.stderr[-100:]}")
        sec_isolation_names_sentinel_insert_only()
        sec_rbac_vap_sar()
        sec_rotation()
        sec_delete()
    except Exception as e:  # noqa: BLE001 - a setup failure is a failure with the evidence printed
        FAILS.append(f"the run stopped: {str(e)[-600:]}")
        print("FAIL the run stopped:", str(e)[-1500:], flush=True)
    finally:
        if FAILS:
            try:
                diagnostics()
            except Exception as e:  # noqa: BLE001
                print("diagnostics failed:", e)
        for p in FORWARDS:
            p.send_signal(signal.SIGTERM)
        if "--keep" not in sys.argv:
            run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check_=False)
    check(len(PASSES) >= MIN_CHECKS, f"denominator: {len(PASSES)} checks passed (MIN_CHECKS {MIN_CHECKS})")
    print(f"{len(FAILS)} failed, {len(PASSES)} passed, {int(time.monotonic() - START)} s")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
