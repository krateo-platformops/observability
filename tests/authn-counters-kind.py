#!/usr/bin/env python3
"""The counters of a real authn, as the node agent stores them, on kind.

Why this exists: the sre-authn-certificates-* alerts of krateo-observability filter otel_metrics_sum by namespace, and authn sends neither its
namespace nor its pod's name: the node agent fills them in from the connection. authn dials its node's address, not the Service.

THE NETWORK DECIDES. On kind's own network (kindnet) the port on the node replaces the sender's address, so the agent cannot know the pod and
every export is stored with krateo.identity.unverified and without a namespace (tests/audit-identity-service-kind.py, EXPECT). This test
therefore needs a network that keeps the address: CNI=canal (default) or CNI=cilium (see that test's head for CILIUM_SETUP_DIR).

kind, three nodes. Installed, with the helpers of that test: the network, ClickHouse, the node agent (this checkout) and the published authn
(AUTHN_VERSION) with its chart's own values. Nobody signs in; the probes are requests. Asserted, over otel_metrics_sum:
  1. every export, the first one after the start included, of authn.certificate.issued, authn.certificate.wait.timed_out and
     http.server.request.count is stored with authn's namespace and pod and without the marker of an unverified sender;
  2. the two certificate counters start at 0 for both listeners, public and internal, and are cumulative counters;
  3. the same as 1 for the new pod after a restart of authn.
One row of each counter is printed as it is stored.

Run: python3 tests/authn-counters-kind.py [repo-root] [--keep]     env CNI, AUTHN_VERSION, KIND_NODE_IMAGE
Needs docker, kind, kubectl, helm, openssl. Own kubeconfig, never the caller's. Exit 0 = passed.
"""
import importlib.util
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import chart_schema  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

if os.environ.setdefault("CNI", "canal") not in ("canal", "cilium"):
    raise SystemExit("CNI has to be canal or cilium: the network has to keep the sender's address")
spec = importlib.util.spec_from_file_location("ids", pathlib.Path(__file__).resolve().parent / "audit-identity-service-kind.py")
ids = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ids)
NS, REL, MARK, check, sh, kc, helm = ids.NS, ids.REL, ids.MARK, ids.check, ids.sh, ids.kc, ids.helm
AUTHN_VERSION = os.environ.get("AUTHN_VERSION", "0.108.0")
OCI = "oci://ghcr.io/krateo-platformops/charts/"
CERTIFICATES = ("authn.certificate.issued", "authn.certificate.wait.timed_out")
COUNTERS = CERTIFICATES + ("http.server.request.count",)
EXPORTS = 3   # authn sends its counters every 30 seconds


def cluster(root):
    ids.create_cluster()
    ids.install_cni()
    ids.cni_evidence(ids.worker_nodes())
    kubectl = ["kubectl", "--kubeconfig", ids.KC, "--context", f"kind-{ids.CLUSTER}"]
    sh(*kubectl, "create", "ns", NS)
    kc("apply", "-f", "-", input=ids.infra(secrets.token_hex(12)))
    kc("rollout", "status", "deploy/ch", "--timeout=300s")
    rc, log = chart_schema.make_tables_kube([*kubectl, "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
    check(rc == 0, f"the schema Job's script made the collector tables ({log.strip().splitlines()[-1:]})")
    helm("install", REL, str(root / "charts/otel-collector-daemonset"))
    kc("rollout", "status", f"ds/{REL}-opentelemetry-collector-agent", "--timeout=300s")


def pods():
    return {p["metadata"]["name"] for p in json.loads(kc("get", "pods", "-o", "json"))["items"] if p["metadata"]["name"].startswith("authn-")}


def install_authn():
    helm("install", "authn-crds", OCI + "authn-crds", "--version", AUTHN_VERSION)
    key = sh("openssl", "genrsa", "2048")
    kc("apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "authn-jwt-signing-key"}, "stringData": {"private.pem": key}}))
    helm("install", "authn", OCI + "authn", "--version", AUTHN_VERSION)
    kc("rollout", "status", "deploy/authn", "--timeout=300s")


def read(since):
    """Every stored row of the three counters whose count began at or after `since` (seconds)."""
    return {n: ids.ch_rows("SELECT ServiceName AS s, ResourceAttributes AS r, Attributes AS a, toUnixTimestamp(StartTimeUnix) AS start, toUnixTimestamp(TimeUnix) AS time, Value AS v, "
                           f"IsMonotonic AS mono, AggregationTemporality AS temp FROM default.otel_metrics_sum WHERE MetricName = '{n}' AND ServiceName = 'authn' "
                           f"AND toUnixTimestamp(StartTimeUnix) >= {since} ORDER BY TimeUnix") for n in COUNTERS}


def exports(label, since, names):
    """Waits for EXPORTS exports of every counter and looks at every row, the first export's too."""
    rows = {}
    for _ in range(30):
        rows = read(since)
        if all(len({x["time"] for x in r}) >= EXPORTS for r in rows.values()):
            break
        time.sleep(10)
    for n, r in rows.items():
        times = sorted({x["time"] for x in r})
        bad = [x for x in r if not (x["r"].get("k8s.namespace.name") == NS and x["r"].get("k8s.pod.name") in names and MARK not in x["r"])]
        check(len(times) >= EXPORTS and not bad, f"{label}: {n}: {len(times)} exports, {len(r)} rows, every one with authn's namespace and pod and no marker (without: {len(bad)})")
        print(f"     ROW {n}: {json.dumps((bad or r)[:1])}", flush=True)
    first = [x for n in CERTIFICATES for x in rows[n]]
    wait = min((int(x["time"]) - int(x["start"]) for x in first), default=-1)
    check(0 <= wait <= 35, f"{label}: the first export after the start is among them ({wait} s after it)")
    return rows


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    require_vendored(str(root / "charts/otel-collector-daemonset"))
    try:
        cluster(root)
        install_authn()
        old = pods()
        rows = exports("start", 0, old)
        for n in CERTIFICATES:
            check({x["a"].get("listener") for x in rows[n]} == {"public", "internal"} and all(float(x["v"]) == 0 for x in rows[n]), f"{n} starts at 0 for both listeners")
            check(bool(rows[n]) and all(x["mono"] and int(x["temp"]) == 2 for x in rows[n]), f"{n} is a cumulative counter")
        since = int(ids.ch("SELECT toUnixTimestamp(now())"))
        kc("rollout", "restart", "deploy/authn")
        kc("rollout", "status", "deploy/authn", "--timeout=300s")
        new = pods() - old
        check(bool(new), f"authn runs in a new pod after the restart ({len(new)})")
        exports("restart", since, new)
    finally:
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", ids.CLUSTER, "--kubeconfig", ids.KC, check=False)
            subprocess.run(["rm", "-rf", str(ids.WORK)])
    print(f"{len(ids.FAILS)} failed")
    return 1 if ids.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
