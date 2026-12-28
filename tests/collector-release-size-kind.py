#!/usr/bin/env python3
"""How near otel-collector-daemonset comes to the two limits of 1,048,576 bytes, on a real cluster.

Kubernetes refuses a ConfigMap and a Secret whose data is larger than that. The collector's config is one ConfigMap per kind of pod, and Helm stores the
whole release (the chart, the values and every rendered object, compressed) in ONE Secret per revision. A release over the limit can't be installed at all.

kind, one node. The chart is packaged as for a release and installed in the two forms that exist (the chart refuses to put them together):
  agent    the node agent with 40 resource entries for the exact address, and the audit collector with its queue on disk: the largest form;
  shipper  the tenant shipper, which replaces the node agent, with the same 40 entries in its values.
Each is upgraded once, so that the stored older revision is measured beside the current one. Nothing waits for a pod: only what the API server stores counts.

Checked: every release Secret is at most RELEASE_CAP bytes, the agent's ConfigMap at most the SIZE_CAP of tests/address-equality-docker.py.
CONTROLS: a release made larger with values nobody reads is over RELEASE_CAP and refused by the same check; one that is larger still is refused by the API
server itself, which shows that the limit is the Secret's and that the bytes are counted the way Kubernetes counts them.

Run: python3 tests/collector-release-size-kind.py [repo-root] [--keep]   Needs docker, kind, kubectl, helm. Own kubeconfig, never the caller's. Exit 0 = passed."""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
from vendored import require as require_vendored  # noqa: E402

_spec = importlib.util.spec_from_file_location("address_equality", pathlib.Path(__file__).resolve().parent / "address-equality-docker.py")
E = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(E)  # the 40 entries and the figure for the ConfigMap

LIMIT = 1_048_576        # Kubernetes: the data of one ConfigMap, the data of one Secret
RELEASE_CAP = 700_000    # two thirds of it
CHART = "charts/otel-collector-daemonset"
CLUSTER = "relsize-" + uuid.uuid4().hex[:6]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="relsize-"))
KC = str(WORK / "kubeconfig")
ENTRIES = {"config": {"addressMinimisation": {"audit": {"exactAddress": {"resources": E.entries40()}}}}}
SHIPPER = yaml.safe_load("""
enabled: true
name: tenant-ada-3f9a1c2b4d
tenantNamespace: tenant-ada
childName: ada
endpoint: ada-clickhouse.tenant-ada.svc:9000
secretName: ada-chlog-writer
""")
FORMS = {
    "agent": ("krateo-system", {"opentelemetry-collector": ENTRIES, "auditCollector": {"enabled": True, "queue": {"disk": {"enabled": True}}}}),
    "shipper": ("krateo-tenant-logs", {
        "opentelemetry-collector": ENTRIES, "hostAgent": {"enabled": False}, "global": {"compositionId": "0a1b2c3d-1111-2222-3333-444455556666"},
        "tenantShipper": SHIPPER}),
}
COUNT = '{{range .items}}{{.metadata.labels.version}}{{range .data}} {{len (base64decode .)}}{{end}}{{"\\n"}}{{end}}'
FAILS = []


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def run(*a, must=True):
    r = subprocess.run([str(x) for x in a], capture_output=True, text=True)
    if must and r.returncode:
        raise SystemExit(f"{' '.join(str(x) for x in a[:6])} rc={r.returncode}\n{r.stderr[-1500:]}")
    return r


def objects(kind, ns, *a):
    return json.loads(run("kubectl", "--kubeconfig", KC, "-n", ns, "get", kind, *a, "-o", "json").stdout)["items"]


def helm(package, form, values, must=True):
    ns, _ = FORMS[form]
    f = WORK / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    return run("helm", "--kubeconfig", KC, "upgrade", "--install", form, package, "-n", ns, "--create-namespace", "-f", f, must=must)


def release_sizes(form):
    """revision -> bytes stored for it, as Kubernetes counts them (the value after the API's own base64). kubectl counts: its template gives the revision
    and the lengths only, so what a release holds never reaches this script or its output."""
    out = run("kubectl", "--kubeconfig", KC, "-n", FORMS[form][0], "get", "secret", "-l", f"owner=helm,name={form}", "-o", "go-template=" + COUNT).stdout
    rows = [[int(x) for x in line.split()] for line in out.splitlines()]
    return {row[0]: sum(row[1:]) for row in rows}


def config_sizes(form):
    return {c["metadata"]["name"]: sum(len(v.encode()) for v in (c.get("data") or {}).values()) for c in objects("configmap", FORMS[form][0]) if "relay" in (c.get("data") or {})}


def within(size):
    return 0 < size <= RELEASE_CAP


def larger(values, bytes_more):
    """The same values with text nobody reads. Random hex digits: compressed and encoded they take about three quarters of their length."""
    g = {**values.get("global", {}), "sizeControl": os.urandom(int(bytes_more / 0.75) // 2).hex()}
    return {**values, "global": g}


def main():
    root = pathlib.Path(next((a for a in sys.argv[1:] if not a.startswith("--")), ".")).resolve()
    require_vendored(str(root / CHART))
    run("helm", "package", root / CHART, "-d", WORK)
    package = next(WORK.glob("otel-collector-daemonset-*.tgz"))
    try:
        run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s")
        for form, (ns, values) in FORMS.items():
            print(f"--- {form}", flush=True)
            helm(package, form, values)
            helm(package, form, {**values, "global": {**values.get("global", {}), "revision": "two"}})
            sizes, configs = release_sizes(form), config_sizes(form)
            print(f"MEASURED {form}: the release's Secret, bytes per revision: {sizes}; ConfigMaps with a collector config, bytes: {configs}; the limit of each is {LIMIT}", flush=True)
            check(sorted(sizes) == [1, 2], f"{form}: the older and the current revision are stored ({sorted(sizes)})")
            for rev, n in sorted(sizes.items()):
                check(within(n), f"{form}: revision {rev}: the release's Secret has {n} bytes, at most {RELEASE_CAP} ({100 * n // LIMIT}% of the limit)")
            want = 2 if form == "agent" else 1
            check(len(configs) == want and all(0 < n <= E.SIZE_CAP for n in configs.values()), f"{form}: {want} collector config(s), each at most {E.SIZE_CAP} bytes: {configs}")

        print("--- CONTROLS", flush=True)
        ns, values = FORMS["agent"]
        now = max(release_sizes("agent").values())
        if check(now < 850_000, f"CONTROL: there is room for a release between {RELEASE_CAP} and {LIMIT} bytes"):
            helm(package, "agent", larger(values, 870_000 - now))
            n = release_sizes("agent")[3]
            check(RELEASE_CAP < n < LIMIT and not within(n), f"CONTROL: a larger release is stored with {n} bytes and the check refuses it")
        r = helm(package, "agent", larger(values, 1_300_000 - now), must=False)
        check(r.returncode != 0 and "Too long" in r.stderr and str(LIMIT) in r.stderr, f"CONTROL: a release over the limit is refused by the API server ({r.stderr.strip()[-200:]!r})")
    finally:
        if "--keep" not in sys.argv:
            run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, must=False)
            shutil.rmtree(WORK, ignore_errors=True)
    print(f"{len(FAILS)} failed", flush=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
