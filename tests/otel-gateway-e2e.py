#!/usr/bin/env python3
"""The host OTLP gateway end to end: a vcluster child's collector forwards metrics to the gateway, which
stamps the tenant from the source namespace, drops what it cannot attribute, and inserts as an INSERT-only user.

CI ONLY (workflow check-otel-gateway-e2e). It creates a kind cluster and installs a lot; never run it on a
workstation. `--self-test` runs only the pure helpers and needs no cluster, no docker and no network.

Topology (every pin is in the PINS block below, with where it comes from):
  * kind with Calico (the default kindnet does not enforce NetworkPolicy), one node;
  * krateo-system: a ClickHouse 26.10.3.7 whose gateway-writer user and Secret are rendered from THIS checkout's
    krateo-observability chart (so the grants under test are the shipped ones), with the otel_metrics_* tables made by
    the collector's own create_schema on a SEPARATE admin path (a one-shot collector as admin, never the gateway);
    the gateway (this checkout's otel-collector-gateway) as Service krateo-otel-gateway;
  * host namespaces, labelled the way the platform's contract says:
      bp-sbx-r1    annotations krateo.io/tenant-username=t1 and krateo.io/blueprint=bp-a, labels krateo.io/tenant=true and
                   krateo.io/sandbox-run-id=r1 (a vcluster child `sb` runs here: the real path; the same-cluster
                   per-run collector, release `sandbox-collector`, runs here too, with no vcluster)
      bp-sbx-nobp  label krateo.io/sandbox-run-id=r3 and tenant-username t5, NO blueprint annotation (data dropped)
      bp-sbx-emptybp  label krateo.io/sandbox-run-id=r4, tenant-username t6, blueprint annotation set to "" (data dropped)
      ten-fallback label krateo.io/tenant=true and krateo.io/tenant-user=t2 (no annotation)
      ten-both     annotation tenant-username=t3 and label tenant-user=t4 (the annotation must win)
      ten-none     label krateo.io/tenant=true only (resolvable, but no tenant: data dropped)
      outsider     no labels (not a child namespace: the NetworkPolicy refuses it)
  * the real path: in the child `sb`, a stand-in ClickHouse and the child collector (this checkout's
    otel-collector-daemonset with tests/fixtures/collector-child-gateway-values.yaml) forwarding to the host Service
    krateo-otel-gateway, replicated into the child by vcluster's replicateServices.fromHost; a telemetrygen emitter.
  * the synthetic path: plain host pods that carry the labels of a child collector pod (instance and
    vcluster.loft.sh/managed-by) and run telemetrygen straight at the gateway, to put a sender in a chosen namespace
    with chosen attributes (a foreign run id cannot come out of a real child: its collector upserts its own).

Checks (each a PASS, FAIL or SKIP line; a SKIP names its reason and is counted separately, never as a pass):
   1. rows appear in otel_metrics_gauge and otel_metrics_sum with ServiceName, krateo.tenant=t1 and krateo.sandbox.run_id=r1
   2. a forged krateo.tenant, krateo.org and k8s.namespace.name set by the emitter are replaced, never stored
      (and the blueprint: rows from the child carry krateo.blueprint=bp-a, stamped from the namespace annotation)
   3. the datapoint and resource attribute allow-lists: an unlisted key never lands; the gateway's helper keys never land
   4. a foreign run id (r2) from the sandbox namespace is DROPPED; a matching one (r1) passes (control)
   5. a run id from a namespace with no run id label is DROPPED
   6. a namespace with only the tenant-user label is attributed to that tenant (fallback); with both, the annotation wins
   7. a namespace with neither is attributed to nobody: zero rows
   8. a pod outside the child namespaces, and a pod without the child labels, are REFUSED by the NetworkPolicy (SKIP with a
      reason if the CNI does not enforce it: a canary policy decides, so a non-enforcing CNI is never read as a pass)
   9. latency from emit to row visible: reported, asserted under 120 s
  10. flush on shutdown: the emitter pod has exited (Succeeded) and its rows arrive
  11. flood: a burst does not restart or OOM-kill the gateway, and it still ingests after; memory_limiter engagement reported
  12. insert-only: the gateway-writer login the gateway uses cannot SELECT or CREATE (and the gateway made no table)
  13. the same-cluster shape: release `sandbox-collector` of otel-collector-daemonset installed directly in the host
      namespace bp-sbx-r1 (tests/fixtures/collector-sandbox-values.yaml, Service `sandbox-collector`, an emitter dials
      sandbox-collector:4318 over http/protobuf) forwards to the gateway: its rows carry krateo.tenant=t1,
      krateo.sandbox.run_id=r1 and krateo.blueprint=bp-a, all from the namespace
  14. a sender-set krateo.blueprint is overwritten in a sandbox namespace and deleted in a non-sandbox one (production
      rows carry no krateo.blueprint, whoever sends one)
  15. a sandbox namespace without the blueprint annotation, or with an empty one: data dropped
  16. the NetworkPolicy admits the same-cluster sandbox collector (name opentelemetry-collector, instance
      sandbox-collector, in a namespace with the run-id label) and still refuses any other pod in a sandbox namespace and
      the same labels outside one (SKIP with a reason if the CNI does not enforce, as in 8)
Each "zero rows" check is paired with a positive control sent in the same run that must arrive, so zero cannot be
read from a path that is down. The query helper is itself checked against a planted row.

Run (CI): python3 tests/otel-gateway-e2e.py [repo-root] [--keep]      Self-test: python3 -I tests/otel-gateway-e2e.py --self-test
"""
import base64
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

# --- PINS: every tool and image, and where the version comes from -----------------------------------------------
PINS = {
    # kind binary: v0.31.0 from .github/actions/install-kind in the workflow (printed at start); only the node image is pinned here.
    # a kind node image for Kubernetes 1.32 (kind release notes; tag only, digest not pinned).
    "node": "kindest/node:v1.32.0",
    # Calico manifest, a tagged release of projectcalico/calico (3.29.1 supports Kubernetes 1.30 to 1.32).
    "calico": "https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/calico.yaml",
    # vcluster chart from https://charts.loft.sh, the version tests/tenant-shipper-kind.py already runs.
    "vcluster": "0.36.0",
    # ClickHouse: the image krateo-observability pins (SELECT version() on krateo-057, 2026-11-11).
    "clickhouse": "clickhouse/clickhouse-server:26.10.3.7",
    # The collector image the three collector charts pin (appVersion 0.158.0).
    "collector": "otel/opentelemetry-collector-contrib:0.158.0",
    # telemetrygen is released with the collector-contrib: the same version tag, GHCR package of
    # open-telemetry/opentelemetry-collector-contrib (unverified from this workstation; preflight-refs resolves it in CI).
    "telemetrygen": "ghcr.io/open-telemetry/opentelemetry-collector-contrib/telemetrygen:v0.158.0",
    # network probes, the image the other kind suites use.
    "busybox": "busybox:1.36",
}
CLUSTER = "gwe2e-" + uuid.uuid4().hex[:6]
SYS = "krateo-system"
GATEWAY_SVC = "krateo-otel-gateway"
CHILD = {"name": "sb", "ns": "bp-sbx-r1", "port": 18445}
SBX = {"release": "sandbox-collector", "ns": "bp-sbx-r1", "ch": "ch-sbx"}  # the per-run collector, same cluster, no vcluster
SANDBOX_LABELS = {"app.kubernetes.io/name": "opentelemetry-collector", "app.kubernetes.io/instance": "sandbox-collector"}
NAMESPACES = {
    # name: (labels, annotations)
    "bp-sbx-r1": ({"krateo.io/tenant": "true", "krateo.io/sandbox-run-id": "r1"},
                  {"krateo.io/tenant-username": "t1", "krateo.io/blueprint": "bp-a"}),
    "bp-sbx-nobp": ({"krateo.io/tenant": "true", "krateo.io/sandbox-run-id": "r3"}, {"krateo.io/tenant-username": "t5"}),
    "bp-sbx-emptybp": ({"krateo.io/tenant": "true", "krateo.io/sandbox-run-id": "r4"},
                       {"krateo.io/tenant-username": "t6", "krateo.io/blueprint": ""}),
    "ten-fallback": ({"krateo.io/tenant": "true", "krateo.io/tenant-user": "t2"}, {}),
    "ten-both": ({"krateo.io/tenant": "true", "krateo.io/tenant-user": "t4"}, {"krateo.io/tenant-username": "t3"}),
    "ten-none": ({"krateo.io/tenant": "true"}, {}),
    "outsider": ({}, {}),
}
CHILD_LABELS = {"app.kubernetes.io/instance": "otel-collector-daemonset", "vcluster.loft.sh/managed-by": "e2e-synthetic"}
# The allow-lists the gateway documents (values.yaml); the test holds the stored rows to them.
RESOURCE_ALLOWED = re.compile(r"^(service\.(name|namespace|version|instance\.id)|telemetry\.sdk\.[a-z.]+|krateo\.sandbox\.run_id|"
                              r"krateo\.usage\.interval|krateo\.tenant|krateo\.blueprint|k8s\.namespace\.name)$")
DATAPOINT_ALLOWED = re.compile(r"^(krateo\.usage\.kind|krateo\.resource\.id|krateo\.usage\.dim\.[a-z0-9_.]+|"
                               r"krateo\.health\.(component|status|reason))$")
MIN_CHECKS = 46  # PASS lines with the NetworkPolicy checks skipped (58 when they run): a section that silently stops checking fails here
PASSES, FAILS, SKIPS = [], [], []
WORK = pathlib.Path(tempfile.mkdtemp(prefix="gw-e2e-"))
KC = str(WORK / "kubeconfig")
START = time.monotonic()
PROCS = []


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    (PASSES if ok else FAILS).append(msg)
    return ok


def skip(msg, reason):
    print(f"SKIP {msg} -- REASON: {reason}", flush=True)
    SKIPS.append((msg, reason))


def info(msg):
    print(f"INFO [{int(time.monotonic() - START):4d}s] {msg}", flush=True)


def run(*a, check_=True, inp=None, timeout=900):
    r = subprocess.run(list(a), capture_output=True, text=True, input=inp, timeout=timeout)
    if check_ and r.returncode:
        raise RuntimeError(f"{' '.join(a[:9])} rc={r.returncode}\n{r.stdout[-700:]}{r.stderr[-1100:]}")
    return r


def kh(*a, ns=None, **kw):
    return run("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", *(["-n", ns] if ns else []), *a, **kw)


def kc(*a, ns=None, **kw):
    """kubectl against the vcluster child."""
    return run("kubectl", "--kubeconfig", str(WORK / "child.kubeconfig"), *(["-n", ns] if ns else []), *a, **kw)


def dump_ns(ns, kube=None, what=""):
    """Print what explains a stuck or failed namespace: pods, events, policies and quotas, container logs. Best effort and
    read-only: a diagnostic that fails prints that and moves on, so it never hides the error that called it."""
    kube = kube or kh
    out = lambda title, text, n=None: print(f"::group::DIAG {ns} {what}: {title}\n" + "\n".join(
        (l[:220] for l in (text.splitlines()[-n:] if n else text.splitlines()))) + "\n::endgroup::", flush=True)

    def q(*a, n=None, title=None):
        try:
            r = kube(*a, ns=ns, check_=False, timeout=60)
            out(title or " ".join(a[:3]), r.stdout + (r.stderr if r.returncode else ""), n)
        except Exception as e:  # noqa: BLE001
            out(title or " ".join(a[:3]), f"(diagnostic failed: {e})")

    q("get", "pods", "-o", "wide")
    q("describe", "pods", n=300, title="describe pods (last 300 lines)")
    q("get", "events", "--sort-by=.lastTimestamp", n=60, title="events (last 60)")
    q("get", "networkpolicy,resourcequota,limitrange", "-o", "wide")
    try:
        pods = json.loads(kube("get", "pods", "-o", "json", ns=ns, check_=False, timeout=60).stdout)["items"]
    except Exception as e:  # noqa: BLE001
        out("pod list for logs", f"(diagnostic failed: {e})")
        return
    for pod in pods:
        spec = pod["spec"]
        for c in spec.get("initContainers", []) + spec["containers"]:
            for prev in (False, True):
                q("logs", pod["metadata"]["name"], "-c", c["name"], "--tail=80", *(["--previous"] if prev else []),
                  title=f"logs {pod['metadata']['name']}/{c['name']}{' (previous)' if prev else ''} (last 80)")


def helm(*a, ns=None, kubeconfig=None, **kw):
    try:
        if kubeconfig:
            return run("helm", "--kubeconfig", kubeconfig, *(["-n", ns] if ns else []), *a, **kw)
        return run("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", *(["-n", ns] if ns else []), *a, **kw)
    except Exception as e:
        # a failed --wait leaves the cluster to be deleted in main's finally: say why before it goes
        if ns and "--wait" in a:
            dump_ns(ns, kc if kubeconfig else kh, f"after failed helm {a[0]} {a[1] if len(a) > 1 else ''}")
            e.dumped = True
        raise


def ensure_ns(name, kube=None):
    """Create a namespace if it is not there (a vcluster child already has krateo-system, for one)."""
    kube = kube or kh
    if kube("get", "ns", name, check_=False).returncode != 0:
        kube("create", "ns", name)


def wait(fn, what, timeout=180, every=3):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 - not up yet
            last = str(e)[-200:]
        time.sleep(every)
    info(f"timed out waiting for {what} (last: {last})")
    return None


# --- pure helpers (checked by --self-test) -----------------------------------------------------------------------

def telemetrygen_args(endpoint, service, metric_type="Gauge", count=3, resource=None, datapoint=None, workers=1, rate=None, http=False):
    """The telemetrygen metrics command line. Attributes are key="value" strings, as telemetrygen wants them."""
    a = ["metrics", "--otlp-insecure", "--otlp-endpoint", endpoint, "--service", service, "--metric-type", metric_type,
         "--metrics", str(count), "--workers", str(workers)]
    if rate is not None:
        a += ["--rate", str(rate)]
    if http:  # OTLP/HTTP (http/protobuf), the adapter's protocol: the endpoint is host:port and the path is /v1/metrics
        a += ["--otlp-http"]
    for k, v in sorted((resource or {}).items()):
        a += ["--otlp-attributes", f'{k}="{v}"']
    for k, v in sorted((datapoint or {}).items()):
        a += ["--telemetry-attributes", f'{k}="{v}"']
    return a


def pod_yaml(name, ns, image, args, labels=None, command=None):
    """A Pod that runs once. Plain JSON-compatible dict, applied with kubectl (JSON is YAML)."""
    c = {"name": "c", "image": image, "imagePullPolicy": "IfNotPresent", "args": args}
    if command:
        c["command"] = command
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns, "labels": labels or {}},
            "spec": {"restartPolicy": "Never", "containers": [c]}}


def parse_map(s):
    """ClickHouse's TSV rendering of a Map(String, String), {'a':'b','c':'d'}, into a dict."""
    return dict(re.findall(r"'((?:[^'\\]|\\.)*)':'((?:[^'\\]|\\.)*)'", s))


def sql_q(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def self_test():
    bad = 0

    def t(name, ok):
        nonlocal bad
        print(("ok   " if ok else "FAIL ") + name)
        bad += not ok
    a = telemetrygen_args("gw:4317", "svc", "Sum", 2, {"krateo.tenant": "forged"}, {"krateo.usage.kind": "gauge"})
    t("telemetrygen args carry endpoint, service, type and both attribute kinds",
      a[:8] == ["metrics", "--otlp-insecure", "--otlp-endpoint", "gw:4317", "--service", "svc", "--metric-type", "Sum"]
      and '--otlp-attributes' in a and 'krateo.tenant="forged"' in a and 'krateo.usage.kind="gauge"' in a)
    t("a rate is added only when asked", "--rate" not in a and "--rate" in telemetrygen_args("e", "s", rate=5))
    t("OTLP/HTTP is added only when asked", "--otlp-http" not in a and "--otlp-http" in telemetrygen_args("e", "s", http=True))
    p = pod_yaml("p", "ns", "img", ["x"], {"k": "v"})
    t("pod manifest is a restart-never Pod with the labels", p["spec"]["restartPolicy"] == "Never" and p["metadata"]["labels"] == {"k": "v"})
    t("parse_map reads a ClickHouse map", parse_map("{'a':'b','krateo.tenant':'t1'}") == {"a": "b", "krateo.tenant": "t1"})
    t("parse_map reads an empty map", parse_map("{}") == {})
    t("sql_q escapes a quote", sql_q("a'b") == "'a\\'b'")
    t("resource allow-list accepts the platform keys", all(RESOURCE_ALLOWED.match(k) for k in (
        "service.name", "krateo.tenant", "krateo.sandbox.run_id", "krateo.usage.interval", "k8s.namespace.name", "telemetry.sdk.language")))
    t("resource allow-list refuses helpers and strangers", not any(RESOURCE_ALLOWED.match(k) for k in (
        "krateo.gw.ns_run_id", "krateo.gw.ns_blueprint", "krateo.org", "k8s.pod.name", "extra.attr", "service.name.x")))
    t("resource allow-list accepts the platform-stamped blueprint", bool(RESOURCE_ALLOWED.match("krateo.blueprint")))
    t("datapoint allow-list accepts design 1.1 keys", all(DATAPOINT_ALLOWED.match(k) for k in (
        "krateo.usage.kind", "krateo.resource.id", "krateo.usage.dim.region", "krateo.health.status")))
    t("datapoint allow-list refuses others", not any(DATAPOINT_ALLOWED.match(k) for k in ("evil.attr", "krateo.tenant", "krateo.usage.dim.")))
    t("every pin names a version", all(re.search(r"[0-9]+\.[0-9]+", v) for v in PINS.values()))
    print(f"{bad} failure(s)")
    return 1 if bad else 0


# --- cluster pieces ----------------------------------------------------------------------------------------------

def make_cluster():
    cfg = WORK / "kind.yaml"
    cfg.write_text("kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnetworking:\n  disableDefaultCNI: true\n"
                   "  podSubnet: 192.168.0.0/16\nnodes:\n  - role: control-plane\n")
    run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--config", str(cfg), "--image", PINS["node"],
        "--wait", "60s", check_=False)  # not Ready until a CNI is: --wait only bounds the control plane
    kh("apply", "-f", PINS["calico"])
    kh("-n", "kube-system", "rollout", "status", "ds/calico-node", "--timeout=300s")
    kh("-n", "kube-system", "rollout", "status", "deploy/calico-kube-controllers", "--timeout=300s")
    kh("wait", "--for=condition=Ready", "node", "--all", "--timeout=300s")


def apply(obj, kube=kh):
    kube("apply", "-f", "-", inp=json.dumps(obj))


ADMIN_PW = secrets.token_hex(12)


def gateway_writer_from_chart(root):
    """gateway-writer as this checkout's krateo-observability declares it: the users.d entry, the env variable's
    Secret reference and the Secret's own data. Never printed."""
    import yaml
    out = helm("template", "obs", str(root / "charts/krateo-observability"), ns=SYS).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    chc = next(d for d in docs if d["kind"] == "ClickHouseCluster")
    entry = chc["spec"]["settings"]["extraUsersConfig"]["users"]["gateway-writer"]
    # The profile the user runs under, as the chart defines it (a user naming a profile this server lacks does not load).
    profiles = {entry["profile"]: chc["spec"]["settings"]["extraUsersConfig"]["profiles"][entry["profile"]]} if entry["profile"] != "default" else {}
    env = next(e for e in chc["spec"]["containerTemplate"]["env"] if e["name"] == "CLICKHOUSE_USER_GATEWAY_WRITER_SHA256")
    sec = next(d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "gateway-writer")
    return entry, env["valueFrom"]["secretKeyRef"], {k: base64.b64decode(v).decode() for k, v in sec["data"].items()}, yaml, profiles


def clickhouse_objects(ns, entry, ref, data, yaml, name="ch", users_name="gateway-writer", profiles=None):
    """ClickHouse with an admin login and the gateway-writer user exactly as the chart renders it (and its profile)."""
    users = yaml.safe_dump({"users": {users_name: entry}, **({"profiles": profiles} if profiles else {})})
    return [
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": ref["name"], "namespace": ns}, "stringData": data},
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "ch-admin", "namespace": ns}, "stringData": {"password": ADMIN_PW}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ch-users", "namespace": ns}, "data": {"99-gw.yaml": users}},
        # The Service the gateway's default endpoint names: the ClickHouse headless Service krateo-observability makes.
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "krateo-clickstack-clickhouse-clickhouse-headless", "namespace": ns},
         "spec": {"clusterIP": "None", "selector": {"app": name}, "ports": [{"name": "tcp", "port": 9000}]}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": ns},
         "spec": {"strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"app": name}},
                  "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [{
                      "name": "ch", "image": PINS["clickhouse"], "imagePullPolicy": "IfNotPresent",
                      "env": [{"name": "CLICKHOUSE_USER", "value": "admin"},
                              {"name": "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT", "value": "1"},
                              {"name": "CLICKHOUSE_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "ch-admin", "key": "password"}}},
                              {"name": "CLICKHOUSE_USER_GATEWAY_WRITER_SHA256", "valueFrom": {"secretKeyRef": {"name": ref["name"], "key": ref["key"]}}}],
                      "readinessProbe": {"tcpSocket": {"port": 9000}, "periodSeconds": 2},
                      "volumeMounts": [{"name": "users", "mountPath": "/etc/clickhouse-server/users.d/99-gw.yaml", "subPath": "99-gw.yaml"}]}],
                      "volumes": [{"name": "users", "configMap": {"name": "ch-users"}}]}}}},
    ]


def chq(sql, user="admin", password=None, fmt="TSV"):
    """clickhouse-client in the host ClickHouse pod. Returns (rc, stdout, stderr)."""
    if user == "admin":
        r = kh("exec", "deploy/ch", "--", "sh", "-c", 'clickhouse-client -u admin --password "$CLICKHOUSE_PASSWORD" -q "$1" --format ' + fmt, "x", sql,
               ns=SYS, check_=False)
    else:
        r = kh("exec", "deploy/ch", "--", "clickhouse-client", "-u", user, f"--password={password}", "-q", sql, ns=SYS, check_=False)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def rows(table, service, since=None):
    """[(ResourceAttributes, Attributes)] of the rows of one service (and, optionally, newer than `since`, unix seconds)."""
    cond = f"ServiceName = {sql_q(service)}" + (f" AND TimeUnix >= toDateTime64({since}, 9)" if since else "")
    rc, out, err = chq(f"SELECT ResourceAttributes, Attributes FROM default.{table} WHERE {cond}")
    if rc:
        return None
    result = []
    for line in out.splitlines():
        ra, _, at = line.partition("\t")
        result.append((parse_map(ra), parse_map(at)))
    return result


def emit(name, ns, service, endpoint, metric_type="Gauge", resource=None, datapoint=None, labels=None, kube=None, count_=3,
         workers=1, rate=None, wait_done=True, timeout=240, http=False):
    """Run a telemetrygen pod to completion. Returns the unix time it was created, or None on failure."""
    kube = kube or kh
    t0 = time.time()
    apply(pod_yaml(name, ns, PINS["telemetrygen"], telemetrygen_args(endpoint, service, metric_type, count_, resource, datapoint, workers, rate, http), labels), kube)
    if not wait_done:
        return t0
    ok = wait(lambda: kube("get", "pod", name, "-o", "jsonpath={.status.phase}", ns=ns).stdout in ("Succeeded", "Failed") and
              kube("get", "pod", name, "-o", "jsonpath={.status.phase}", ns=ns).stdout, f"emitter {name}", timeout, 2)
    phase = ok
    if phase != "Succeeded":
        info(f"emitter {name} ended {phase}: {kube('logs', name, ns=ns, check_=False).stdout[-600:]}")
        return None
    return t0


def wait_rows(table, service, want=1, timeout=150, since=None):
    return wait(lambda: (count_rows(table, service, since) or 0) >= want, f"{table} rows for {service}", timeout, 3)


def count_rows(table, service, since=None):
    r = rows(table, service, since)
    return None if r is None else len(r)


def settle(seconds=25):
    """Time for anything that WOULD arrive to arrive: the gateway batches for 5 s, the exporter then inserts."""
    time.sleep(seconds)


def tcp_open(ns, pod, labels, timeout=60):
    """Run a busybox pod with the given labels in ns and report whether it reaches the gateway's OTLP port. True open,
    False refused or timed out (nc -w 4), None when the pod could not run."""
    apply(pod_yaml(pod, ns, PINS["busybox"], ["-c", f"nc -z -w 4 {GATEWAY_SVC}.{SYS}.svc 4317 && echo OPEN || echo CLOSED"], labels, ["sh"]))
    phase = wait(lambda: kh("get", "pod", pod, "-o", "jsonpath={.status.phase}", ns=ns).stdout in ("Succeeded", "Failed") and "done", pod, timeout, 2)
    out = kh("logs", pod, ns=ns, check_=False).stdout
    kh("delete", "pod", pod, "--wait=false", ns=ns, check_=False)
    if not phase or not out.strip():
        return None
    return "OPEN" in out.split()


def np_enforced():
    """True when the CNI enforces NetworkPolicy, by a canary on its own pods: a server that a client reaches, a default-deny
    ingress policy, and a client that must then not reach it. False when it still can; None when the canary could not run."""
    ns = "np-canary"
    ensure_ns(ns)
    srv = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "srv", "namespace": ns, "labels": {"app": "srv"}},
           "spec": {"containers": [{"name": "c", "image": PINS["busybox"], "command": ["sh", "-c", "while true; do echo ok | nc -l -p 8080; done"]}]}}
    apply(srv)
    kh("wait", "--for=condition=Ready", "pod/srv", "--timeout=120s", ns=ns)
    ip = kh("get", "pod", "srv", "-o", "jsonpath={.status.podIP}", ns=ns).stdout.strip()

    def probe(pod):
        apply(pod_yaml(pod, ns, PINS["busybox"], ["-c", f"nc -z -w 3 {ip} 8080 && echo OPEN || echo CLOSED"], None, ["sh"]))
        wait(lambda: kh("get", "pod", pod, "-o", "jsonpath={.status.phase}", ns=ns).stdout in ("Succeeded", "Failed"), pod, 90, 2)
        out = kh("logs", pod, ns=ns, check_=False).stdout
        return None if not out.strip() else ("OPEN" in out.split())
    if probe("pre") is not True:
        return None  # the canary's own control failed: nothing can be said
    apply({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": {"name": "deny", "namespace": ns},
           "spec": {"podSelector": {"matchLabels": {"app": "srv"}}, "policyTypes": ["Ingress"]}})
    for i in range(6):  # a policy takes a few seconds to be programmed
        time.sleep(5)
        r = probe(f"post{i}")
        if r is False:
            return True
    return False


def connect_child():
    sec = wait(lambda: kh("get", "secret", f"vc-{CHILD['name']}", "-o", "jsonpath={.data.config}", ns=CHILD["ns"]).stdout, "the vcluster kubeconfig Secret", 300)
    import yaml
    cfg = yaml.safe_load(base64.b64decode(sec))
    cl = cfg["clusters"][0]["cluster"]
    cl.pop("certificate-authority-data", None)
    cl["insecure-skip-tls-verify"] = True
    cl["server"] = f"https://127.0.0.1:{CHILD['port']}"
    (WORK / "child.kubeconfig").write_text(yaml.safe_dump(cfg))
    p = subprocess.Popen(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", CHILD["ns"], "port-forward",
                          f"svc/{CHILD['name']}", f"{CHILD['port']}:443"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    PROCS.append(p)
    return wait(lambda: kc("get", "ns").returncode == 0, "the child's API", 240)


VCLUSTER_VALUES = """
# What the platform team set for the child that matters here: replicate the host's gateway Service into the child
# under the same name and namespace. No vcluster NetworkPolicy and no Pod Security Standard: neither is under test
# (the isolation policy that vcluster can add would also have to allow the gateway; that is the platform's rule to write).
networking:
  replicateServices:
    fromHost:
      - from: krateo-system/krateo-otel-gateway
        to: krateo-system/krateo-otel-gateway
"""


def main():
    import yaml
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from vendored import require as require_vendored
    for chart in ("otel-collector-gateway", "otel-collector-daemonset", "krateo-observability"):
        require_vendored(str(root / "charts" / chart))
    try:
        info("kind with Calico; " + run("kind", "version").stdout.strip())
        make_cluster()
        for n, (labels, ann) in NAMESPACES.items():
            ensure_ns(n)
            for k, v in labels.items():
                kh("label", "ns", n, f"{k}={v}")
            for k, v in ann.items():
                kh("annotate", "ns", n, f"{k}={v}")
        ensure_ns(SYS)

        # --- ClickHouse (host): the chart's user, the exporter's own tables made by an admin one-shot ------------------
        entry, ref, data, _y, profiles = gateway_writer_from_chart(root)
        for o in clickhouse_objects(SYS, entry, ref, data, yaml, profiles=profiles):
            apply(o)
        kh("rollout", "status", "deploy/ch", "--timeout=240s", ns=SYS)
        creator = {
            "apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "schema-config", "namespace": SYS},
            "data": {"config.yaml": yaml.safe_dump({
                "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "127.0.0.1:4317"}}}},
                "exporters": {"clickhouse": {"endpoint": f"tcp://ch.{SYS}.svc:9000", "username": "admin", "password": "${env:CH_ADMIN_PW}",
                                             "database": "default", "metrics_table_name": "otel_metrics", "create_schema": True, "ttl": "168h"}},
                "service": {"pipelines": {"metrics": {"receivers": ["otlp"], "exporters": ["clickhouse"]}}}})}}
        apply(creator)
        apply({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ch", "namespace": SYS},
               "spec": {"selector": {"app": "ch"}, "ports": [{"name": "tcp", "port": 9000}]}})
        apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "schema", "namespace": SYS}, "spec": {"restartPolicy": "Never", "containers": [{
            "name": "c", "image": PINS["collector"], "args": ["--config=/c/config.yaml"],
            "env": [{"name": "CH_ADMIN_PW", "valueFrom": {"secretKeyRef": {"name": "ch-admin", "key": "password"}}}],
            "volumeMounts": [{"name": "c", "mountPath": "/c"}]}], "volumes": [{"name": "c", "configMap": {"name": "schema-config"}}]}})
        tables = wait(lambda: {"otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"} <= set(chq("SHOW TABLES FROM default")[1].split()),
                      "otel_metrics_* tables from the exporter's create_schema", 240, 3)
        check(bool(tables), "the otel_metrics_* tables exist, made by the collector's own create_schema as admin (never by the gateway)")
        kh("delete", "pod", "schema", "--wait=false", ns=SYS)

        # --- the gateway ----------------------------------------------------------------------------------------------
        # (the chart-rendered Secret gateway-writer was applied above, with the ClickHouse objects)
        helm("install", "krateo-otel-gateway", str(root / "charts/otel-collector-gateway"), ns=SYS,
             *["--set", "opentelemetry-collector.resources.limits.memory=384Mi", "--wait", "--timeout", "300s"])
        gw_pod = lambda: json.loads(kh("get", "pods", "-l", "app.kubernetes.io/instance=krateo-otel-gateway", "-o", "json", ns=SYS).stdout)["items"]
        check(len(gw_pod()) == 1 and all(c["ready"] for c in gw_pod()[0]["status"]["containerStatuses"]), "the gateway pod is Ready")
        svc = json.loads(kh("get", "svc", GATEWAY_SVC, "-o", "json", ns=SYS).stdout)
        check(sorted(p["port"] for p in svc["spec"]["ports"]) == [4317, 4318], "Service krateo-otel-gateway exposes 4317 and 4318 (the contract)")

        # The query helper against a planted row: a harness that cannot see a row proves nothing by seeing none.
        rc, _, err = chq("INSERT INTO default.otel_metrics_gauge (ServiceName, ResourceAttributes, TimeUnix) VALUES ('e2e-control', {'krateo.tenant': 'planted'}, now64(9))")
        planted = rows("otel_metrics_gauge", "e2e-control")
        check(rc == 0 and planted and planted[0][0].get("krateo.tenant") == "planted",
              "CONTROL: the query helper sees a planted row (so a zero below is a real zero)")

        gw_ep = f"{GATEWAY_SVC}.{SYS}.svc:4317"

        # --- the NetworkPolicy -----------------------------------------------------------------------------------------
        enforced = np_enforced()
        # --- the real path: a vcluster child -----------------------------------------------------------------------------
        info("vcluster child in bp-sbx-r1")
        vals = WORK / "vcluster.yaml"
        vals.write_text(VCLUSTER_VALUES)
        helm("upgrade", "--install", CHILD["name"], "vcluster", "--repo", "https://charts.loft.sh", "--version", PINS["vcluster"],
             "-n", CHILD["ns"], "-f", str(vals), "--wait", "--timeout", "600s")
        check(bool(connect_child()), "the vcluster child's API answers")
        ensure_ns(SYS, kc)
        ch_child = clickhouse_objects(SYS, {"password_sha256_hex": "0" * 64, "profile": "default"}, {"name": "unused", "key": "k"},
                                      {"k": "v"}, yaml, name="ch")
        # A stand-in for the child's own ClickHouse: the child collector's default exporters need a ClickHouse and the
        # tail sampler's headless Service (see tests/collector-child-pss-kind.py). Only the Service and Deployment matter.
        child_ch = [o for o in ch_child if o["kind"] in ("Service", "Deployment")]
        child_ch[1]["spec"]["template"]["spec"]["containers"][0]["env"] = [
            {"name": "CLICKHOUSE_USER", "value": "otel_writer"}, {"name": "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT", "value": "1"},
            {"name": "CLICKHOUSE_PASSWORD", "value": "child"}]
        child_ch[1]["spec"]["template"]["spec"]["containers"][0].pop("volumeMounts", None)
        child_ch[1]["spec"]["template"]["spec"].pop("volumes", None)
        for o in child_ch + [
                {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "otel-clickhouse-credentials", "namespace": SYS},
                 "stringData": {"username": "otel_writer", "password": "child"}},
                {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "otel-collector-tailsampling-opentelemetry-collector", "namespace": SYS},
                 "spec": {"clusterIP": "None", "selector": {"app": "ch"}, "ports": [{"port": 4317}]}}]:
            apply(o, kc)
        kc("rollout", "status", "deploy/ch", "--timeout=240s", ns=SYS)
        helm("install", "otel-collector-daemonset", str(root / "charts/otel-collector-daemonset"), ns=SYS,
             kubeconfig=str(WORK / "child.kubeconfig"), *["-f", str(root / "tests/fixtures/collector-child-gateway-values.yaml"),
                                                          "--wait", "--timeout", "300s"])
        # the replicated Service exists in the child, and the child's collector pod carries the labels the policy selects
        check(bool(wait(lambda: kc("get", "svc", GATEWAY_SVC, ns=SYS).returncode == 0, "the replicated gateway Service in the child", 180)),
              "vcluster replicated the host Service krateo-otel-gateway into the child under the same name and namespace")
        host_pods = json.loads(kh("get", "pods", "-l", "vcluster.loft.sh/managed-by", "-o", "json", ns=CHILD["ns"]).stdout)["items"]
        child_collectors = [p for p in host_pods if p["metadata"]["labels"].get("app.kubernetes.io/instance") == "otel-collector-daemonset"]
        check(len(child_collectors) >= 1, "the synced child collector pod carries app.kubernetes.io/instance=otel-collector-daemonset AND vcluster.loft.sh/managed-by "
              f"(the NetworkPolicy's pod selector; {len(host_pods)} synced pods, {len(child_collectors)} match)")
        local = "otel-collector-daemonset-opentelemetry-collector.krateo-system.svc:4317"

        # 1-3, 9, 10: the forged emission through the real path
        ts0 = emit("e2e-real-gauge", "default", "e2e-real", local, "Gauge", kube=kc,
                   resource={"krateo.tenant": "forged", "krateo.org": "forged-org", "k8s.namespace.name": "victim-ns", "extra.attr": "x",
                             "krateo.usage.interval": "60"},
                   datapoint={"krateo.usage.kind": "gauge", "krateo.resource.id": "res-1", "evil.attr": "boom"})
        check(ts0 is not None, "the emitter in the child ran to completion (Succeeded) and exited: flush on shutdown is up to its SDK, the rows must still arrive")
        emit("e2e-real-sum", "default", "e2e-real", local, "Sum", kube=kc, resource={"krateo.tenant": "forged"},
             datapoint={"krateo.usage.kind": "counter", "krateo.resource.id": "res-2"})
        t_emit_done = time.time()
        arrived = wait_rows("otel_metrics_gauge", "e2e-real", 1, 150)
        latency = time.time() - (ts0 or t_emit_done)
        check(bool(arrived), "rows from the child emitter appear in otel_metrics_gauge")
        check(bool(wait_rows("otel_metrics_sum", "e2e-real", 1, 120)), "rows from the child emitter appear in otel_metrics_sum")
        info(f"LATENCY emit start to first gauge row visible: {latency:.1f} s (child collector hop, gateway hop, batch and insert)")
        check(bool(arrived) and latency < 120, f"latency is reported ({latency:.1f} s) and under 120 s")
        for table in ("otel_metrics_gauge", "otel_metrics_sum"):
            rs = rows(table, "e2e-real") or []
            check(bool(rs) and all(r[0].get("krateo.tenant") == "t1" and r[0].get("krateo.sandbox.run_id") == "r1" for r in rs),
                  f"{table}: every row has krateo.tenant=t1 (stamped from the namespace annotation) and krateo.sandbox.run_id=r1 ({len(rs)} rows)")
        rs = (rows("otel_metrics_gauge", "e2e-real") or []) + (rows("otel_metrics_sum", "e2e-real") or [])
        check(bool(rs) and not any("forged" in v for r in rs for v in r[0].values()),
              "the forged krateo.tenant never appears in a stored row (replaced by t1)")
        check(bool(rs) and all("krateo.org" not in r[0] for r in rs), "the forged krateo.org is deleted")
        check(bool(rs) and all(r[0].get("krateo.blueprint") == "bp-a" for r in rs),
              "krateo.blueprint=bp-a on every row from the child: stamped from the namespace annotation krateo.io/blueprint")
        check(bool(rs) and all(r[0].get("k8s.namespace.name") == "bp-sbx-r1" for r in rs),
              "k8s.namespace.name is the host namespace the connection resolved to (bp-sbx-r1), not the sender's 'victim-ns'")
        check(bool(rs) and all(RESOURCE_ALLOWED.match(k) for r in rs for k in r[0]),
              f"resource attribute keys are inside the allow-list ({sorted({k for r in rs for k in r[0]})})")
        check(bool(rs) and "extra.attr" not in {k for r in rs for k in r[0]} and not any(k.startswith("krateo.gw.") for r in rs for k in r[0]),
              "an unlisted resource key (extra.attr) and the gateway's helper keys (krateo.gw.*) are not stored")
        check(bool(rs) and all(DATAPOINT_ALLOWED.match(k) for r in rs for k in r[1]) and not any("evil.attr" in r[1] for r in rs),
              f"datapoint attribute keys are inside the allow-list; evil.attr is not stored ({sorted({k for r in rs for k in r[1]})})")
        check(bool(rs) and any(r[1].get("krateo.resource.id") == "res-1" for r in rs), "a listed datapoint key (krateo.resource.id) survives")
        check(chq("SELECT count() FROM default.otel_metrics_gauge WHERE ResourceAttributes['krateo.tenant'] = 'forged'")[1] == "0",
              "CONTROL for the forged tenant: no row anywhere in otel_metrics_gauge has krateo.tenant=forged")

        # 13: the same-cluster shape. The platform's sandbox runner installs release `sandbox-collector` of
        # otel-collector-daemonset in the run namespace itself, no vcluster. Its own ClickHouse exporters are pointed at a
        # stand-in in that namespace (the default endpoint names the host's ClickHouse, which this test reads), so the
        # only way a row of this emitter reaches the host table is the gateway.
        info("same-cluster sandbox collector in bp-sbx-r1")
        sb_ns, sb_ch = SBX["ns"], SBX["ch"]
        sb_objs = [o for o in clickhouse_objects(sb_ns, {"password_sha256_hex": "0" * 64, "profile": "default"}, {"name": "unused", "key": "k"},
                                                 {"k": "v"}, yaml, name=sb_ch) if o["kind"] in ("Service", "Deployment")]
        sb_dep = next(o for o in sb_objs if o["kind"] == "Deployment")
        sb_dep["spec"]["template"]["spec"]["containers"][0]["env"] = [
            {"name": "CLICKHOUSE_USER", "value": "otel_writer"}, {"name": "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT", "value": "1"},
            {"name": "CLICKHOUSE_PASSWORD", "value": "child"}]
        sb_dep["spec"]["template"]["spec"]["containers"][0].pop("volumeMounts", None)
        sb_dep["spec"]["template"]["spec"].pop("volumes", None)
        for o in sb_objs + [
                {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "otel-clickhouse-credentials", "namespace": sb_ns},
                 "stringData": {"username": "otel_writer", "password": "child"}},
                # the collector's trace load balancer resolves this name at start (the host has no tail sampler here)
                {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "otel-collector-tailsampling-opentelemetry-collector", "namespace": SYS},
                 "spec": {"clusterIP": "None", "selector": {"app": "ch"}, "ports": [{"port": 4317}]}}]:
            apply(o)
        kh("rollout", "status", f"deploy/{sb_ch}", "--timeout=240s", ns=sb_ns)
        sb_ep = f"tcp://krateo-clickstack-clickhouse-clickhouse-headless.{sb_ns}.svc:9000"
        helm("install", SBX["release"], str(root / "charts/otel-collector-daemonset"), ns=sb_ns,
             *["-f", str(root / "tests/fixtures/collector-sandbox-values.yaml"),
               "--set", f"opentelemetry-collector.config.exporters.clickhouse.endpoint={sb_ep}",
               "--set", f"opentelemetry-collector.config.exporters.clickhouse/audit.endpoint={sb_ep}",
               # the metrics pipelines write through clickhouse/metrics (collector chart 0.1.45): left at its default it dials the
               # HOST's ClickHouse as otel_writer, which has no such user, and the collector crash-loops on "Authentication failed"
               "--set", f"opentelemetry-collector.config.exporters.clickhouse/metrics.endpoint={sb_ep}",
               "--wait", "--timeout", "300s"])
        sb_svc = kh("get", "svc", "sandbox-collector", "-o", "json", ns=sb_ns, check_=False)
        sb_pods = json.loads(kh("get", "pods", "-l", "app.kubernetes.io/instance=sandbox-collector", "-o", "json", ns=sb_ns).stdout)["items"]
        check(sb_svc.returncode == 0 and sorted(p["port"] for p in json.loads(sb_svc.stdout)["spec"]["ports"]) == [4317, 4318]
              and len(sb_pods) == 1 and all(sb_pods[0]["metadata"]["labels"].get(k) == v for k, v in SANDBOX_LABELS.items()),
              "release sandbox-collector in bp-sbx-r1: Service `sandbox-collector` (4317, 4318) and a pod labelled name opentelemetry-collector, instance sandbox-collector")
        # the adapter's endpoint and protocol: http://sandbox-collector:4318, http/protobuf
        sb_t0 = emit("e2e-sbx-gauge", sb_ns, "e2e-sbx", "sandbox-collector:4318", "Gauge", http=True,
                     datapoint={"krateo.usage.kind": "gauge", "krateo.resource.id": "sbx-1"})
        check(sb_t0 is not None, "an emitter in bp-sbx-r1 sent http/protobuf to sandbox-collector:4318 and exited Succeeded")
        sb_arrived = wait_rows("otel_metrics_gauge", "e2e-sbx", 1, 150)
        check(bool(sb_arrived), "rows from the same-cluster sandbox collector appear in the host otel_metrics_gauge (collector -> gateway -> ClickHouse)")
        sb_rs = rows("otel_metrics_gauge", "e2e-sbx") or []
        check(bool(sb_rs) and all(r[0].get("krateo.tenant") == "t1" and r[0].get("krateo.sandbox.run_id") == "r1"
                                  and r[0].get("krateo.blueprint") == "bp-a" for r in sb_rs),
              f"every row has krateo.tenant=t1, krateo.sandbox.run_id=r1 and krateo.blueprint=bp-a, all from the namespace ({len(sb_rs)} rows)")

        # 4-7: the synthetic senders, each with a positive control in the same wave
        syn = lambda name, ns, svc, **kw: emit(name, ns, svc, gw_ep, labels=CHILD_LABELS, **kw)
        waves = [
            ("e2e-ok-r1", "bp-sbx-r1", {"krateo.sandbox.run_id": "r1"}),         # control: matching run id passes (t1, r1)
            ("e2e-foreign-r2", "bp-sbx-r1", {"krateo.sandbox.run_id": "r2"}),    # foreign run id: dropped
            ("e2e-run-no-label", "ten-fallback", {"krateo.sandbox.run_id": "r1"}),  # run id, namespace has no label: dropped
            ("e2e-fallback", "ten-fallback", {}),                            # tenant-user label only: t2
            ("e2e-both", "ten-both", {}),                                    # annotation t3 wins over label t4
            ("e2e-none", "ten-none", {}),                                    # no tenant at all: dropped
            ("e2e-prod-t1", "bp-sbx-r1", {}),                                    # no run id and a tenant: production, passes
            ("e2e-bp-forged-sbx", "bp-sbx-r1", {"krateo.blueprint": "forged-bp"}),      # sender-set blueprint, sandbox namespace: overwritten
            ("e2e-bp-forged-prod", "ten-fallback", {"krateo.blueprint": "forged-bp"}),  # sender-set blueprint, no run-id label: deleted
            ("e2e-bp-missing", "bp-sbx-nobp", {"krateo.sandbox.run_id": "r3"}),         # sandbox namespace, no blueprint annotation: dropped
            ("e2e-bp-empty", "bp-sbx-emptybp", {"krateo.sandbox.run_id": "r4"}),        # sandbox namespace, empty annotation: dropped
        ]
        for svc, ns, res in waves:
            syn(f"syn-{svc}", ns, svc, resource=res, datapoint={"krateo.usage.kind": "gauge", "krateo.resource.id": "x"})
        for svc in ("e2e-ok-r1", "e2e-fallback", "e2e-both", "e2e-prod-t1", "e2e-bp-forged-sbx", "e2e-bp-forged-prod"):
            wait_rows("otel_metrics_gauge", svc, 1, 150)
        settle()
        g = lambda svc: rows("otel_metrics_gauge", svc) or []
        check(len(g("e2e-ok-r1")) > 0 and all(r[0].get("krateo.sandbox.run_id") == "r1" and r[0].get("krateo.tenant") == "t1" for r in g("e2e-ok-r1")),
              "CONTROL for 4: a run id equal to the namespace label passes, as t1 / r1")
        check(len(g("e2e-foreign-r2")) == 0, "a foreign run id (r2) from the sandbox namespace is DROPPED: zero rows (the r1 control above arrived)")
        check(len(g("e2e-run-no-label")) == 0, "a run id from a namespace with no sandbox-run-id label is DROPPED: zero rows")
        check(len(g("e2e-fallback")) > 0 and all(r[0].get("krateo.tenant") == "t2" for r in g("e2e-fallback")),
              "a namespace with only the tenant-user label is attributed to that tenant (t2)")
        check(len(g("e2e-both")) > 0 and all(r[0].get("krateo.tenant") == "t3" for r in g("e2e-both")),
              "annotation tenant-username (t3) wins over label tenant-user (t4)")
        check(len(g("e2e-none")) == 0, "a namespace with neither annotation nor label yields zero rows (unattributed data is never inserted)")
        check(len(g("e2e-prod-t1")) > 0 and all(r[0].get("krateo.tenant") == "t1" and "krateo.sandbox.run_id" not in r[0] for r in g("e2e-prod-t1")),
              "a resource with no run id and a tenant is production telemetry: it passes, with no run id added")

        # 14, 15: the blueprint. Every drop below is paired with the controls above that arrived in the same wave.
        check(len(g("e2e-bp-forged-sbx")) > 0 and all(r[0].get("krateo.blueprint") == "bp-a" for r in g("e2e-bp-forged-sbx")),
              "a sender-set krateo.blueprint (forged-bp) in a sandbox namespace is OVERWRITTEN by the namespace annotation (bp-a)")
        check(len(g("e2e-bp-forged-prod")) > 0 and all(r[0].get("krateo.tenant") == "t2" and "krateo.blueprint" not in r[0] for r in g("e2e-bp-forged-prod")),
              "a sender-set krateo.blueprint in a namespace without the run-id label is DELETED: the rows arrive (t2) with no krateo.blueprint")
        check(chq("SELECT count() FROM default.otel_metrics_gauge WHERE ResourceAttributes['krateo.blueprint'] = 'forged-bp'")[1] == "0",
              "CONTROL for the forged blueprint: no row anywhere in otel_metrics_gauge has krateo.blueprint=forged-bp")
        check(all("krateo.blueprint" not in r[0] for svc in ("e2e-fallback", "e2e-both") for r in g(svc)) and len(g("e2e-fallback")) > 0 and len(g("e2e-both")) > 0,
              "rows from namespaces without the run-id label carry no krateo.blueprint (production rows are not stamped)")
        check(len(g("e2e-prod-t1")) > 0 and all(r[0].get("krateo.blueprint") == "bp-a" for r in g("e2e-prod-t1")),
              "a sandbox namespace is stamped even when the sender sets no run id (bp-sbx-r1 carries the label)")
        check(len(g("e2e-bp-missing")) == 0, "a sandbox namespace WITHOUT the blueprint annotation: DROPPED, zero rows (its run id r3 matches, so only the blueprint rule drops it)")
        check(len(g("e2e-bp-empty")) == 0, "a sandbox namespace with an EMPTY blueprint annotation: DROPPED, zero rows")

        # 8, 16: the NetworkPolicy
        if enforced is True:
            check(tcp_open(SBX["ns"], "np-sbx-collector", SANDBOX_LABELS) is True,
                  "CONTROL: a pod labelled name opentelemetry-collector and instance sandbox-collector in a sandbox namespace reaches the gateway (the same-cluster peer)")
            check(tcp_open(SBX["ns"], "np-sbx-other", {"app": "x"}) is False, "a pod in a sandbox namespace that is not the collector (other labels) is REFUSED")
            check(tcp_open(SBX["ns"], "np-sbx-name-only", {"app.kubernetes.io/name": "opentelemetry-collector"}) is False,
                  "a pod with the name label but not instance sandbox-collector, in a sandbox namespace, is REFUSED")
            check(tcp_open(SBX["ns"], "np-sbx-inst-only", {"app.kubernetes.io/instance": "sandbox-collector"}) is False,
                  "a pod with instance sandbox-collector but not the name label, in a sandbox namespace, is REFUSED")
            check(tcp_open("ten-none", "np-sbx-no-runid-ns", SANDBOX_LABELS) is False,
                  "the collector's labels in a namespace with only the tenant=true marker (no run-id label) are REFUSED")
            check(tcp_open("outsider", "np-sbx-outsider", SANDBOX_LABELS) is False, "the collector's labels in an unlabelled namespace are REFUSED")
            check(tcp_open("bp-sbx-r1", "np-child-ok", CHILD_LABELS) is True, "CONTROL: a pod with the child labels in a child namespace reaches the gateway")
            check(tcp_open("ten-none", "np-child-ok2", CHILD_LABELS) is True, "CONTROL: the same in a namespace with only the tenant=true marker")
            check(tcp_open("outsider", "np-out", CHILD_LABELS) is False, "a pod WITH the child labels in a namespace that is not a child namespace is REFUSED")
            check(tcp_open("bp-sbx-r1", "np-nolabels", {"app": "x"}) is False, "a pod in a child namespace WITHOUT the child labels is REFUSED")
            check(tcp_open("bp-sbx-r1", "np-nomanaged", {"app.kubernetes.io/instance": "otel-collector-daemonset"}) is False,
                  "a pod with the instance label but no vcluster.loft.sh/managed-by is REFUSED")
            svc_out = "e2e-outsider"
            emit("syn-outsider", "outsider", svc_out, gw_ep, labels=CHILD_LABELS, wait_done=False)
            settle(30)
            check(len(g(svc_out)) == 0, "telemetry from the refused pod never arrived (zero rows)")
        else:
            reason = ("the canary policy did not block its probe: this CNI (Calico under kind) is not enforcing NetworkPolicy here"
                      if enforced is False else "the canary could not run, so enforcement is unknown")
            skip("the NetworkPolicy refuses non-child pods (3 checks)", reason)

        # 11: flood. Several workers, many points, from a child namespace; the gateway must live.
        restarts0 = sum(c["restartCount"] for c in gw_pod()[0]["status"]["containerStatuses"])
        uid0 = gw_pod()[0]["metadata"]["uid"]
        for i in range(3):
            emit(f"flood-{i}", "bp-sbx-r1", f"e2e-flood-{i}", gw_ep, labels=CHILD_LABELS, count_=400000, workers=4, wait_done=False,
                 resource={"krateo.sandbox.run_id": "r1"}, datapoint={"krateo.usage.kind": "gauge", "krateo.resource.id": f"f{i}"})
        time.sleep(120)
        pods = gw_pod()
        st = pods[0]["status"]["containerStatuses"][0] if pods else {}
        logs = kh("logs", "-l", "app.kubernetes.io/instance=krateo-otel-gateway", "--tail=-1", ns=SYS, check_=False).stdout
        refused = len(re.findall(r"(?i)memory usage is above|data refused due to high memory", logs))
        info(f"FLOOD: memory_limiter log lines {refused}; restarts {st.get('restartCount')}; last state {st.get('lastState')}")
        check(len(pods) == 1 and pods[0]["metadata"]["uid"] == uid0 and st.get("restartCount", 99) == restarts0 and not (st.get("lastState") or {}).get("terminated"),
              f"the flood did not restart or OOM-kill the gateway (restarts {st.get('restartCount')}, memory_limiter log lines {refused})")
        for i in range(3):
            kh("delete", "pod", f"flood-{i}", "--wait=false", ns="bp-sbx-r1", check_=False)
        after = emit("after-flood", "bp-sbx-r1", "e2e-after-flood", gw_ep, labels=CHILD_LABELS, resource={"krateo.sandbox.run_id": "r1"})
        check(after is not None and bool(wait_rows("otel_metrics_gauge", "e2e-after-flood", 1, 240)), "after the flood the gateway still ingests (a fresh sender's rows arrive)")

        # 12: insert-only
        rc, out, err = chq("SELECT 1", "gateway-writer", data["password"])
        check(rc == 0 and out == "1", "the gateway-writer login from the chart's Secret works")
        rc, out, err = chq("SELECT count() FROM default.otel_metrics_gauge", "gateway-writer", data["password"])
        check(rc != 0 and ("ACCESS_DENIED" in err or "Not enough privileges" in err), "gateway-writer cannot SELECT (refused)")
        rc, out, err = chq("CREATE TABLE default.gw_x (x UInt8) ENGINE = MergeTree ORDER BY x", "gateway-writer", data["password"])
        check(rc != 0, "gateway-writer cannot CREATE TABLE (refused)")
        # the gateway's own pod log must not show a refused CREATE/SELECT either way: create_schema is false
        gw_logs = kh("logs", "-l", "app.kubernetes.io/instance=krateo-otel-gateway", "--tail=-1", ns=SYS, check_=False).stdout
        check("ACCESS_DENIED" not in gw_logs and "Not enough privileges" not in gw_logs,
              "the gateway log shows no refused statement (it only INSERTs)")
    except BaseException as e:
        # any other error that ends the run: the namespaces the stuck pods live in, before the cluster is deleted
        if not getattr(e, "dumped", False):
            for n in (SYS, SBX["ns"]):
                dump_ns(n, kh, "after a failed run")
        raise
    finally:
        if "--keep" not in sys.argv:
            for p in PROCS:
                p.terminate()
            run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check_=False)
    summary = f"{len(PASSES)} passed, {len(FAILS)} failed, {len(SKIPS)} skipped"
    print(f"\n{summary}")
    for msg, reason in SKIPS:
        print(f"SKIPPED: {msg} -- {reason}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### otel-gateway-e2e\n\n{summary}\n\n" + "".join(f"- SKIPPED {m}: {r}\n" for m, r in SKIPS)
                    + "".join(f"- FAILED {m}\n" for m in FAILS))
    if len(PASSES) < MIN_CHECKS:
        print(f"FAIL only {len(PASSES)} checks passed, expected at least {MIN_CHECKS}: a section stopped checking")
        return 1
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(self_test() if "--self-test" in sys.argv else main())
